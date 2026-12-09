"""Пайплайн маршрутизации и запуск через python -m src.itinerary."""

import argparse
import json
from dataclasses import dataclass
from pathlib import Path
import sys

from .geoapify_places import GeoapifyClient, load_api_key
from .itinerary_types import ItineraryRequest, TravelMatrix
from .route_context import GROQ_MODEL, GroqContextClient, RouteContext, check_context
from .route_matrix import fetch_matrix
from .route_planner import plan_itinerary


@dataclass(frozen=True)
class ItineraryRun:
    plan: dict
    matrix: TravelMatrix
    extracted: RouteContext


def run_pipeline(request, *, matrix=None, context=None, geoapify=None, groq=None):
    """Принимает проверенные точки. Клиенты нужны для свежих матрицы и контекста."""
    warnings = []
    context_source = "provided"
    if context is None:
        if not request.text_sources() or not request.visit_catalog():
            context_source = "empty"
            context = RouteContext(signals=[])
        else:
            if groq is None:
                raise ValueError("Для текста Reels нужен клиент Groq или сохранённый контекст")
            try:
                context = groq.extract(request)
                context_source = GROQ_MODEL
            except RuntimeError as error:
                context_source = "unavailable"
                context = RouteContext(signals=[])
                warnings.append({"code": "context_unavailable", "message": str(error)})
    checked, rejected = check_context(request, context)
    if matrix is None:
        if geoapify is None:
            raise ValueError("Нужен клиент Geoapify или сохранённая матрица")
        matrix = fetch_matrix(request, geoapify)

    plan = plan_itinerary(request, matrix, checked)
    plan["context"] = {"source": context_source, "signals": [signal.model_dump() for signal in checked]}
    plan["warnings"].extend(warnings)
    plan["warnings"].extend({"code": "context_signal_rejected", "message": reason} for reason in rejected)
    return ItineraryRun(plan, matrix, context)


def _read_model(path, model):
    return model.model_validate_json(path.read_text(encoding="utf-8-sig"))


def _save(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content + "\n", encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Пеший маршрут по подтверждённым точкам из Reels")
    parser.add_argument("request", type=Path, help="Даты, подтверждённые места и тексты Reels в JSON")
    parser.add_argument("--matrix", type=Path, help="Сохранённая матрица вместо запроса к Geoapify")
    context = parser.add_mutually_exclusive_group()
    context.add_argument("--context", type=Path, help="Сохранённый ответ извлечения вместо запроса к Groq")
    context.add_argument("--skip-context", action="store_true", help="Расчёт по подтверждённым полям")
    parser.add_argument("--env-file", type=Path, default=Path(".env"), help="Локальный файл API-ключей")
    parser.add_argument("--save-matrix", type=Path, help="Сохранить использованную матрицу")
    parser.add_argument("--save-context", type=Path, help="Сохранить ответ извлечения для повторных прогонов")
    parser.add_argument("--output", type=Path, help="Путь для результата. По умолчанию печать в stdout")
    args = parser.parse_args(argv)
    try:
        request = _read_model(args.request, ItineraryRequest)
        matrix = _read_model(args.matrix, TravelMatrix) if args.matrix else None
        extracted = _read_model(args.context, RouteContext) if args.context else None
        if args.skip_context:
            extracted = RouteContext(signals=[])
        groq = None
        if extracted is None and request.text_sources() and request.visit_catalog():
            groq = GroqContextClient(load_api_key(args.env_file, "GROQ_API_KEY"))
        geoapify = None if matrix is not None else GeoapifyClient(load_api_key(args.env_file))
        run = run_pipeline(request, matrix=matrix, context=extracted, geoapify=geoapify, groq=groq)
        if args.save_matrix:
            _save(args.save_matrix, run.matrix.model_dump_json(indent=2))
        if args.save_context and run.plan["context"]["source"] != "unavailable":
            _save(args.save_context, run.extracted.model_dump_json(indent=2))
        content = json.dumps(run.plan, ensure_ascii=False, indent=2)
        if args.output:
            _save(args.output, content)
        else:
            print(content)
    except (OSError, ValueError, RuntimeError) as error:
        print(str(error), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
