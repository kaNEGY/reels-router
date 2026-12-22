"""Для интеграционных проверок нужна выделенная база с применённой миграцией."""

import hashlib
import json
import os
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from reels_router.experiment_contract import (
    ExperimentFilters,
    ExperimentPage,
    Metric,
    MetricReport,
    RoutingConfig,
)
from reels_router.experiment_store import SQLAlchemyExperimentStore, experiment_url
from reels_router.settings import Settings
from scripts.experiments import DATASET, FIXTURE, ExperimentData, process_run, recalculate


@pytest.fixture
def data():
    return ExperimentData.model_validate_json(FIXTURE.read_bytes())


def test_micro_f1_uses_saved_predictions_and_reviewed_aliases(data, tmp_path):
    def post(code, predictions, reference):
        return {
            "shortcode": code,
            "model_result": {"result": {"places": [{"name": name} for name in predictions]}},
            "target_human_fixed": {"places": [{"name": reference}]},
        }

    posts = [post("1", ["Kyoto"], "Kyoto"), post("2", ["Tokio", "Osaka"], "Tokyo")]
    dataset = tmp_path / "posts.json"
    dataset.write_text(json.dumps({"publications": posts}), encoding="utf-8")
    aliases = tmp_path / "aliases.json"
    aliases.write_text('{"2": {"Tokio": "Tokyo"}}', encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256"):
        recalculate(data.experiments, dataset, aliases)

    items = [item.model_copy(update={"dataset_sha256": None}) for item in data.experiments]
    result = recalculate(items, dataset, aliases)
    assert result.experiments[0].dataset_sha256 == hashlib.sha256(dataset.read_bytes()).hexdigest()
    assert [r.metrics for r in result.metrics] == [
        [Metric(name="micro_f1", value=0.4, unit="ratio", sample_size=2)],
        [Metric(name="micro_f1", value=0.8, unit="ratio", sample_size=2)],
    ]


@pytest.fixture
def checkpoint_dataset():
    with DATASET.open("rb") as source:
        if source.readline().startswith(b"version https://git-lfs.github.com/spec/v1"):
            pytest.skip("Для проверки всех 117 публикаций нужен JSON из Git LFS")


def test_checkpoint_metrics_match_dataset(data, checkpoint_dataset):
    assert recalculate(data.experiments) == data


@pytest_asyncio.fixture
async def store():
    database = os.getenv("TEST_PG_DATABASE")
    if not database:
        pytest.skip("Укажите отдельную базу экспериментов в TEST_PG_DATABASE")
    engine = create_async_engine(experiment_url(Settings(pg_database=database)))
    try:
        yield SQLAlchemyExperimentStore(engine)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_import_twice_fresh_session_and_pagination(store, data):
    for _ in range(2):
        await store.import_experiments(data.experiments, list(reversed(data.metrics)))

    # Каждый метод открывает новую сессию после фиксации импорта.
    for item, report in zip(data.experiments, data.metrics, strict=True):
        assert await store.get_experiment(item.id) == item
        assert await store.get_metrics(item.id) == report.metrics
        assert await store.delete_run(item.id, "editor") == "forbidden"

    for offset in range(3):
        page = await store.list_experiments(ExperimentFilters(
            dataset_version="reels-117-v1", kind="poi_eval", status="completed", limit=1, offset=offset,
        ))
        assert page == ExperimentPage(items=data.experiments[offset:offset + 1], total=2, limit=1, offset=offset)

    for filters in (ExperimentFilters(status="failed"), ExperimentFilters(kind="routing_eval"),
                    ExperimentFilters(dataset_version="unknown")):
        assert (await store.list_experiments(filters)).total == 0


@pytest.mark.asyncio
async def test_atomic_import_and_conflicts(store, data):
    await store.import_experiments(data.experiments, data.metrics)
    first, second = data.metrics
    with pytest.raises(ValueError):
        await store.import_experiments(data.experiments, [first, first])
    # Конфликт ключа второй метрики должен откатить и замену первого отчёта.
    with pytest.raises(IntegrityError):
        await store.import_experiments(data.experiments, [
            MetricReport(experiment_id=first.experiment_id, metrics=[]),
            MetricReport(experiment_id=second.experiment_id, metrics=second.metrics * 2),
        ])
    assert await store.get_metrics(first.experiment_id) == first.metrics
    assert await store.get_metrics(second.experiment_id) == second.metrics
    forged_run = data.experiments[0].model_copy(update={"source": "run"})
    with pytest.raises(ValueError):
        await store.save_run(forged_run, [], "editor")
    assert await store.get_experiment(first.experiment_id) == data.experiments[0]


@pytest.mark.asyncio
async def test_offline_run_from_queue(store, data, checkpoint_dataset):
    owner = str(uuid4())
    reference = data.experiments[1]
    run = reference.model_copy(update={
        "id": uuid4(), "source": "run", "status": "queued", "model_id": None, "dataset_sha256": None,
    })
    await store.save_run(run, [], owner)
    try:
        with pytest.raises(ValueError):
            await process_run(store, run.id, "other")
        assert await store.get_experiment(run.id) == run
        report = await process_run(store, run.id, owner)
        assert report.experiment_id == run.id
        assert await store.get_metrics(run.id) == data.metrics[1].metrics == report.metrics
        assert await store.get_experiment(run.id) == reference.model_copy(update={"id": run.id, "source": "run"})
    finally:
        await store.delete_run(run.id, owner)

    with pytest.raises(ValueError):
        await store.complete_run(run, [], owner, model_id=reference.model_id, dataset_sha256=reference.dataset_sha256)
    assert await store.get_experiment(run.id) is None


@pytest.mark.asyncio
async def test_run_owner_filters_and_cascade(store, data):
    owner = str(uuid4())
    run = data.experiments[0].model_copy(update={
        "id": uuid4(), "source": "run", "status": "queued", "dataset_version": "routing-test",
        "model_id": None, "dataset_sha256": None,
        "config": RoutingConfig(kind="routing_eval", protocol="exact"),
    })
    await store.save_run(run, [], owner)
    try:
        assert await store.get_experiment(run.id) == run
        assert await store.get_metrics(run.id) == []
        filters = ExperimentFilters(kind="routing_eval", status="queued", dataset_version="routing-test")
        assert (await store.list_experiments(filters)).items == [run]
        assert (await store.list_experiments(filters.model_copy(update={"status": "completed"}))).total == 0

        completed = run.model_copy(update={"status": "completed"})
        metrics = [
            Metric(name="duration", value=12.5, unit="minutes", split="test"),
            Metric(name="duration", value=14.0, unit="minutes", split="train"),
        ]
        await store.save_run(completed, metrics, owner)
        assert await store.delete_run(run.id, "other") == "forbidden"
        with pytest.raises(ValueError):
            await store.save_run(run, [], "other")
        with pytest.raises(ValueError):
            await store.import_experiments(
                [run.model_copy(update={"source": "imported"})],
                [MetricReport(experiment_id=run.id, metrics=[])],
            )
        assert await store.get_experiment(run.id) == completed
        assert await store.get_metrics(run.id) == metrics

        assert await store.delete_run(run.id, owner) == "deleted"
        assert await store.get_experiment(run.id) is None
        assert await store.get_metrics(run.id) == []
        assert await store.delete_run(run.id, owner) == "missing"
    finally:
        await store.delete_run(run.id, owner)
