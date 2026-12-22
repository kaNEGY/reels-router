"""Воспроизводимый офлайн-пересчёт по сохранённым предсказаниям."""

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel

from scripts.evaluate_dataset import evaluate_places

from .experiment_contract import CreateExperiment, Experiment, Metric, MetricReport

ROOT = Path(__file__).resolve().parents[2]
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
    counts, _ = evaluate_places(posts, variants)  # type: ignore[no-untyped-call]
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


class EvaluationUnavailable(Exception):
    """Файлы для воспроизведения отсутствуют или не соответствуют датасету."""


def execute_evaluation(body: CreateExperiment) -> tuple[Experiment, list[Metric]]:
    try:
        reference = next((
            item for item in read_experiments(FIXTURE)
            if item.dataset_version == body.dataset_version and item.config == body.config
        ), None)
    except (OSError, ValueError):
        raise EvaluationUnavailable from None
    if reference is None:
        raise ValueError("Нет предсказаний для этой версии датасета и конфигурации")
    try:
        result = recalculate([reference])
    except (OSError, ValueError):
        raise EvaluationUnavailable from None
    experiment = result.experiments[0].model_copy(update={
        "id": uuid4(), "created_at": datetime.now(UTC), "source": "run", "status": "completed",
    })
    return experiment, result.metrics[0].metrics
