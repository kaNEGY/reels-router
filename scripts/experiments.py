"""Импорт экспериментов и пересчёт micro-F1 по сохранённым предсказаниям."""

import argparse
import asyncio
from pathlib import Path
from uuid import UUID

from sqlalchemy.ext.asyncio import create_async_engine

from reels_router.experiment_contract import MetricReport
from reels_router.experiment_evaluation import (
    ALIASES,
    DATASET,
    FIXTURE,
    ExperimentData,
    read_experiments,
    recalculate,
)
from reels_router.experiment_store import SQLAlchemyExperimentStore, experiment_url
from reels_router.settings import Settings


async def process_run(store: SQLAlchemyExperimentStore, run_id: UUID, owner_id: str) -> MetricReport:
    run = await store.get_experiment(run_id)
    if run is None or run.source != "run" or run.status != "queued":
        raise ValueError("Ожидается запуск со статусом queued")
    # В запросе API нет идентификатора модели и хеша. Берём их из описания
    # эксперимента с теми же данными и протоколом, без чтения готовых оценок.
    reference = next((
        item for item in read_experiments(FIXTURE)
        if item.dataset_version == run.dataset_version and item.config == run.config
    ), None)
    if reference is None or not reference.model_id or not reference.dataset_sha256:
        raise ValueError("Нет сохранённых предсказаний для этой версии и конфигурации")
    if run.model_id not in (None, reference.model_id) or run.dataset_sha256 not in (None, reference.dataset_sha256):
        raise ValueError("Модель или SHA-256 запуска не соответствуют сохранённым предсказаниям")
    result = recalculate([reference]).metrics[0]
    await store.complete_run(
        run, result.metrics, owner_id,
        model_id=reference.model_id, dataset_sha256=reference.dataset_sha256,
    )
    return MetricReport(experiment_id=run_id, metrics=result.metrics)


async def database_command(args: argparse.Namespace) -> None:
    engine = create_async_engine(experiment_url(Settings()))
    try:
        store = SQLAlchemyExperimentStore(engine)
        if args.command == "run":
            report = await process_run(store, args.run_id, args.owner_id)
            print(report.model_dump_json(indent=2))
        else:
            data = ExperimentData.model_validate_json(args.file.read_bytes())
            await store.import_experiments(data.experiments, data.metrics)
            count = sum(len(r.metrics) for r in data.metrics)
            print(f"Обработано экспериментов: {len(data.experiments)}, метрик: {count}")
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    load = commands.add_parser("import", help="Загрузить эксперименты и метрики в PostgreSQL")
    load.add_argument("file", type=Path, nargs="?", default=FIXTURE)
    run = commands.add_parser("run", help="Пересчитать и сохранить свой запуск из очереди")
    run.add_argument("run_id", type=UUID)
    run.add_argument("--owner-id", required=True)
    calculate = commands.add_parser("recalculate", help="Пересчитать результаты без БД и сетевых вызовов")
    calculate.add_argument("file", type=Path, nargs="?", default=FIXTURE)
    calculate.add_argument("--dataset", type=Path, default=DATASET)
    calculate.add_argument("--aliases", type=Path, default=ALIASES)
    calculate.add_argument("--output", type=Path, help="Сохранить JSON для последующего импорта")
    args = parser.parse_args()
    if args.command != "recalculate":
        asyncio.run(database_command(args))
        return

    result = recalculate(read_experiments(args.file), args.dataset, args.aliases).model_dump_json(indent=2)
    if args.output:
        args.output.write_text(result + "\n", encoding="utf-8")
    else:
        print(result)


if __name__ == "__main__":
    main()
