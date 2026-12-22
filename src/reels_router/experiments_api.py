"""HTTP API for research experiments.

The router deliberately depends on the public ``ExperimentStore`` protocol,
not on a concrete database implementation. Production wiring can provide a
SQLAlchemy-backed store; tests can provide an in-memory implementation.
"""

from datetime import datetime, timezone
from typing import Annotated, Protocol
from uuid import UUID, uuid4

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response, status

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
    MetricReport,
    ServiceInfo,
)


class ForwardModel(Protocol):
    """Minimal interface implemented by the saved/live forward adapter."""

    async def forward(self, body: ForwardRequest) -> ForwardResponse: ...


router = APIRouter(tags=["research experiments"])


def get_experiment_store(request: Request) -> ExperimentStore:
    """Resolve the store installed by the application lifespan or a test."""
    store = getattr(request.app.state, "experiment_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="Хранилище экспериментов недоступно")
    return store


def get_current_actor() -> Actor:
    """Authentication integration point.

    The authentication task replaces/overrides this dependency with JWT
    verification. Keeping a fail-closed default prevents accidental anonymous
    access when the router is mounted before that integration is merged.
    """
    raise HTTPException(status_code=401, detail="Требуется Bearer-токен")


def require_editor(actor: Annotated[Actor, Depends(get_current_actor)]) -> Actor:
    if actor.role != "editor":
        raise HTTPException(status_code=403, detail="Недостаточно прав: требуется роль editor")
    return actor


def get_forward_model(request: Request) -> ForwardModel:
    model = getattr(request.app.state, "forward_model", None)
    if model is None:
        raise HTTPException(status_code=503, detail="Модель forward недоступна")
    return model


@router.get(
    "/info",
    response_model=ServiceInfo,
    summary="Информация об исследовательском API",
)
async def service_info() -> ServiceInfo:
    return ServiceInfo(
        service="reels-router",
        task="205: маршрут путешествия из подборки Reels",
        track="research",
        model_ids=["glm-5.3-flash"],
        forward_modes=["saved", "live"],
    )


@router.get(
    "/experiments",
    response_model=ExperimentPage,
    summary="Список экспериментов",
    responses={400: {"model": ErrorResponse}, 401: {"model": ErrorResponse}},
)
async def list_experiments(
    store: Annotated[ExperimentStore, Depends(get_experiment_store)],
    _actor: Annotated[Actor, Depends(get_current_actor)],
    dataset_version: Annotated[str | None, Query(min_length=1, max_length=100)] = None,
    experiment_status: Annotated[str | None, Query(alias="status")] = None,
    kind: Annotated[str | None, Query(pattern="^(poi_eval|routing_eval)$")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ExperimentPage:
    try:
        filters = ExperimentFilters(
            dataset_version=dataset_version,
            status=experiment_status,
            kind=kind,
            limit=limit,
            offset=offset,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None
    return await store.list_experiments(filters)


@router.get(
    "/experiments/{experiment_id}/metrics",
    response_model=MetricReport,
    summary="Метрики эксперимента",
    responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
)
async def experiment_metrics(
    experiment_id: UUID,
    store: Annotated[ExperimentStore, Depends(get_experiment_store)],
    _actor: Annotated[Actor, Depends(get_current_actor)],
) -> MetricReport:
    experiment = await store.get_experiment(experiment_id)
    if experiment is None:
        raise HTTPException(status_code=404, detail="Эксперимент не найден")
    metrics = await store.get_metrics(experiment_id)
    return MetricReport(experiment_id=experiment_id, metrics=metrics)


@router.get(
    "/experiments/compare",
    response_model=Comparison,
    summary="Сравнение двух экспериментов по метрике",
    responses={400: {"model": ErrorResponse}, 401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
)
async def compare_experiments(
    left_id: UUID,
    right_id: UUID,
    store: Annotated[ExperimentStore, Depends(get_experiment_store)],
    _actor: Annotated[Actor, Depends(get_current_actor)],
    metric: Annotated[str, Query(min_length=1, max_length=100)] = "micro_f1",
) -> Comparison:
    if left_id == right_id:
        raise HTTPException(status_code=400, detail="Для сравнения нужны два разных эксперимента")

    left_experiment = await store.get_experiment(left_id)
    right_experiment = await store.get_experiment(right_id)
    if left_experiment is None or right_experiment is None:
        raise HTTPException(status_code=404, detail="Один или оба эксперимента не найдены")

    left_metrics = await store.get_metrics(left_id)
    right_metrics = await store.get_metrics(right_id)
    left_metric = next((item for item in left_metrics if item.name == metric), None)
    right_metric = next((item for item in right_metrics if item.name == metric), None)
    if left_metric is None or right_metric is None:
        raise HTTPException(status_code=404, detail=f"Метрика {metric!r} отсутствует в одном из экспериментов")
    if left_metric.unit != right_metric.unit:
        raise HTTPException(status_code=400, detail="Нельзя сравнить метрики с разными единицами измерения")

    return Comparison(
        left=CompareEntry(experiment=left_experiment, metric=left_metric),
        right=CompareEntry(experiment=right_experiment, metric=right_metric),
    )


@router.post(
    "/forward",
    response_model=ForwardResponse,
    response_model_exclude_none=True,
    summary="Извлечение мест из публикации",
    responses={400: {"model": ErrorResponse}, 401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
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
    _actor: Annotated[Actor, Depends(get_current_actor)],
    model: Annotated[ForwardModel, Depends(get_forward_model)],
) -> ForwardResponse:
    try:
        result = await model.forward(body)
    except KeyError:
        raise HTTPException(status_code=404, detail="Сохранённое извлечение не найдено") from None
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from None
    if result.publication != body.publication or result.model_id != body.model_id:
        raise HTTPException(status_code=502, detail="Модель вернула ответ для другого запроса")
    return result


@router.post(
    "/experiments",
    response_model=Experiment,
    status_code=status.HTTP_201_CREATED,
    summary="Создать и поставить эксперимент в очередь",
    responses={401: {"model": ErrorResponse}, 403: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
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
) -> Experiment:
    experiment = Experiment(
        id=uuid4(),
        model_id=None,
        dataset_version=body.dataset_version,
        dataset_sha256=None,
        status="queued",
        source="run",
        config=body.config,
        created_at=datetime.now(timezone.utc),
    )
    await store.save_run(experiment, [], actor.id)
    return experiment


@router.delete(
    "/experiments/{experiment_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Удалить созданный эксперимент",
    responses={401: {"model": ErrorResponse}, 403: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
)
async def delete_experiment(
    experiment_id: UUID,
    store: Annotated[ExperimentStore, Depends(get_experiment_store)],
    actor: Annotated[Actor, Depends(require_editor)],
) -> Response:
    result = await store.delete_run(experiment_id, actor.id)
    if result == "missing":
        raise HTTPException(status_code=404, detail="Эксперимент не найден")
    if result == "forbidden":
        raise HTTPException(status_code=403, detail="Нельзя удалить чужой эксперимент")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
