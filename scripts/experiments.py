"""Импорт экспериментов и пересчёт micro-F1 по сохранённым предсказаниям."""

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import create_async_engine

from reels_router.experiment_contract import Experiment, Metric, MetricReport
from reels_router.experiment_store import SQLAlchemyExperimentStore, experiment_url
from reels_router.settings import Settings
from scripts.evaluate_dataset import evaluate_places

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/checkpoint4_experiments.json"
DATASET = ROOT / "dataset/final_dataset.json"
ALIASES = ROOT / "dataset/place_name_aliases.json"


class ExperimentData(BaseModel):
    # Остальные разделы общей фикстуры относятся к API.
    experiments: list[Experiment]
    metrics: list[MetricReport]


def read_experiments(path: Path) -> list[Experiment]:
    source = json.loads(path.read_bytes())
    return [Experiment.model_validate(item) for item in source["experiments"]]


def recalculate(
    experiments: list[Experiment], dataset: Path = DATASET, aliases: Path = ALIASES,
) -> ExperimentData:
    """Считаем по тем же парам предсказание–эталон и формуле, что в ML.ipynb."""
    raw = dataset.read_bytes()
    if raw.startswith(b"version https://git-lfs.github.com/spec/v1"):
        raise ValueError('Загрузите датасет командой git lfs pull --include="dataset/final_dataset.json"')
    digest = hashlib.sha256(raw).hexdigest()
    for item in experiments:
        if item.config.kind != "poi_eval":
            raise ValueError("Для пересчёта по публикациям нужен poi_eval")
        if item.dataset_sha256 is not None and item.dataset_sha256 != digest:
            raise ValueError(f"SHA-256 датасета не совпадает с экспериментом {item.id}")

    posts = json.loads(raw)["publications"]
    variants = json.loads(aliases.read_bytes()) if any(
        item.config.protocol == "reviewed_aliases" for item in experiments
    ) else {}
    counts, _ = evaluate_places(posts, variants)
    reports = []
    for item in experiments:
        rows = counts["exact" if item.config.protocol == "strict" else "reviewed"]
        tp = sum(row["tp"] for row in rows)
        denominator = 2 * tp + sum(row["fp"] + row["fn"] for row in rows)
        if not denominator:
            raise ValueError("Нет предсказаний и эталонных мест для расчёта micro-F1")
        metric = Metric(name="micro_f1", value=2 * tp / denominator, unit="ratio", sample_size=len(posts))
        reports.append(MetricReport(experiment_id=item.id, metrics=[metric]))

    return ExperimentData(
        experiments=[item.model_copy(update={"dataset_sha256": digest}) for item in experiments],
        metrics=reports,
    )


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
