"""Планирует порядок и время визитов через OR-Tools."""

from dataclasses import dataclass

from ortools.constraint_solver import pywrapcp, routing_enums_pb2

from .route_matrix import prepare_walk
from .route_schedule import (
    Schedule,
    Stop,
    audit,
    build_days,
    build_visits,
    context_preferences,
    format_schedule,
    merge_windows,
    relation_met,
    start_windows,
    stop_index,
)


SOLVE_LIMIT_MS = 600


@dataclass(frozen=True)
class SearchResult:
    schedules: tuple[Schedule, ...] | None
    objective: int
    status: int


def _solve(days, visits, walk, windows, relations):
    nodes = [visit.place.id for visit in visits]
    starts, ends = [], []
    for day in days:
        starts.append(len(nodes))
        nodes.append(day.config.start_id)
        ends.append(len(nodes))
        nodes.append(day.config.end_id)
    manager = pywrapcp.RoutingIndexManager(len(nodes), len(days), starts, ends)
    routing = pywrapcp.RoutingModel(manager)
    horizon = max(day.finish for day in days)

    def travel(origin_idx, destination_idx):
        origin = nodes[manager.IndexToNode(origin_idx)]
        destination = nodes[manager.IndexToNode(destination_idx)]
        # У свободного финиша время перехода нулевое.
        # OR-Tools может проверить такую точку с любой стороны.
        if origin is None or destination is None:
            return 0
        value = walk[origin, destination]
        return horizon + 1 if value is None else value

    def elapsed(origin_idx, destination_idx):
        origin = manager.IndexToNode(origin_idx)
        service = visits[origin].duration if origin < len(visits) else 0
        return service + travel(origin_idx, destination_idx)

    routing.SetArcCostEvaluatorOfAllVehicles(routing.RegisterTransitCallback(travel))
    routing.AddDimension(routing.RegisterTransitCallback(elapsed), horizon, horizon, False, "Time")
    times = routing.GetDimensionOrDie("Time")
    times.SetSpanCostCoefficientForAllVehicles(1)
    for vehicle, day in enumerate(days):
        start = times.CumulVar(routing.Start(vehicle))
        start.SetRange(day.earliest, day.latest)
        if day.latest > day.earliest:
            routing.AddVariableMaximizedByFinalizer(start)
        end = times.CumulVar(routing.End(vehicle))
        end.SetRange(day.earliest, day.finish)
        routing.AddVariableMinimizedByFinalizer(end)

    # Приоритет визита важнее экономии времени на всех маршрутах.
    skip_penalty = 2 * sum(day.finish - day.earliest for day in days) + 1
    indices = {}
    durations = {visit.id: visit.duration for visit in visits}
    for node, visit in enumerate(visits):
        index = manager.NodeToIndex(node)
        indices[visit.id] = index
        valid = windows[visit.id]
        slot = times.CumulVar(index)
        slot.SetRange(valid[0][0], valid[-1][1])
        for previous, following in zip(valid, valid[1:]):
            if previous[1] + 1 < following[0]:
                slot.RemoveInterval(previous[1] + 1, following[0] - 1)
        if not visit.required:
            routing.AddDisjunction([index], skip_penalty * visit.priority)
        routing.AddVariableMinimizedByFinalizer(slot)

    solver = routing.solver()
    for rule in relations:
        if rule.first not in indices or rule.second not in indices:
            continue
        first, second = indices[rule.first], indices[rule.second]
        if rule.kind == "before":
            times.AddNodePrecedence(first, second, durations[rule.first])
        else:
            both_active = routing.ActiveVar(first) + routing.ActiveVar(second) - 1
            same_vehicle = solver.IsEqualVar(routing.VehicleVar(first), routing.VehicleVar(second))
            solver.Add(same_vehicle >= both_active)

    settings = pywrapcp.DefaultRoutingSearchParameters()
    settings.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PARALLEL_CHEAPEST_INSERTION
    settings.local_search_metaheuristic = routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
    settings.time_limit.FromMilliseconds(SOLVE_LIMIT_MS)
    solution = routing.SolveWithParameters(settings)
    status = int(routing.status())
    if solution is None:
        return SearchResult(None, 0, status)

    schedules = []
    for vehicle, day in enumerate(days):
        start_index = routing.Start(vehicle)
        start = solution.Value(times.CumulVar(start_index))
        previous_end = start
        previous_place = day.config.start_id
        stops = []
        index = solution.Value(routing.NextVar(start_index))
        while not routing.IsEnd(index):
            visit = visits[manager.IndexToNode(index)]
            visit_start = solution.Value(times.CumulVar(index))
            transfer = walk[previous_place, visit.place.id]
            if transfer is None:
                raise RuntimeError(f"Решатель использовал недоступный переход к {visit.id}")
            wait = visit_start - previous_end - transfer
            stop = Stop(visit, visit_start, transfer, wait)
            stops.append(stop)
            previous_place, previous_end = visit.place.id, stop.end
            index = solution.Value(routing.NextVar(index))
        return_walk = walk[previous_place, day.config.end_id] if day.config.end_id else 0
        if return_walk is None:
            raise RuntimeError("Решатель использовал недоступный финиш")
        schedules.append(Schedule(day, start, solution.Value(times.CumulVar(index)), tuple(stops), return_walk))
    return SearchResult(tuple(schedules), solution.ObjectiveValue(), status)


def _preferred_windows(windows, slots):
    result = dict(windows)
    for visit_id, (_, preferred) in slots.items():
        overlap = []
        for available_start, available_end in windows.get(visit_id, []):
            for preferred_start, preferred_end in preferred:
                first = max(available_start, preferred_start)
                last = min(available_end, preferred_end)
                if first <= last:
                    overlap.append((first, last))
        if overlap:
            result[visit_id] = merge_windows(overlap)
    return result


def _preference_misses(schedules, slots, relations):
    stops = stop_index(schedules)
    messages = []
    for visit_id, (preference, windows) in slots.items():
        stop = stops.get(visit_id)
        if stop is None or not any(lo <= stop[1].start <= hi for lo, hi in windows):
            messages.append({"code": "preferred_time_unmet", "id": visit_id, "preference": preference})
    for rule in relations:
        if not relation_met(rule, stops):
            messages.append({"code": "relation_unmet", **rule.model_dump()})
    return messages


def _score(result, slots, relations):
    schedules = result.schedules
    priority = sum(stop.visit.priority for schedule in schedules for stop in schedule.stops)
    missed_preferences = len(_preference_misses(schedules, slots, relations))
    return priority, -missed_preferences, -result.objective


def _unplanned(visits, selected, windows):
    return [
        {
            "id": visit.id, "name": visit.name, "required": visit.required,
            "reason": "not_selected" if windows[visit.id] else "no_available_window",
        }
        for visit in visits if visit.id not in selected
    ]


def plan_itinerary(request, matrix, signals=()):
    """Строит план по сохранённой или свежей матрице времени."""
    walk = prepare_walk(request, matrix)
    days = build_days(request)
    visits, landmarks = build_visits(request, days, signals)
    windows = {visit.id: start_windows(visit, days) for visit in visits}
    available_visits = [visit for visit in visits if windows[visit.id]]
    result = {
        "status": "blocked",
        "timezone": request.timezone,
        "mode": request.mode,
        "matrix": {"source": matrix.source, "walk_buffer": request.walk_buffer},
        "days": [],
        "unplanned": _unplanned(visits, set(), windows),
        "landmarks": landmarks,
        "warnings": [],
    }
    if any(visit.required and not windows[visit.id] for visit in visits):
        return result

    slots, contextual_relations = context_preferences(request, days, visits, signals)
    confirmed = request.confirmed_rules
    baseline = _solve(days, available_visits, walk, windows, confirmed)
    if baseline.schedules is None:
        timed_out = baseline.status == routing_enums_pb2.RoutingSearchStatus.ROUTING_FAIL_TIMEOUT
        result.update(status="search_limit" if timed_out else "no_plan", solver_status=baseline.status)
        return result

    chosen = baseline
    preferred_windows = _preferred_windows(windows, slots)
    if preferred_windows != windows or contextual_relations:
        candidate = _solve(days, available_visits, walk, preferred_windows, [*confirmed, *contextual_relations])
        if candidate.schedules is not None:
            baseline_score = _score(baseline, slots, contextual_relations)
            if _score(candidate, slots, contextual_relations) > baseline_score:
                chosen = candidate

    schedules = chosen.schedules
    audit(schedules, visits, walk, confirmed)
    selected = stop_index(schedules)
    hints = _preference_misses(schedules, slots, contextual_relations)
    unverified = [
        {"code": "opening_unverified", "id": stop.visit.id, "date": date.isoformat()}
        for date, stop in selected.values() if date not in stop.visit.place.opening
    ]
    result.update(
        status="provisional" if unverified else "planned",
        days=[format_schedule(schedule) for schedule in schedules],
        unplanned=_unplanned(visits, selected, windows),
        warnings=[*hints, *unverified],
        solver_status=chosen.status,
    )
    return result
