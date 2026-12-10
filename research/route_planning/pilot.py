"""Повторяет пилот по Токио на сохранённой матрице."""

import json
from pathlib import Path

import ortools

from pilot_audit import audit, measure
from pilot_model import LATE_WALK_MULTIPLIER, SOLVE_LIMIT_MS, build_plan, walking_minutes

ROOT = Path(__file__).parent


def read_json(name):
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


def main():
    dataset = read_json("tokyo_cases.json")
    raw_matrix = read_json("walk_matrix.json")
    locations = dataset["locations"]
    walk = walking_minutes(locations, raw_matrix, 1)
    stress_walk = walking_minutes(locations, raw_matrix, LATE_WALK_MULTIPLIER)
    results = []
    for case in dataset["cases"]:
        baseline = build_plan(case, locations, walk, "baseline")
        contextual = build_plan(case, locations, walk, "context")
        assert not audit(case, baseline, locations, walk, check_request=False), case["id"]
        assert not audit(case, contextual, locations, walk), case["id"]
        row = {
            "id": case["id"], "title": case["title"], "text": case["text"], "group": case["group"],
            "goal": case["goal"]["label"],
            "baseline": measure(case, baseline, locations, walk, stress_walk),
            "context": measure(case, contextual, locations, walk, stress_walk),
        }
        if contextual["status"] == "planned":
            buffered = build_plan(case, locations, stress_walk, "context")
            row["buffered"] = measure(case, buffered, locations, stress_walk, stress_walk)
            assert not row["buffered"]["issues"], (case["id"], row["buffered"]["issues"])
        if "flex_start_until" in case:
            flexible_case = dict(case, days=[dict(case["days"][0], latest_start=case["flex_start_until"])])
            flexible = build_plan(flexible_case, locations, walk, "context")
            row["flexible_start"] = measure(flexible_case, flexible, locations, walk, stress_walk)
            assert row["flexible_start"]["goal_met"], case["id"]
            assert row["flexible_start"]["metrics"]["wait"] <= row["context"]["metrics"]["wait"], case["id"]
        if case["id"] == "closure":
            unsafe = build_plan(case, locations, walk, "trust_clip")
            row["trust_clip"] = measure(case, unsafe, locations, walk, stress_walk)
            assert any(issue["code"] == "outside_hours" for issue in row["trust_clip"]["issues"])
        if case["id"] == "neutral":
            assert baseline["days"] == contextual["days"]
        if case["id"] == "soft_conflict":
            assert contextual["warnings"] and baseline["days"] == contextual["days"]
        results.append(row)

    place_names = {place: loc["label"] for place, loc in locations.items()}
    (ROOT / "pilot_results.json").write_text(json.dumps({
        "ortools": ortools.__version__,
        "minutes_rounded_up": True,
        "timezone": dataset["timezone"],
        "walk_stress_multiplier": LATE_WALK_MULTIPLIER,
        "solve_limit_ms": SOLVE_LIMIT_MS,
        "places": place_names,
        "cases": results,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for result in results:
        baseline = result["baseline"]
        contextual = result["context"]
        base_metrics = baseline["metrics"]
        context_metrics = contextual["metrics"]
        print(
            f"{result['title']} | цель {int(baseline['goal_met'])} -> {int(contextual['goal_met'])} "
            f"| визиты {base_metrics['visits']} -> {context_metrics['visits']} "
            f"| пешком {base_metrics['walk']} -> {context_metrics['walk']} мин "
            f"| ожидание {base_metrics['wait']} -> {context_metrics['wait']} мин"
        )


if __name__ == "__main__":
    main()
