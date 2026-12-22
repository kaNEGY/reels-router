"""Isolated API tests: no PostgreSQL, Kafka, external LLM or model weights."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from reels_router.auth import get_actor
from reels_router.experiment_contract import (
    Actor,
    CreateExperiment,
    Experiment,
    ExperimentFilters,
    ExperimentPage,
    ForwardRequest,
    ForwardResponse,
    Metric,
)
from reels_router.experiment_forward import ForwardUnavailable
from reels_router.experiments_api import (
    get_evaluator,
    get_experiment_store,
    get_forward_model,
    install_research_routes,
)

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "checkpoint4_experiments.json"


class InMemoryStore:
    def __init__(self, fixture: dict):
        self.experiments: dict[UUID, Experiment] = {
            Experiment.model_validate(item).id: Experiment.model_validate(item) for item in fixture["experiments"]
        }
        self.metrics: dict[UUID, list[Metric]] = {
            UUID(item["experiment_id"]): [Metric.model_validate(metric) for metric in item["metrics"]]
            for item in fixture["metrics"]
        }
        self.owners: dict[UUID, str] = {}

    async def list_experiments(self, filters: ExperimentFilters) -> ExperimentPage:
        items = list(self.experiments.values())
        if filters.dataset_version:
            items = [item for item in items if item.dataset_version == filters.dataset_version]
        if filters.status:
            items = [item for item in items if item.status == filters.status]
        if filters.kind:
            items = [item for item in items if item.config.kind == filters.kind]
        items.sort(key=lambda item: (item.created_at, str(item.id)))
        total = len(items)
        return ExperimentPage(
            items=items[filters.offset : filters.offset + filters.limit],
            total=total,
            limit=filters.limit,
            offset=filters.offset,
        )

    async def get_experiment(self, experiment_id: UUID) -> Experiment | None:
        return self.experiments.get(experiment_id)

    async def get_metrics(self, experiment_id: UUID) -> list[Metric]:
        return list(self.metrics.get(experiment_id, []))

    async def save_run(self, experiment: Experiment, metrics: list[Metric], owner_id: str) -> None:
        self.experiments[experiment.id] = experiment
        self.metrics[experiment.id] = list(metrics)
        self.owners[experiment.id] = owner_id

    async def delete_run(self, experiment_id: UUID, owner_id: str) -> Literal["deleted", "missing", "forbidden"]:
        if experiment_id not in self.experiments:
            return "missing"
        if self.owners.get(experiment_id) != owner_id:
            return "forbidden"
        del self.experiments[experiment_id]
        self.metrics.pop(experiment_id, None)
        self.owners.pop(experiment_id, None)
        return "deleted"


class FakeForwardModel:
    def __init__(self, saved_response: ForwardResponse):
        self.saved_response = saved_response
        self.requests: list[ForwardRequest] = []

    async def forward(self, body: ForwardRequest) -> ForwardResponse:
        self.requests.append(body)
        if body.mode == "live":
            raise ForwardUnavailable
        if body.publication != self.saved_response.publication:
            raise KeyError(body.publication)
        return self.saved_response


@pytest.fixture
def fixture_data() -> dict:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


@pytest.fixture
def client(fixture_data: dict):
    store = InMemoryStore(fixture_data)
    forward_model = FakeForwardModel(ForwardResponse.model_validate(fixture_data["forward"]["response"]))
    actor = Actor(id="test-editor", role="editor")
    app = FastAPI()
    install_research_routes(app)
    def evaluate(body: CreateExperiment):
        experiment = Experiment(
            id=uuid4(), model_id="glm-5.3-flash", dataset_version=body.dataset_version,
            status="completed", source="run", config=body.config, created_at=datetime.now(UTC),
        )
        return experiment, [Metric(name="micro_f1", value=0.8, unit="ratio", sample_size=2)]

    app.dependency_overrides[get_evaluator] = lambda: evaluate
    app.state.experiment_store = store
    app.state.forward_model = forward_model
    app.dependency_overrides[get_actor] = lambda: actor
    app.dependency_overrides[get_experiment_store] = lambda: store
    app.dependency_overrides[get_forward_model] = lambda: forward_model
    with TestClient(app) as test_client:
        yield test_client, store, forward_model


def test_info_is_public_and_describes_research_service(client):
    http, _store, _model = client
    response = http.get("/info")
    assert response.status_code == 200
    assert response.json()["track"] == "research"
    assert response.json()["forward_modes"] == ["saved", "live"]


def test_missing_authentication_returns_401(client):
    http, _store, _model = client
    http.app.dependency_overrides.pop(get_actor, None)
    from reels_router.auth import AuthSettings, get_auth_settings

    http.app.dependency_overrides[get_auth_settings] = lambda: AuthSettings(
        jwt_secret="test-secret" * 4,
        users=[{"id": "test-editor", "role": "editor", "password_hash": "unused"}],
    )
    response = http.get("/experiments")
    assert response.status_code == 401
    assert response.json()["code"] == "invalid_token"


def test_list_experiments_supports_filters_and_pagination(client):
    http, _store, _model = client
    response = http.get("/experiments?dataset_version=reels-117-v1&status=completed&limit=1&offset=1")
    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 2
    assert payload["limit"] == 1
    assert payload["offset"] == 1
    assert len(payload["items"]) == 1


def test_compare_experiments_uses_fixture_metrics(client):
    http, _store, _model = client
    response = http.get(
        "/models/compare",
        params={
            "left_id": "00000000-0000-4000-8000-000000000001",
            "right_id": "00000000-0000-4000-8000-000000000002",
            "metric": "micro_f1",
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["left"]["metric"]["value"] == pytest.approx(0.41316685584562995)
    assert payload["right"]["metric"]["value"] == pytest.approx(0.8581157775255391)


def test_forward_returns_saved_fixture_response(client, fixture_data):
    http, _store, model = client
    response = http.post("/forward", json=fixture_data["forward"]["request"])
    assert response.status_code == 200
    assert response.json() == fixture_data["forward"]["response"]
    assert len(model.requests) == 1


def test_compare_same_experiment_returns_400(client):
    http, _store, _model = client
    response = http.get(
        "/models/compare",
        params={
            "left_id": "00000000-0000-4000-8000-000000000001",
            "right_id": "00000000-0000-4000-8000-000000000001",
        },
    )
    assert response.status_code == 400


def test_missing_experiment_returns_404(client):
    http, _store, _model = client
    response = http.get("/experiments/00000000-0000-4000-8000-000000000099/metrics")
    assert response.status_code == 404


def test_invalid_pagination_returns_422(client):
    http, _store, _model = client
    response = http.get("/experiments?limit=0")
    assert response.status_code == 422


def test_create_read_metrics_delete_lifecycle(client, fixture_data):
    http, store, _model = client
    create_response = http.post("/experiments", json=fixture_data["create_request"])
    assert create_response.status_code == 201
    experiment = create_response.json()
    experiment_id = experiment["id"]
    assert experiment["status"] == "completed"
    assert experiment["source"] == "run"

    read_response = http.get(f"/experiments/{experiment_id}/metrics")
    assert read_response.status_code == 200
    assert read_response.json()["experiment_id"] == experiment_id
    assert read_response.json()["metrics"][0]["value"] == 0.8
    assert UUID(experiment_id) in store.experiments

    delete_response = http.delete(f"/experiments/{experiment_id}")
    assert delete_response.status_code == 204
    assert UUID(experiment_id) not in store.experiments


def test_viewer_cannot_create_or_delete(client):
    http, store, _model = client
    app = http.app
    app.dependency_overrides[get_actor] = lambda: Actor(id="test-viewer", role="viewer")
    create_response = http.post(
        "/experiments",
        json={"dataset_version": "reels-117-v1", "config": {"kind": "poi_eval", "protocol": "strict"}},
    )
    assert create_response.status_code == 403
    delete_response = http.delete("/experiments/00000000-0000-4000-8000-000000000001")
    assert delete_response.status_code == 403
    assert UUID("00000000-0000-4000-8000-000000000001") in store.experiments


def test_forward_live_requires_editor_and_fails_closed(client, fixture_data):
    http, _store, model = client
    body = {**fixture_data["forward"]["request"], "mode": "live"}
    http.app.dependency_overrides[get_actor] = lambda: Actor(id="viewer", role="viewer")
    assert http.post("/forward", json=body).status_code == 403
    assert model.requests == []
    http.app.dependency_overrides[get_actor] = lambda: Actor(id="editor", role="editor")
    response = http.post("/forward", json=body)
    assert response.status_code == 503
    assert response.json()["code"] == "forward_unavailable"


def test_compare_rejects_different_dataset_versions(client):
    http, store, _model = client
    left, right = store.experiments
    store.experiments[right] = store.experiments[right].model_copy(update={"dataset_version": "other"})
    response = http.get("/models/compare", params={"left_id": str(left), "right_id": str(right)})
    assert response.status_code == 400
    assert response.json()["code"] == "incompatible_dataset"
