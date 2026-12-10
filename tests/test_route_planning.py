import itertools
import random
import unittest

from route_planning import plan_routes


class RoutePlanningTests(unittest.TestCase):
    def test_exact_matches_exhaustive_directed_routes_and_day_splits(self):
        for seed in range(4):
            rng = random.Random(seed)
            pois = [{'id': str(i), 'visit_minutes': 0 if i == 0 else rng.randint(1, 4)} for i in range(6)]
            matrix = [[0 if a == b else rng.randint(30, 420) for b in range(6)] for a in range(6)]
            best = (0, 0)
            for count in range(1, 6):
                for order in itertools.permutations(range(1, 6), count):
                    for split in range(count + 1):
                        walk = 0
                        feasible = True
                        for part in (order[:split], order[split:]):
                            route = (0,) + part + (0,)
                            length = sum(matrix[a][b] for a, b in zip(route, route[1:]))
                            if length + sum(pois[p]['visit_minutes'] * 60 for p in part) > 15 * 60:
                                feasible = False
                                break
                            walk += length
                        if feasible:
                            best = min(best, (-count, walk))
            result = plan_routes(pois, matrix, days=2, budget_minutes=15)
            self.assertEqual((-result['visited_count'], result['walking_seconds']), best)

    def test_all_methods_respect_capacity_return_and_unreachable_legs(self):
        pois = [{'id': str(i), 'visit_minutes': 0 if i == 0 else 3} for i in range(5)]
        matrix = [[0, 60, 90, None, 60], [60, 0, 20, None, 60],
                  [90, 20, 0, None, 60], [None, None, None, 0, None], [60, 60, 60, None, 0]]
        for method in ['original', 'nearest', 'two_opt', 'exact']:
            result = plan_routes(pois, matrix, days=2, budget_minutes=5, method=method)
            seen = []
            for day in result['itinerary']:
                self.assertEqual(day['route'][0], '0')
                self.assertEqual(day['route'][-1], '0')
                self.assertLessEqual(day['total_seconds'], 300)
                for a, b in zip(day['route'], day['route'][1:]):
                    self.assertIsNotNone(matrix[int(a)][int(b)])
                seen.extend(s['poi_id'] for s in day['stops'])
            self.assertEqual(len(seen), len(set(seen)))
            self.assertNotIn('3', seen)
            self.assertEqual(set(seen) | {x['poi_id'] for x in result['unvisited']}, {'1', '2', '3', '4'})

    def test_empty_visits_and_too_large_visit(self):
        for method in ['original', 'nearest', 'two_opt', 'exact']:
            self.assertEqual(plan_routes([{'id': 'depot', 'visit_minutes': 0}], [[0]], method=method)['visited_count'], 0)
        result = plan_routes([{'id': '0', 'visit_minutes': 0}, {'id': '1', 'visit_minutes': 60}],
                             [[0, 1], [1, 0]], budget_minutes=30)
        self.assertEqual(result['visited_count'], 0)
        self.assertFalse(result['unvisited'][0]['fits_single_stop_day'])

    def test_fractional_times_are_rounded_conservatively(self):
        pois = [{'id': '0', 'visit_minutes': 0}, {'id': '1', 'visit_minutes': 0.001}]
        self.assertEqual(plan_routes(pois, [[0, 0.1], [0.1, 0]], budget_minutes=0.04)['visited_count'], 0)
        self.assertEqual(plan_routes(pois, [[0, 0.1], [0.1, 0]], budget_minutes=0.05)['visited_count'], 1)

    def test_invalid_inputs_fail_explicitly(self):
        pois = [{'id': '0', 'visit_minutes': 0}, {'id': '1', 'visit_minutes': 1}]
        for matrix in [[[0]], [[0, -1], [1, 0]], [[0, float('nan')], [1, 0]]]:
            with self.assertRaises(ValueError):
                plan_routes(pois, matrix)
        with self.assertRaises(ValueError):
            plan_routes(pois, [[0, 1], [1, 0]], days=0)
        with self.assertRaises(ValueError):
            plan_routes([pois[0], pois[0]], [[0, 1], [1, 0]])


if __name__ == '__main__':
    unittest.main()
