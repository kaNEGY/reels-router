"""FastAPI для проверки research-части с PostgreSQL и без воркеров пайплайна."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request, Response
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from .experiment_contract import HealthResponse
from .experiment_forward import ResearchForward
from .experiment_store import SQLAlchemyExperimentStore, experiment_url
from .experiments_api import install_research_routes
from .providers import OpenAICompatible
from .settings import Settings


def configure_research(
    app: FastAPI, settings: Settings, engine: AsyncEngine, client: httpx.AsyncClient | None,
) -> None:
    provider = None
    if settings.research_enable_live and client is not None and all((
        settings.glm_base_url, settings.glm_api_key, settings.glm_model, settings.glm_provider,
        settings.glm_reasoning_effort,
    )) and settings.glm_expected_model == "glm-5.3-flash":
        provider = OpenAICompatible(
            client, settings.glm_base_url, settings.glm_api_key, settings.glm_model,
            settings.glm_provider,
            {
                "temperature": settings.glm_temperature,
                "top_p": settings.glm_top_p,
                "reasoning_effort": settings.glm_reasoning_effort,
                "response_format": {"type": "json_object"},
            },
            expected_model=settings.glm_expected_model,
            retry_429=False,
            visual_defaults=False,
            split_visual_on_error=False,
        )

    app.state.experiment_store = SQLAlchemyExperimentStore(engine)
    app.state.experiment_engine = engine
    app.state.forward_model = ResearchForward(provider, settings.extraction_top_n)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = Settings()
    engine = create_async_engine(experiment_url(settings), connect_args={"timeout": 5})
    try:
        # Внешний таймаут живого запроса охватывает все группы кадров и текстовый этап.
        async with httpx.AsyncClient(timeout=125) as client:
            configure_research(app, settings, engine, client)
            yield
    finally:
        await engine.dispose()


app = FastAPI(title="Reels Router Research API", lifespan=lifespan)
install_research_routes(app)


@app.get(
    "/health", response_model=HealthResponse,
    responses={503: {"model": HealthResponse, "description": "База или таблицы недоступны"}},
)
async def health(request: Request, response: Response) -> HealthResponse:
    engine: AsyncEngine = request.app.state.experiment_engine
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1 FROM reels_router.experiments LIMIT 1"))
    except (OSError, SQLAlchemyError, TimeoutError):
        response.status_code = 503
        return HealthResponse(status="unavailable")
    return HealthResponse(status="ready")
