"""Типизированный контракт исследовательского API и слоя данных."""

from datetime import datetime
from typing import Annotated, Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

DatasetVersion = Annotated[str, Field(min_length=1, max_length=100)]
Unit = Literal["ratio", "count", "minutes"]
Kind = Literal["poi_eval", "routing_eval"]
Status = Literal["queued", "running", "completed", "failed"]


class Schema(BaseModel):
    model_config = ConfigDict(extra="forbid", protected_namespaces=("model_validate", "model_dump"))


class PoiConfig(Schema):
    kind: Literal["poi_eval"]
    protocol: Literal["strict", "reviewed_aliases"]


class RoutingConfig(Schema):
    kind: Literal["routing_eval"]
    protocol: Literal["exact", "two_opt", "ortools"]


ExperimentConfig = Annotated[PoiConfig | RoutingConfig, Field(discriminator="kind")]


class Experiment(Schema):
    id: UUID
    model_id: str | None
    dataset_version: DatasetVersion
    dataset_sha256: str | None = None
    status: Status
    source: Literal["imported", "run"]
    config: ExperimentConfig
    created_at: datetime


class Metric(Schema):
    name: str
    value: float
    unit: Unit
    split: str = "all"
    sample_size: int | None = Field(default=None, ge=0)


class MetricReport(Schema):
    experiment_id: UUID
    metrics: list[Metric]


class ExperimentPage(Schema):
    items: list[Experiment]
    total: int = Field(ge=0)
    limit: int = Field(ge=1, le=100)
    offset: int = Field(ge=0)


class CompareEntry(Schema):
    experiment: Experiment
    metric: Metric


class Comparison(Schema):
    left: CompareEntry
    right: CompareEntry


class ExperimentFilters(Schema):
    dataset_version: DatasetVersion | None = None
    status: Status | None = None
    kind: Kind | None = None
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0)


class CreateExperiment(Schema):
    dataset_version: DatasetVersion
    config: PoiConfig


class Actor(Schema):
    id: str
    role: Literal["viewer", "editor"]


class ErrorResponse(Schema):
    code: str
    message: str


class ServiceInfo(Schema):
    service: str
    task: str
    track: Literal["research"]
    model_ids: list[str]
    forward_modes: list[Literal["saved", "live"]]


class HealthResponse(Schema):
    status: Literal["ready", "unavailable"]


class TokenResponse(Schema):
    access_token: str
    token_type: Literal["bearer"] = "bearer"


class Evidence(Schema):
    source_id: str
    quote: str
    time_s: float | None = None


class PlacePrediction(Schema):
    name: str
    evidence: list[Evidence] = Field(default_factory=list)


class ForwardRequest(Schema):
    publication: str = Field(min_length=1, max_length=50)
    model_id: Literal["glm-5.3-flash"]
    mode: Literal["saved", "live"] = "saved"


class ForwardResponse(Schema):
    publication: str
    model_id: str
    source: Literal["saved", "live"]
    places: list[PlacePrediction]


class ExperimentStore(Protocol):
    """Общий интерфейс для SQLAlchemy-репозитория и подставного хранилища."""

    async def list_experiments(self, filters: ExperimentFilters) -> ExperimentPage: ...

    async def get_experiment(self, experiment_id: UUID) -> Experiment | None: ...

    async def get_metrics(self, experiment_id: UUID) -> list[Metric]: ...

    async def save_run(self, experiment: Experiment, metrics: list[Metric], owner_id: str) -> None: ...

    async def delete_run(
        self, experiment_id: UUID, owner_id: str
    ) -> Literal["deleted", "missing", "forbidden"]: ...
