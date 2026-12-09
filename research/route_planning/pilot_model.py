"""Routing model used by the frozen Tokyo pilot."""

import math
from dataclasses import dataclass
from datetime import date

from ortools.constraint_solver import pywrapcp, routing_enums_pb2


DAY_MINUTES = 24 * 60
SKIP_PENALTY = 10_000
LATE_WALK_MULTIPLIER = 1.20
SOLVE_LIMIT_MS = 600


def minute(clock):
    hours, minutes = map(int, clock.split(":"))
    return 60 * hours + minutes


@dataclass(frozen=True)
class Day:
    date: str
    offset: int
    start: int
    latest_start: int
    end: int
    origin: str
    destination: str | None


@dataclass(frozen=True)
class Visit:
    place: str
    duration: int
    required: bool
    priority: int


def day_windows(case):
    first_date = date.fromisoformat(case["days"][0]["date"])
    return [
        Day(
            item["date"],
            (date.fromisoformat(item["date"]) - first_date).days * DAY_MINUTES,
            minute(item["start"]),
            minute(item.get("latest_start", item["start"])),
            minute(item["end"]),
            item["origin"],
            item.get("destination"),
        )
        for item in case["days"]
    ]


def walking_minutes(locations, matrix, multiplier):
    positions = {point["id"]: i for i, point in enumerate(matrix["locations"])}
    result = {}
    for origin, origin_data in locations.items():
        row = positions[origin_data.get("matrix_key", origin)]
        for destination, destination_data in locations.items():
            col = positions[destination_data.get("matrix_key", destination)]
            seconds = matrix["seconds"][row][col]
            if seconds is None or seconds < 0:
                raise ValueError(f"Missing walking route {origin} → {destination}")
            result[origin, destination] = math.ceil(seconds * multiplier / 60)
    return result


def hours_on(location, day):
    return location.get("day_overrides", {}).get(day, location["hours"])


def visit_windows(case, visit, location, days, context, use_reported_hours):
    windows = []
    ticket = context.get("ticket", {})
    lunch = case.get("lunch", {})
    for day in days:
        hours = hours_on(location, day.date)
        if use_reported_hours:
            hours = context.get("reported_hours", {}).get(visit.place, {}).get(day.date, hours)
        if hours is None:
            continue
        first = max(day.start, minute(hours[0]))
        last = min(day.end, minute(hours[1])) - visit.duration
        if entry := location.get("last_entry"):
            last = min(last, minute(entry))
        if ticket.get("place") == visit.place:
            if day.date != ticket["date"]:
                continue
            first = max(first, minute(ticket["from"]))
            last = min(last, minute(ticket["to"]))
        if visit.place == "cafe":
            if day.date != lunch["date"]:
                continue
            first = max(first, minute(lunch["from"]))
            last = min(last, minute(lunch["to"]) - visit.duration)
        if first <= last:
            windows.append((day.offset + first, day.offset + last))
    return windows


def build_plan(case, locations, walk, variant):
    days = day_windows(case)
    context = case["context"] if variant != "baseline" else {}
    landmarks = context.get("landmarks", [])
    durations = context.get("durations", {})
    priorities = context.get("priorities", {})
    candidates = [place for place in case["places"] if place not in landmarks]
    required = set(case["required"])
    if "lunch" in case:
        candidates.append("cafe")
        required.add("cafe")

    visits = [
        Visit(place, durations.get(place, locations[place]["duration"]), place in required,
              priorities.get(place, 1))
        for place in candidates
    ]
    avail = {
        visit.place: visit_windows(
            case, visit, locations[visit.place], days, context, variant == "trust_clip"
        )
        for visit in visits
    }
    blocked = [visit.place for visit in visits if visit.required and not avail[visit.place]]
    skipped = [visit.place for visit in visits if not avail[visit.place] and not visit.required]
    warnings = []
    if context.get("reported_hours") and variant != "trust_clip":
        warnings.append("Использован график площадки на выбранную дату.")
    plan = {
        "status": "unavailable" if blocked else "search_failed",
        "blocked": blocked,
        "ignored": landmarks,
        "skipped": skipped,
        "warnings": warnings,
        "days": [],
    }
    if blocked:
        return plan

    visits = [visit for visit in visits if avail[visit.place]]
    number_of_visits = len(visits)
    node_places = [visit.place for visit in visits]
    starts, ends = [], []
    for day in days:
        starts.append(len(node_places))
        node_places.append(day.origin)
        ends.append(len(node_places))
        node_places.append(day.destination)

    manager = pywrapcp.RoutingIndexManager(len(node_places), len(days), starts, ends)
    routing = pywrapcp.RoutingModel(manager)

    def travel(origin_idx, destination_idx):
        origin = node_places[manager.IndexToNode(origin_idx)]
        destination = node_places[manager.IndexToNode(destination_idx)]
        # Open routes use a dummy end node. The solver can probe callback pairs
        # involving the dummy in either position during search.
        return 0 if origin is None or destination is None else walk[origin, destination]

    def elapsed(origin_idx, destination_idx):
        origin = manager.IndexToNode(origin_idx)
        duration = visits[origin].duration if origin < number_of_visits else 0
        return duration + travel(origin_idx, destination_idx)

    routing.SetArcCostEvaluatorOfAllVehicles(routing.RegisterTransitCallback(travel))
    horizon = max(day.offset + day.end for day in days)
    routing.AddDimension(routing.RegisterTransitCallback(elapsed), horizon, horizon, False, "Time")
    times = routing.GetDimensionOrDie("Time")
    times.SetSpanCostCoefficientForAllVehicles(1)

    for vehicle, day in enumerate(days):
        start_time = times.CumulVar(routing.Start(vehicle))
        start_time.SetRange(day.offset + day.start, day.offset + day.latest_start)
        if day.latest_start > day.start:
            routing.AddVariableMaximizedByFinalizer(start_time)
        end_time = times.CumulVar(routing.End(vehicle))
        end_time.SetRange(day.offset + day.start, day.offset + day.end)
        routing.AddVariableMinimizedByFinalizer(end_time)
    indices = {}
    for node, visit in enumerate(visits):
        index = manager.NodeToIndex(node)
        indices[visit.place] = index
        windows = avail[visit.place]
        variable = times.CumulVar(index)
        variable.SetRange(windows[0][0], windows[-1][1])
        for preceding, following in zip(windows, windows[1:]):
            if preceding[1] + 1 < following[0]:
                variable.RemoveInterval(preceding[1] + 1, following[0] - 1)
        if not visit.required:
            routing.AddDisjunction([index], SKIP_PENALTY * visit.priority)
        routing.AddVariableMinimizedByFinalizer(variable)

    if preference := context.get("preference"):
        place = preference["place"]
        day = next(day for day in days if day.date == preference["date"])
        desired_start = day.offset + minute(preference["from"])
        desired_end = day.offset + minute(preference["to"])
        if any(lo <= desired_end and hi >= desired_start for lo, hi in avail.get(place, [])):
            times.SetCumulVarSoftLowerBound(indices[place], desired_start, 4)
            times.SetCumulVarSoftUpperBound(indices[place], desired_end, 4)
        else:
            warnings.append(f"Желаемое время для «{locations[place]['label']}» недоступно.")

    settings = pywrapcp.DefaultRoutingSearchParameters()
    settings.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PARALLEL_CHEAPEST_INSERTION
    settings.local_search_metaheuristic = routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
    settings.time_limit.FromMilliseconds(SOLVE_LIMIT_MS)
    solution = routing.SolveWithParameters(settings)
    plan["solver_status"] = int(routing.status())
    if solution is None:
        return plan

    plan["status"] = "planned"
    plan["objective"] = solution.ObjectiveValue()
    for vehicle, day in enumerate(days):
        index = routing.Start(vehicle)
        route_start = solution.Value(times.CumulVar(index)) - day.offset
        previous_end = route_start
        previous_place = day.origin
        stops = []
        while not routing.IsEnd(index):
            index = solution.Value(routing.NextVar(index))
            if routing.IsEnd(index):
                break
            visit = visits[manager.IndexToNode(index)]
            start = solution.Value(times.CumulVar(index)) - day.offset
            travel_min = walk[previous_place, visit.place]
            end = start + visit.duration
            stops.append({
                "place": visit.place, "label": locations[visit.place]["label"],
                "start": start, "end": end, "walk": travel_min,
                "wait": start - previous_end - travel_min,
            })
            previous_end, previous_place = end, visit.place
        return_minutes = walk[previous_place, day.destination] if day.destination else 0
        plan["days"].append({
            "date": day.date, "start": route_start, "limit": day.end,
            "end": solution.Value(times.CumulVar(index)) - day.offset,
            "stops": stops, "return_walk": return_minutes,
        })
    skipped.extend(visit.place for visit in visits if solution.Value(routing.ActiveVar(indices[visit.place])) == 0)
    return plan
