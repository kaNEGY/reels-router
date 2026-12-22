"""Хранилище экспериментов PostgreSQL для API и CLI."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import (
    URL,
    BigInteger,
    CheckConstraint,
    DateTime,
    Double,
    ForeignKey,
    Index,
    MetaData,
    String,
    delete,
    func,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .experiment_contract import (
    Experiment,
    ExperimentFilters,
    ExperimentPage,
    ExperimentStore,
    Metric,
    MetricReport,
)
from .settings import Settings


def experiment_url(settings: Settings) -> URL:
    return URL.create(
        "postgresql+asyncpg", username=settings.pg_user, password=settings.pg_password,
        host=settings.pg_host, port=settings.pg_port, database=settings.pg_database,
        query={"ssl": settings.pg_sslmode},
    )


class Base(DeclarativeBase):
    metadata = MetaData(schema="reels_router")


class ExperimentRow(Base):
    __tablename__ = "experiments"
    __table_args__ = (
        CheckConstraint(
            "(source = 'imported' AND owner_id IS NULL) OR "
            "(source = 'run' AND owner_id IS NOT NULL AND owner_id <> '')",
            name="ck_experiments_owner",
        ),
        Index("ix_experiments_created_at_id", "created_at", "id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    model_id: Mapped[str | None]
    dataset_version: Mapped[str] = mapped_column(String(100))
    dataset_sha256: Mapped[str | None]
    status: Mapped[str]
    source: Mapped[str]
    config: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    owner_id: Mapped[str | None]


class MetricRow(Base):
    __tablename__ = "experiment_metrics"
    __table_args__ = (CheckConstraint("sample_size >= 0", name="ck_metrics_sample_size"),)

    experiment_id: Mapped[UUID] = mapped_column(
        ForeignKey(ExperimentRow.id, ondelete="CASCADE"), primary_key=True,
    )
    name: Mapped[str] = mapped_column(primary_key=True)
    split: Mapped[str] = mapped_column(primary_key=True)
    value: Mapped[float] = mapped_column(Double)
    unit: Mapped[str]
    sample_size: Mapped[int | None] = mapped_column(BigInteger)


class SQLAlchemyExperimentStore(ExperimentStore):
    def __init__(self, source: AsyncEngine | AsyncSession) -> None:
        self.source = source

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[AsyncSession]:
        if isinstance(self.source, AsyncSession):
            yield self.source
        else:
            async with AsyncSession(self.source) as session:
                yield session

    async def list_experiments(self, filters: ExperimentFilters) -> ExperimentPage:
        query = select(ExperimentRow)
        if filters.dataset_version is not None:
            query = query.where(ExperimentRow.dataset_version == filters.dataset_version)
        if filters.status is not None:
            query = query.where(ExperimentRow.status == filters.status)
        if filters.kind is not None:
            query = query.where(ExperimentRow.config["kind"].astext == filters.kind)

        page = query.order_by(ExperimentRow.created_at, ExperimentRow.id)
        async with self._session() as session:
            total = await session.scalar(select(func.count()).select_from(query.subquery()))
            rows = await session.scalars(page.limit(filters.limit).offset(filters.offset))
            return ExperimentPage(
                items=[Experiment.model_validate(row, from_attributes=True) for row in rows],
                total=total, limit=filters.limit, offset=filters.offset,
            )

    async def get_experiment(self, experiment_id: UUID) -> Experiment | None:
        async with self._session() as session:
            row = await session.get(ExperimentRow, experiment_id)
            return Experiment.model_validate(row, from_attributes=True) if row else None

    async def get_metrics(self, experiment_id: UUID) -> list[Metric]:
        query = select(MetricRow).where(MetricRow.experiment_id == experiment_id)
        async with self._session() as session:
            rows = await session.scalars(query.order_by(MetricRow.name, MetricRow.split))
            return [Metric.model_validate(row, from_attributes=True) for row in rows]

    async def save_run(self, experiment: Experiment, metrics: list[Metric], owner_id: str) -> None:
        if experiment.source != "run" or not owner_id:
            raise ValueError("Для запуска нужны source=run и владелец")
        async with self._session() as session, session.begin():
            await _save(session, experiment, metrics, owner_id)

    async def complete_run(
        self, queued: Experiment, metrics: list[Metric], owner_id: str, *,
        model_id: str, dataset_sha256: str,
    ) -> None:
        # За время расчёта запуск могли изменить или удалить. Не создаём его повторно.
        async with self._session() as session, session.begin():
            row = await session.get(ExperimentRow, queued.id, with_for_update=True)
            if row is None or row.source != "run" or row.owner_id != owner_id:
                raise ValueError("Запуск владельца не найден")
            if row.status != "queued" or Experiment.model_validate(row, from_attributes=True) != queued:
                raise ValueError("Запуск изменился или уже обработан")
            row.status = "completed"
            row.model_id = model_id
            row.dataset_sha256 = dataset_sha256
            await _replace_metrics(session, queued.id, metrics)

    async def import_experiments(
        self, experiments: list[Experiment], reports: list[MetricReport],
    ) -> None:
        by_id = {report.experiment_id: report.metrics for report in reports}
        ids = {item.id for item in experiments}
        if len(ids) != len(experiments) or len(by_id) != len(reports) or ids != by_id.keys():
            raise ValueError("Для каждого эксперимента нужен ровно один отчёт с тем же UUID")
        if any(item.source != "imported" for item in experiments):
            raise ValueError("Импорт принимает только source=imported")
        async with self._session() as session, session.begin():
            for item in sorted(experiments, key=lambda exp: exp.id):
                await _save(session, item, by_id[item.id], None)

    async def delete_run(
        self, experiment_id: UUID, owner_id: str,
    ) -> Literal["deleted", "missing", "forbidden"]:
        async with self._session() as session, session.begin():
            row = await session.get(ExperimentRow, experiment_id, with_for_update=True)
            if row is None:
                return "missing"
            if row.source != "run" or row.owner_id != owner_id:
                return "forbidden"
            await session.delete(row)
            return "deleted"


async def _save(
    session: AsyncSession, experiment: Experiment, metrics: list[Metric], owner_id: str | None,
) -> None:
    # ON CONFLICT блокирует родительскую строку на всё время замены её метрик.
    values = experiment.model_dump(exclude={"id", "source"})
    statement = insert(ExperimentRow).values(
        id=experiment.id, source=experiment.source, owner_id=owner_id, **values,
    ).on_conflict_do_update(
        index_elements=[ExperimentRow.id], set_=values,
        where=(ExperimentRow.source == experiment.source) & (ExperimentRow.owner_id == owner_id),
    ).returning(ExperimentRow.id)
    if await session.scalar(statement) is None:
        raise ValueError("UUID уже занят другим владельцем или источником")
    await _replace_metrics(session, experiment.id, metrics)


async def _replace_metrics(session: AsyncSession, experiment_id: UUID, metrics: list[Metric]) -> None:
    await session.execute(delete(MetricRow).where(MetricRow.experiment_id == experiment_id))
    session.add_all(MetricRow(experiment_id=experiment_id, **metric.model_dump()) for metric in metrics)
