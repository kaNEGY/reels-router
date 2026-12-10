"""Тестовое построение маршрута по подтверждённым точкам задачи."""

from datetime import date
from typing import Annotated
from uuid import UUID

from pydantic import Field, model_validator

from src.itinerary import run_pipeline
from src.itinerary_types import (
    Clock, Day, Duration, InputModel, ItineraryRequest, Latitude, Longitude,
    Opening, Place, Priority, Text, TravelMatrix, minutes,
)
from src.route_context import RouteContext
from src.route_matrix import prepare_walk
from src.route_planning import plan_routes

BASE_ID = "base"
MAX_VISITS = 10


class Origin(InputModel):
    name: Text
    lat: Latitude
    lon: Longitude


class VisitOptions(InputModel):
    duration_min: Duration
    required: bool = False
    opening: dict[date, list[Opening]] = Field(default_factory=dict)


class ReviewedAdvice(InputModel):
    source_ref: Text
    duration_min: Duration | None = None
    priority: Priority | None = None

    @model_validator(mode="after")
    def has_effect(self):
        if self.duration_min is None and self.priority is None:
            raise ValueError("У совета должна быть длительность или приоритет")
        return self


class RoutePilotRequest(InputModel):
    dates: list[date] = Field(min_length=1, max_length=3)
    start: Clock
    finish: Clock
    origin: Origin
    visits: dict[UUID, VisitOptions] = Field(min_length=1, max_length=MAX_VISITS)
    matrix: TravelMatrix
    reviewed_advice: dict[UUID, ReviewedAdvice] = Field(default_factory=dict, max_length=MAX_VISITS)
    walk_buffer: Annotated[float, Field(ge=1, le=2)] = 1
    include_reference: bool = False

    @model_validator(mode="after")
    def validate_pilot(self):
        if len(set(self.dates)) != len(self.dates) or (max(self.dates) - min(self.dates)).days > 6:
            raise ValueError("Нужны разные даты в пределах одной недели")
        if minutes(self.start) >= minutes(self.finish):
            raise ValueError("Начало должно быть раньше конца дня")
        if not self.reviewed_advice.keys() <= self.visits.keys():
            raise ValueError("Совет ссылается на точку вне маршрута")
        if {point.id for point in self.matrix.locations} != {BASE_ID, *map(str, self.visits)}:
            raise ValueError("Матрица должна содержать базу и ровно выбранные точки")
        if any(point.lat is None or point.lon is None for point in self.matrix.locations):
            raise ValueError("Для каждой точки матрицы нужны координаты")
        return self


def confirmed_candidates(job):
    candidates = {}
    for mention in job["places"]:
        selected = mention["candidate_id"]
        if not mention["has_selection"] or selected is None:
            continue
        for candidate in mention["candidates"]:
            if candidate["id"] == selected:
                candidates[selected] = (candidate, mention)
                break
    return candidates


def reference_plans(request, matrix):
    """Эталон №12 для ослабленной задачи с равными приоритетами и без календаря."""
    walk = prepare_walk(request, matrix)
    pois = [{"id": place.id, "visit_minutes": place.duration_min or 0} for place in request.places]
    ids = [place.id for place in request.places]
    seconds = [
        [None if walk[a, b] is None else 60 * walk[a, b] for b in ids]
        for a in ids
    ]
    first = request.days[0]
    budget = minutes(first.finish_by) - minutes(first.earliest_start)
    return {
        "scope": "equal_priority_no_opening",
        "plans": {
            method: plan_routes(pois, seconds, days=len(request.days), budget_minutes=budget, method=method)
            for method in ("exact", "two_opt")
        },
    }


def plan_confirmed_job(job, body):
    candidates = confirmed_candidates(job)
    places = [Place(id=BASE_ID, visit=False, **body.origin.model_dump())]
    references, used_provider_ids = [], set()
    for candidate_id, options in body.visits.items():
        if candidate_id not in candidates:
            raise ValueError(f"Место {candidate_id} не подтверждено в этой задаче")
        candidate, mention = candidates[candidate_id]
        provider_id = candidate["provider_place_id"]
        if provider_id and provider_id in used_provider_ids:
            raise ValueError("Несколько подтверждённых кандидатов ведут к одному месту")
        used_provider_ids.add(provider_id)
        places.append(Place(
            id=str(candidate_id), name=candidate["label"], lat=candidate["latitude"],
            lon=candidate["longitude"], **options.model_dump(),
        ))
        references.append({"candidate_id": str(candidate_id), "mention_id": str(mention["id"]),
                           "video_id": str(mention["video_id"]), "name": candidate["label"]})
    request = ItineraryRequest(
        places=places, days=[
            Day(date=day, start_id=BASE_ID, end_id=BASE_ID, earliest_start=body.start, finish_by=body.finish)
            for day in sorted(body.dates)
        ],
        walk_buffer=body.walk_buffer,
    )
    empty_context = RouteContext(signals=[])
    output = {"job_id": str(job["id"]), "confirmed_places": references,
              "plan": run_pipeline(request, matrix=body.matrix, context=empty_context).plan}
    if body.reviewed_advice:
        overrides = {
            str(candidate_id): advice.model_dump(exclude={"source_ref"}, exclude_none=True)
            for candidate_id, advice in body.reviewed_advice.items()
        }
        updated = [place.model_copy(update=overrides[place.id]) if place.id in overrides else place
                   for place in places]
        reviewed_request = request.model_copy(update={"places": updated})
        output["plan_with_reviewed_advice"] = run_pipeline(
            reviewed_request, matrix=body.matrix, context=empty_context
        ).plan
        output["reviewed_advice"] = {
            str(candidate_id): advice.model_dump(exclude_none=True)
            for candidate_id, advice in body.reviewed_advice.items()
        }
    if body.include_reference:
        output["reference"] = reference_plans(request, body.matrix)
    return output
