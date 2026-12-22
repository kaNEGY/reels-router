"""Alembic управляет только таблицами экспериментов в общей схеме проекта."""

import asyncio

from alembic import context
from sqlalchemy.ext.asyncio import create_async_engine

from reels_router.experiment_store import Base, experiment_url
from reels_router.settings import Settings


def include_name(name, type_, parent_names):
    if type_ == "schema":
        return name == Base.metadata.schema
    if type_ == "table":
        return parent_names["schema_qualified_table_name"] in Base.metadata.tables
    return True


def migrate(connection):
    context.configure(
        connection=connection, target_metadata=Base.metadata,
        include_schemas=True, include_name=include_name,
    )
    with context.begin_transaction():
        context.run_migrations()


async def online():
    engine = create_async_engine(experiment_url(Settings()))
    try:
        async with engine.connect() as connection:
            await connection.run_sync(migrate)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    context.configure(dialect_name="postgresql", literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    asyncio.run(online())
