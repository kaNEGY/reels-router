import math


def _walking(route, travel):
    return sum(travel[a][b] for a, b in zip(route, route[1:]))


def _two_opt(route, travel):
    while True:
        best = (_walking(route, travel), tuple(route))
        for start in range(1, len(route) - 2):
            for end in range(start + 1, len(route) - 1):
                candidate = route[:start] + route[start:end + 1][::-1] + route[end + 1:]
                score = (_walking(candidate, travel), tuple(candidate))
                if score < best and score[0] < _walking(route, travel):
                    best = score
        if best[0] >= _walking(route, travel):
            return route
        route = list(best[1])


def plan_routes(pois, travel_seconds, days=2, budget_minutes=480, method='exact'):
    if method not in {'original', 'nearest', 'two_opt', 'exact'}:
        raise ValueError('Unknown method')
    if not isinstance(days, int) or isinstance(days, bool) or days < 1:
        raise ValueError('days must be a positive integer')
    if not math.isfinite(budget_minutes) or budget_minutes <= 0:
        raise ValueError('budget_minutes must be positive and finite')
    size = len(pois)
    if not size or len({p['id'] for p in pois}) != size:
        raise ValueError('POI IDs must be unique; the first POI is the depot')
    if len(travel_seconds) != size or any(len(row) != size for row in travel_seconds):
        raise ValueError('Matrix shape must match POI order')
    service = []
    for poi in pois:
        duration = poi['visit_minutes']
        if not math.isfinite(duration) or duration < 0:
            raise ValueError('Visit durations must be nonnegative and finite')
        service.append(math.ceil(duration * 60))
    if service[0] != 0:
        raise ValueError('Depot visit duration must be zero')
    travel = []
    for a, row in enumerate(travel_seconds):
        converted = []
        for b, value in enumerate(row):
            if value is None:
                converted.append(math.inf)
            elif not math.isfinite(value) or value < 0:
                raise ValueError('Use None for unreachable legs; other durations must be finite and nonnegative')
            else:
                converted.append(math.ceil(value))
            if a == b and converted[-1] != 0:
                raise ValueError('Matrix diagonal must be zero')
        travel.append(converted)
    budget = math.floor(budget_minutes * 60)
    n = size - 1
    routes = []
    remaining = set(range(1, size))

    if method == 'exact':
        if n > 14:
            raise ValueError('Exact subset solver supports at most 14 visits; use a heuristic for larger inputs')
        dp = [{} for _ in range(1 << n)]
        visit_sum = [0] * (1 << n)
        tours = {}
        for mask in range(1, 1 << n):
            low = mask & -mask
            visit_sum[mask] = visit_sum[mask ^ low] + service[low.bit_length()]
            for last in range(n):
                if not mask & (1 << last):
                    continue
                before = mask ^ (1 << last)
                if not before:
                    best = (travel[0][last + 1], (last + 1,))
                else:
                    options = [(cost + travel[prev + 1][last + 1], path + (last + 1,))
                               for prev, (cost, path) in dp[before].items()]
                    if not options:
                        continue
                    best = min(options)
                if math.isfinite(best[0]):
                    dp[mask][last] = best
            options = [(cost + travel[last + 1][0], (0,) + path + (0,))
                       for last, (cost, path) in dp[mask].items()]
            if options:
                best = min(options)
                if best[0] + visit_sum[mask] <= budget:
                    tours[mask] = best
        previous = {0: (0, ())}
        for _ in range(min(days, n)):
            current = previous.copy()
            for mask in range(1, 1 << n):
                anchor = mask & -mask
                sub = mask
                while sub:
                    if sub & anchor and sub in tours and mask ^ sub in previous:
                        cost, path = tours[sub]
                        old_cost, old_paths = previous[mask ^ sub]
                        candidate = (old_cost + cost, tuple(sorted(old_paths + (path,))))
                        if mask not in current or candidate < current[mask]:
                            current[mask] = candidate
                    sub = (sub - 1) & mask
            previous = current
        chosen = min(previous, key=lambda mask: (-mask.bit_count(), previous[mask][0], previous[mask][1]))
        routes = [list(path) for path in previous[chosen][1]]
        remaining -= {node for route in routes for node in route if node}
    else:
        for _ in range(min(days, n)):
            route = [0]
            used = 0
            while remaining:
                feasible = [node for node in remaining
                            if used + travel[route[-1]][node] + service[node] + travel[node][0] <= budget]
                if not feasible:
                    break
                if method == 'original':
                    node = min(feasible)
                else:
                    node = min(feasible, key=lambda node: (travel[route[-1]][node], node))
                used += travel[route[-1]][node] + service[node]
                route.append(node)
                remaining.remove(node)
            if len(route) > 1:
                routes.append(route + [0])
        if method == 'two_opt':
            routes = [_two_opt(route, travel) for route in routes]
            while remaining:
                insertions = []
                for day, route in enumerate(routes):
                    for node in sorted(remaining):
                        for position in range(1, len(route)):
                            candidate = route[:position] + [node] + route[position:]
                            improved = _two_opt(candidate, travel)
                            walking = _walking(improved, travel)
                            if walking + sum(service[p] for p in improved) <= budget:
                                insertions.append((walking - _walking(route, travel), node, day, tuple(improved)))
                if not insertions:
                    break
                _, node, day, route = min(insertions)
                routes[day] = list(route)
                remaining.remove(node)

    itinerary = []
    for day, route in enumerate(routes, start=1):
        elapsed = 0
        stops = []
        for a, b in zip(route, route[1:]):
            elapsed += travel[a][b]
            if b:
                stops.append({'poi_id': pois[b]['id'], 'arrival_seconds': elapsed,
                              'departure_seconds': elapsed + service[b]})
                elapsed += service[b]
        itinerary.append({'day': day, 'route': [pois[p]['id'] for p in route], 'stops': stops,
                          'walking_seconds': _walking(route, travel), 'total_seconds': elapsed})
    visited = [stop['poi_id'] for day in itinerary for stop in day['stops']]
    return {'method': method, 'days_available': days, 'budget_minutes': budget_minutes,
            'visited_count': len(visited), 'walking_seconds': sum(d['walking_seconds'] for d in itinerary),
            'itinerary': itinerary, 'unvisited': [
                {'poi_id': pois[node]['id'], 'reason': 'not_in_returned_plan',
                 'fits_single_stop_day': travel[0][node] + service[node] + travel[node][0] <= budget}
                for node in sorted(remaining)],
            'objective': 'max_visited_then_min_walking', 'optimal_for_model': method == 'exact'}
