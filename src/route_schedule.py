"""Часы посещения и проверка готового плана."""

from dataclasses import dataclass

from .itinerary_types import Day, Place, Relation, format_clock, minutes
from .route_context import PERIODS


DAY_MINUTES = 24 * 60
DEFAULT_DURATION = {
    "museum": 60,
    "shopping": 30,
    "viewpoint": 45,
    "temple": 25,
    "park": 30,
    "cafe": 30,
}
Window = tuple[int, int]


@dataclass(frozen=True)
class TripDay:
    config: Day
    offset: int

    @property
    def earliest(self):
        return self.offset + minutes(self.config.earliest_start)

    @property
    def latest(self):
        return self.offset + minutes(self.config.latest_start or self.config.earliest_start)

    @property
    def finish(self):
        return self.offset + minutes(self.config.finish_by)


@dataclass(frozen=True)
class Visit:
    id: str
    place: Place
    duration: int
    priority: int
    required: bool
    lunch_on: TripDay | None = None

    @property
    def booking(self):
        return self.place.booking if self.lunch_on is None else None

    @property
    def name(self):
        return f"Обед · {self.place.name}" if self.lunch_on else self.place.name


@dataclass(frozen=True)
class Stop:
    visit: Visit
    start: int
    travel: int
    wait: int

    @property
    def end(self):
        return self.start + self.visit.duration


@dataclass(frozen=True)
class Schedule:
    day: TripDay
    start: int
    end: int
    stops: tuple[Stop, ...]
    return_walk: int


def build_days(request):
    ordered = sorted(request.days, key=lambda day: day.date)
    return [TripDay(day, (day.date - ordered[0].date).days * DAY_MINUTES) for day in ordered]


def build_visits(request, days, signals):
    # При конфликте пожеланий берём то, что сказал пользователь.
    by_kind = {}
    for signal in sorted(signals, key=lambda entry: entry.source_id != "user"):
        by_kind.setdefault((signal.place_id, signal.kind), signal.value)
    keep_visits = {place.id for place in request.places if place.required or place.booking}
    for rule in request.confirmed_rules:
        keep_visits.update((rule.first, rule.second))
    keep_visits.update(
        signal.place_id for signal in signals if signal.kind == "role" and signal.value == "visit"
    )
    visits, landmarks = [], []
    for place in request.places:
        if not place.visit:
            continue
        if by_kind.get((place.id, "role")) == "landmark" and place.id not in keep_visits:
            landmarks.append(place.id)
            continue
        default_duration = DEFAULT_DURATION.get(place.category, 30)
        duration = place.duration_min or by_kind.get((place.id, "duration")) or default_duration
        priority = place.priority or by_kind.get((place.id, "priority")) or 1
        visits.append(Visit(place.id, place, duration, priority, place.required or bool(place.booking)))
    places = {place.id: place for place in request.places}
    for day in days:
        lunch = day.config.lunch
        if lunch:
            visits.append(Visit(day.config.lunch_id, places[lunch.place_id], lunch.duration_min, 1, True, day))
    return visits, landmarks


def merge_windows(windows: list[Window]) -> list[Window]:
    merged = []
    for first, last in sorted(windows):
        if merged and first <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], last))
        else:
            merged.append((first, last))
    return merged


def start_windows(visit: Visit, days: list[TripDay]) -> list[Window]:
    windows = []
    booking = visit.booking
    for day in days:
        if booking and booking.date != day.config.date:
            continue
        if visit.lunch_on and visit.lunch_on != day:
            continue
        earliest = day.earliest
        latest = day.finish - visit.duration
        if booking:
            start = day.offset + minutes(booking.start)
            earliest, latest = max(earliest, start), min(latest, start)
        if visit.lunch_on:
            lunch = day.config.lunch
            earliest = max(earliest, day.offset + minutes(lunch.earliest))
            latest = min(latest, day.offset + minutes(lunch.latest_end) - visit.duration)

        opening = visit.place.opening.get(day.config.date)
        if opening is None:
            if earliest <= latest:
                windows.append((earliest, latest))
            continue
        for interval in opening:
            first = max(earliest, day.offset + minutes(interval.opens))
            last = min(latest, day.offset + minutes(interval.closes) - visit.duration)
            if interval.last_entry is not None:
                last = min(last, day.offset + minutes(interval.last_entry))
            if first <= last:
                windows.append((first, last))
    return merge_windows(windows)


def context_preferences(request, days, visits, signals):
    places = {visit.id: visit for visit in visits}
    slots, relations = {}, []
    for signal in sorted(signals, key=lambda entry: entry.source_id != "user"):
        if signal.kind in ("before", "same_day"):
            rule = Relation(kind=signal.kind, first=signal.place_id, second=signal.other_id)
            if rule not in request.confirmed_rules and rule not in relations:
                relations.append(rule)
            continue
        if signal.kind != "prefer_time" or signal.place_id in slots or signal.place_id not in places:
            continue
        windows = []
        for day in days:
            if signal.day is not None and signal.day != day.config.date.isoformat():
                continue
            if signal.value == "sunset":
                sunset = request.sunset_by_date.get(day.config.date)
                if sunset is None:
                    continue
                last = minutes(sunset)
                first = max(0, last - places[signal.place_id].duration + 1)
            else:
                start, end = PERIODS[signal.value] if signal.value in PERIODS else signal.value.split("-")
                first, last = minutes(start), minutes(end)
            windows.append((day.offset + first, day.offset + last))
        slots[signal.place_id] = (signal.value, windows)
    return slots, relations


def relation_met(rule, stops):
    first, second = stops.get(rule.first), stops.get(rule.second)
    if first is None or second is None:
        return False
    first_day, first_stop = first
    second_day, second_stop = second
    if rule.kind == "same_day":
        return first_day == second_day
    return first_stop.end <= second_stop.start


def stop_index(schedules):
    return {
        stop.visit.id: (schedule.day.config.date, stop)
        for schedule in schedules for stop in schedule.stops
    }


def audit(schedules, visits, walk, confirmed_rules):
    """Сверяет готовый план с часами работы, билетами и временем ходьбы."""
    seen = set()
    for route in schedules:
        day = route.day
        if not day.earliest <= route.start <= day.latest or route.end > day.finish:
            raise RuntimeError("Решатель выдал время за границами дня")
        previous_place = day.config.start_id
        previous_end = route.start
        for stop in route.stops:
            visit = stop.visit
            transfer = walk[previous_place, visit.place.id]
            if transfer is None or stop.travel != transfer or stop.wait < 0:
                raise RuntimeError(f"Недоступный переход в плане к {visit.id}")
            if stop.start != previous_end + transfer + stop.wait or stop.end > day.finish:
                raise RuntimeError(f"Расписание визита {visit.id} не согласовано с дорогой")
            if visit.id in seen:
                raise RuntimeError(f"Решатель повторно запланировал визит {visit.id}")
            seen.add(visit.id)

            visit_start = stop.start - day.offset
            visit_end = stop.end - day.offset
            opening = visit.place.opening.get(day.config.date)
            if opening is not None and not any(
                minutes(interval.opens) <= visit_start and visit_end <= minutes(interval.closes)
                and (interval.last_entry is None or visit_start <= minutes(interval.last_entry))
                for interval in opening
            ):
                raise RuntimeError(f"Визит {visit.id} вне часов работы")
            booking = visit.booking
            if booking and (booking.date != day.config.date or visit_start != minutes(booking.start)):
                raise RuntimeError(f"Визит {visit.id} не совпадает с билетом")
            if visit.lunch_on:
                lunch = visit.lunch_on.config.lunch
                if visit.lunch_on != day or visit_start < minutes(lunch.earliest):
                    raise RuntimeError("Обед запланирован не в выбранный день или раньше его окна")
                if visit_end > minutes(lunch.latest_end):
                    raise RuntimeError("Обед заканчивается позже своего окна")
            previous_place, previous_end = visit.place.id, stop.end
        back = walk[previous_place, day.config.end_id] if day.config.end_id else 0
        if back is None or back != route.return_walk or previous_end + back > route.end:
            raise RuntimeError("Финиш маршрута недоступен в указанное время")

    if any(visit.required and visit.id not in seen for visit in visits):
        raise RuntimeError("Решатель пропустил обязательный визит")
    stops = stop_index(schedules)
    for rule in confirmed_rules:
        if rule.first in stops and rule.second in stops and not relation_met(rule, stops):
            raise RuntimeError("В расписании нарушено подтверждённое правило порядка или группы")


def format_schedule(schedule):
    day = schedule.day
    offset = day.offset
    return {
        "date": day.config.date.isoformat(),
        "origin_id": day.config.start_id,
        "destination_id": day.config.end_id,
        "start": format_clock(schedule.start - offset),
        "end": format_clock(schedule.end - offset),
        "return_walk_min": schedule.return_walk,
        "stops": [
            {
                "id": stop.visit.id,
                "place_id": stop.visit.place.id,
                "name": stop.visit.name,
                "kind": "lunch" if stop.visit.lunch_on else "visit",
                "arrive": format_clock(stop.start - stop.wait - offset),
                "start": format_clock(stop.start - offset),
                "end": format_clock(stop.end - offset),
                "walk_min": stop.travel,
                "wait_min": stop.wait,
            }
            for stop in schedule.stops
        ],
    }
