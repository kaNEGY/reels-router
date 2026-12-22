"""HTTP API for research experiments.

Regular HTTP requests use a request-scoped database session. Tests can
override the store with an in-memory implementation.
"""

from collections.abc import AsyncIterator, Callable
from typing import Annotated, Protocol, cast
from uuid import UUID

from fastapi import APIRouter, Body, Depends, FastAPI, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.concurrency import run_in_threadpool

from .auth import AuthError, auth_error_handler, get_actor, require_editor
from .auth import router as auth_router
from .experiment_contract import (
    Actor,
    CompareEntry,
    Comparison,
    CreateExperiment,
    ErrorResponse,
    Experiment,
    ExperimentFilters,
    ExperimentPage,
    ExperimentStore,
    ForwardRequest,
    ForwardResponse,
    Kind,
    Metric,
    MetricReport,
    ServiceInfo,
    Status,
)
from .experiment_evaluation import EvaluationUnavailable, execute_evaluation
from .experiment_forward import ForwardUnavailable
from .experiment_store import SQLAlchemyExperimentStore


class ForwardModel(Protocol):
    """Minimal interface implemented by the saved/live forward adapter."""

    async def forward(self, body: ForwardRequest) -> ForwardResponse: ...


router = APIRouter(tags=["research experiments"])


async def get_experiment_session(request: Request) -> AsyncIterator[AsyncSession]:
    sessions: async_sessionmaker[AsyncSession] | None = getattr(
        request.app.state, "experiment_sessions", None,
    )
    if sessions is None:
        raise ResearchError(503, "store_unavailable", "Хранилище экспериментов недоступно")
    async with sessions() as session:
        yield session


def get_experiment_store(
    session: Annotated[AsyncSession, Depends(get_experiment_session)],
) -> ExperimentStore:
    return SQLAlchemyExperimentStore(session)


class ResearchError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.payload = ErrorResponse(code=code, message=message)


async def research_error_handler(_request: Request, error: Exception) -> Response:
    assert isinstance(error, ResearchError)
    return Response(error.payload.model_dump_json(), error.status_code, media_type="application/json")


Evaluator = Callable[[CreateExperiment], tuple[Experiment, list[Metric]]]


def get_evaluator() -> Evaluator:
    return execute_evaluation


def get_forward_model(request: Request) -> ForwardModel:
    model = getattr(request.app.state, "forward_model", None)
    if model is None:
        raise ResearchError(503, "forward_unavailable", "Модель forward недоступна")
    return cast(ForwardModel, model)


@router.get(
    "/info",
    response_model=ServiceInfo,
    summary="Информация об исследовательском API",
)
async def service_info() -> ServiceInfo:
    return ServiceInfo(
        service="reels-router",
        task=(
            "205: маршрут путешествия из подборки Reels. "
            "Оценка извлечения мест и сравнение протоколов сопоставления названий."
        ),
        track="research",
        model_ids=["glm-5.3-flash"],
        forward_modes=["saved", "live"],
    )


@router.get(
    "/experiments",
    response_model=ExperimentPage,
    summary="Список экспериментов",
    responses={401: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
)
async def list_experiments(
    store: Annotated[ExperimentStore, Depends(get_experiment_store)],
    _actor: Annotated[Actor, Depends(get_actor)],
    dataset_version: Annotated[str | None, Query(min_length=1, max_length=100)] = None,
    experiment_status: Annotated[Status | None, Query(alias="status")] = None,
    kind: Kind | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ExperimentPage:
    return await store.list_experiments(ExperimentFilters(
        dataset_version=dataset_version,
        status=experiment_status,
        kind=kind,
        limit=limit,
        offset=offset,
    ))


@router.get(
    "/experiments/{experiment_id}/metrics",
    response_model=MetricReport,
    summary="Метрики эксперимента",
    responses={code: {"model": ErrorResponse} for code in (401, 404, 503)},
)
async def experiment_metrics(
    experiment_id: UUID,
    store: Annotated[ExperimentStore, Depends(get_experiment_store)],
    _actor: Annotated[Actor, Depends(get_actor)],
) -> MetricReport:
    experiment = await store.get_experiment(experiment_id)
    if experiment is None:
        raise ResearchError(404, "experiment_not_found", "Эксперимент не найден")
    metrics = await store.get_metrics(experiment_id)
    return MetricReport(experiment_id=experiment_id, metrics=metrics)


@router.get("/experiments/compare", include_in_schema=False)
@router.get(
    "/models/compare",
    response_model=Comparison,
    summary="Сравнение двух экспериментов по метрике",
    responses={code: {"model": ErrorResponse} for code in (400, 401, 404, 503)},
)
async def compare_experiments(
    left_id: UUID,
    right_id: UUID,
    store: Annotated[ExperimentStore, Depends(get_experiment_store)],
    _actor: Annotated[Actor, Depends(get_actor)],
    metric: Annotated[str, Query(min_length=1, max_length=100)] = "micro_f1",
    split: Annotated[str, Query(min_length=1, max_length=100)] = "all",
) -> Comparison:
    if left_id == right_id:
        raise ResearchError(400, "same_experiment", "Для сравнения нужны разные эксперименты")

    left_experiment = await store.get_experiment(left_id)
    right_experiment = await store.get_experiment(right_id)
    if left_experiment is None or right_experiment is None:
        raise ResearchError(404, "experiment_not_found", "Один или оба эксперимента не найдены")
    if left_experiment.dataset_version != right_experiment.dataset_version:
        raise ResearchError(400, "incompatible_dataset", "Версии датасета различаются")

    left_metrics = await store.get_metrics(left_id)
    right_metrics = await store.get_metrics(right_id)
    left_metric = next((item for item in left_metrics if item.name == metric and item.split == split), None)
    right_metric = next((item for item in right_metrics if item.name == metric and item.split == split), None)
    if left_metric is None or right_metric is None:
        raise ResearchError(404, "metric_not_found", "Метрики нет в выбранной подвыборке")
    if left_metric.unit != right_metric.unit:
        raise ResearchError(400, "incompatible_units", "Единицы измерения метрик различаются")

    return Comparison(
        left=CompareEntry(experiment=left_experiment, metric=left_metric),
        right=CompareEntry(experiment=right_experiment, metric=right_metric),
    )


@router.post(
    "/forward",
    response_model=ForwardResponse,
    response_model_exclude_none=True,
    summary="Извлечение мест из публикации",
    responses={code: {"model": ErrorResponse} for code in (401, 403, 404, 502, 503, 504)},
)
async def forward(
    body: Annotated[
        ForwardRequest,
        Body(
            openapi_examples={
                "saved_reel": {
                    "summary": "Получить сохранённое извлечение",
                    "value": {
                        "publication": "Deo6s-wMczX",
                        "model_id": "glm-5.3-flash",
                        "mode": "saved",
                    },
                }
            }
        ),
    ],
    actor: Annotated[Actor, Depends(get_actor)],
    model: Annotated[ForwardModel, Depends(get_forward_model)],
) -> ForwardResponse:
    if body.mode == "live" and actor.role != "editor":
        raise AuthError(403, "forbidden", "Для живого вызова нужна роль editor")
    try:
        result = await model.forward(body)
    except KeyError:
        raise ResearchError(404, "publication_not_found", "Публикация не найдена") from None
    except TimeoutError:
        raise ResearchError(504, "forward_timeout", "Истекло время ожидания модели") from None
    except ForwardUnavailable:
        raise ResearchError(503, "forward_unavailable", "Модель или входные данные недоступны") from None
    if (result.publication, result.model_id, result.source) != (
        body.publication, body.model_id, body.mode,
    ):
        raise ResearchError(502, "invalid_prediction", "Ответ модели не соответствует запросу")
    return result


@router.post(
    "/experiments",
    response_model=Experiment,
    status_code=status.HTTP_201_CREATED,
    summary="Пересчитать и сохранить эксперимент",
    responses={code: {"model": ErrorResponse} for code in (400, 401, 403, 503)},
)
async def create_experiment(
    body: Annotated[
        CreateExperiment,
        Body(
            openapi_examples={
                "poi_eval": {
                    "summary": "Оценка извлечения POI",
                    "value": {
                        "dataset_version": "reels-117-v1",
                        "config": {"kind": "poi_eval", "protocol": "reviewed_aliases"},
                    },
                }
            }
        ),
    ],
    store: Annotated[ExperimentStore, Depends(get_experiment_store)],
    actor: Annotated[Actor, Depends(require_editor)],
    evaluate: Annotated[Evaluator, Depends(get_evaluator)],
) -> Experiment:
    try:
        experiment, metrics = await run_in_threadpool(evaluate, body)
    except ValueError as error:
        raise ResearchError(400, "unsupported_experiment", str(error)) from None
    except EvaluationUnavailable:
        raise ResearchError(503, "evaluation_unavailable", "Файлы для пересчёта недоступны") from None
    await store.save_run(experiment, metrics, actor.id)
    return experiment


@router.delete(
    "/experiments/{experiment_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Удалить созданный эксперимент",
    responses={code: {"model": ErrorResponse} for code in (401, 403, 404, 503)},
)
async def delete_experiment(
    experiment_id: UUID,
    store: Annotated[ExperimentStore, Depends(get_experiment_store)],
    actor: Annotated[Actor, Depends(require_editor)],
) -> Response:
    result = await store.delete_run(experiment_id, actor.id)
    if result == "missing":
        raise ResearchError(404, "experiment_not_found", "Эксперимент не найден")
    if result == "forbidden":
        raise ResearchError(403, "forbidden", "Удалить можно только свой запуск")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def install_research_routes(app: FastAPI) -> None:
    app.include_router(auth_router)
    app.include_router(router)
    app.add_exception_handler(AuthError, auth_error_handler)
    app.add_exception_handler(ResearchError, research_error_handler)
