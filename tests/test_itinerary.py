import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from src.geoapify_places import GeoapifyClient
from src.itinerary import run_pipeline
from src.itinerary_types import ItineraryRequest, TravelMatrix
from src.route_context import GROQ_MODEL, GroqContextClient, RouteContext, Signal
from src.route_planner import plan_itinerary


FIXTURES = Path(__file__).resolve().parents[1] / "research" / "route_planning"
TODAY = "2026-12-16"
TOMORROW = "2026-12-17"


def read_fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def make_request(first=None, second=None, days=None, rules=None, preferences=""):
    locations = [
        {"id": "start", "name": "Старт", "lat": 35.7, "lon": 139.7, "visit": False},
        {"id": "a", "name": "Музей", "lat": 35.701, "lon": 139.7, "category": "museum",
         "duration_min": 30, "required": True, "opening": {TODAY: [{"opens": "09:00", "closes": "18:00"}]}},
        {"id": "b", "name": "Магазин", "lat": 35.702, "lon": 139.7, "category": "shopping",
         "duration_min": 20, "required": True, "opening": {TODAY: [{"opens": "09:00", "closes": "18:00"}]}},
    ]
    locations[1].update(first or {})
    locations[2].update(second or {})
    return ItineraryRequest.model_validate({
        "places": locations,
        "days": days or [{"date": TODAY, "start_id": "start", "earliest_start": "10:00", "finish_by": "13:00"}],
        "confirmed_rules": rules or [],
        "preferences": preferences,
        "walk_buffer": 1,
    })


def make_matrix(seconds=None):
    return TravelMatrix(
        locations=[{"id": key} for key in ("start", "a", "b")],
        seconds=seconds or [[0, 60, 180], [60, 0, 60], [180, 600, 0]],
    )


def example_fixture():
    return (
        ItineraryRequest.model_validate_json(read_fixture("example_request.json")),
        RouteContext.model_validate_json(read_fixture("example_context.json")),
        TravelMatrix.model_validate_json(read_fixture("walk_matrix.json")),
    )


def signal(kind, place_id, quote, other_id=None, value=None, day=None):
    return Signal(
        kind=kind, place_id=place_id, quote=quote, other_id=other_id, value=value,
        day=day, source_id="user",
    )


class ItineraryTests(unittest.TestCase):
    def test_tokyo_pipeline_places_lunch_after_terrace_and_catches_sunset(self):
        request, context, matrix = example_fixture()
        plan = run_pipeline(request, matrix=matrix, context=context).plan
        self.assertEqual(plan["status"], "planned")
        self.assertEqual(plan["landmarks"], ["gate"])
        self.assertEqual(plan["warnings"], [])
        stops = {stop["id"]: stop for stop in plan["days"][0]["stops"]}
        lunch = stops[f"lunch:{TODAY}"]
        self.assertLessEqual(stops["terrace"]["end"], lunch["start"])
        self.assertLessEqual(lunch["end"], "14:00")
        self.assertLessEqual(lunch["end"], stops["skytree"]["start"])
        self.assertLessEqual(stops["skytree"]["start"], "16:27")
        self.assertGreater(stops["skytree"]["end"], "16:27")

    def test_llm_cannot_pass_new_place_or_invented_quote(self):
        request = make_request(preferences="Сначала магазин, потом музей.")
        context = RouteContext(signals=[
            signal("before", "new", request.preferences, other_id="a"),
            signal("role", "b", "Магазин только ориентир", value="landmark"),
            signal("before", "b", request.preferences, other_id="a"),
        ])
        plan = run_pipeline(request, matrix=make_matrix(), context=context).plan
        self.assertEqual(len(plan["context"]["signals"]), 1)
        self.assertIn("context_signal_rejected", {warning["code"] for warning in plan["warnings"]})
        self.assertEqual([stop["id"] for stop in plan["days"][0]["stops"]], ["b", "a"])

    def test_required_place_survives_landmark_hint(self):
        request = make_request(preferences="Музей как ориентир")
        context = RouteContext(signals=[signal("role", "a", request.preferences, value="landmark")])
        plan = run_pipeline(request, matrix=make_matrix(), context=context).plan
        self.assertEqual(plan["landmarks"], [])
        self.assertIn("a", {stop["id"] for stop in plan["days"][0]["stops"]})

    def test_context_duration_and_priority_fill_missing_fields(self):
        request = make_request(
            first={"duration_min": None, "required": False},
            second={"required": False},
            days=[{"date": TODAY, "start_id": "start", "earliest_start": "10:00", "finish_by": "11:40"}],
            preferences="Музей важнее всего, хочу провести там 90 минут.",
        )
        context = RouteContext(signals=[
            signal("duration", "a", "провести там 90 минут", value=90),
            signal("priority", "a", "Музей важнее всего", value=5),
        ])
        plan = run_pipeline(request, matrix=make_matrix(), context=context).plan
        visits = plan["days"][0]["stops"]
        self.assertEqual([visit["id"] for visit in visits], ["a"])
        self.assertEqual((visits[0]["start"], visits[0]["end"]), ("10:01", "11:31"))

    def test_confirmed_ticket_and_order_outrank_model_hint(self):
        request = make_request(
            first={"booking": {"date": TODAY, "start": "11:00"}},
            rules=[{"kind": "before", "first": "a", "second": "b"}],
            preferences="Магазин до музея",
        )
        context = RouteContext(signals=[signal("before", "b", request.preferences, other_id="a")])
        plan = run_pipeline(request, matrix=make_matrix(), context=context).plan
        self.assertEqual([stop["id"] for stop in plan["days"][0]["stops"]], ["a", "b"])
        self.assertEqual(plan["days"][0]["stops"][0]["start"], "11:00")
        self.assertIn("relation_unmet", {warning["code"] for warning in plan["warnings"]})

    def test_same_day_is_a_real_constraint(self):
        weekdays = [
            {"date": day, "start_id": "start", "earliest_start": "10:00", "finish_by": "13:00"}
            for day in (TODAY, TOMORROW)
        ]
        latest_only = {TODAY: [], TOMORROW: [{"opens": "09:00", "closes": "18:00"}]}
        earliest_only = {TODAY: [{"opens": "09:00", "closes": "18:00"}], TOMORROW: []}
        request = make_request(first={"opening": earliest_only}, second={"opening": latest_only}, days=weekdays)
        self.assertEqual(plan_itinerary(request, make_matrix())["status"], "planned")
        forbidden = make_request(
            first={"opening": earliest_only}, second={"opening": latest_only}, days=weekdays,
            rules=[{"kind": "same_day", "first": "a", "second": "b"}],
        )
        self.assertIn(plan_itinerary(forbidden, make_matrix())["status"], {"no_plan", "search_limit"})

    def test_same_day_hint_can_move_a_visit_to_a_later_day(self):
        days = [
            {"date": date, "start_id": "start", "earliest_start": "10:00", "finish_by": "13:00"}
            for date in (TODAY, TOMORROW)
        ]
        opening = [{"opens": "09:00", "closes": "18:00"}]
        request = make_request(
            first={"opening": {TODAY: opening, TOMORROW: opening}},
            second={"opening": {TODAY: [], TOMORROW: opening}},
            days=days, preferences="Сходить в музей и магазин в один день",
        )
        context = RouteContext(signals=[signal("same_day", "a", request.preferences, other_id="b")])
        plan = run_pipeline(request, matrix=make_matrix(), context=context).plan
        self.assertEqual(plan["warnings"], [])
        self.assertEqual({stop["id"] for stop in plan["days"][1]["stops"]}, {"a", "b"})

    def test_closed_and_unknown_hours_are_distinct(self):
        closed = make_request(first={"opening": {TODAY: []}})
        result = plan_itinerary(closed, make_matrix())
        self.assertEqual(result["status"], "blocked")
        self.assertIn({"id": "a", "name": "Музей", "required": True, "reason": "no_available_window"},
                      result["unplanned"])
        unknown = make_request(first={"opening": {}})
        result = plan_itinerary(unknown, make_matrix())
        self.assertEqual(result["status"], "provisional")
        self.assertIn({"code": "opening_unverified", "id": "a", "date": TODAY}, result["warnings"])

    def test_unreachable_optional_stop_is_skipped(self):
        request = make_request(second={"required": False})
        plan = plan_itinerary(request, make_matrix([[0, 60, None], [60, 0, None], [None, None, 0]]))
        self.assertEqual(plan["status"], "planned")
        self.assertEqual([stop["id"] for stop in plan["days"][0]["stops"]], ["a"])
        self.assertEqual([visit["id"] for visit in plan["unplanned"]], ["b"])

    def test_skipped_date_and_overnight_gap_between_two_days(self):
        later = "2026-12-18"
        request = make_request(
            first={"opening": {TODAY: []}, "booking": {"date": later, "start": "10:20"}},
            days=[{"date": day, "start_id": "start", "earliest_start": "10:00", "finish_by": "13:00"}
                  for day in (later, TODAY)],
        )
        routes = plan_itinerary(request, make_matrix())["days"]
        self.assertEqual([route["date"] for route in routes], [TODAY, later])
        museum = next(stop for stop in routes[1]["stops"] if stop["id"] == "a")
        self.assertEqual(museum["start"], "10:20")

    def test_no_geometry_fallback_on_stale_matrix(self):
        matrix = make_matrix()
        matrix.locations[0].lat = 0
        with self.assertRaisesRegex(ValueError, "Координаты start"):
            plan_itinerary(make_request(), matrix)

    def test_online_payloads_and_offline_planner_via_http_mocks(self):
        request, context, saved_matrix = example_fixture()
        positions = {point.id: index for index, point in enumerate(saved_matrix.locations)}

        def fake_geoapify(http, **_):
            self.assertEqual(parse_qs(urlsplit(http.full_url).query), {"apiKey": ["geo-test"]})
            query = json.loads(http.data)
            self.assertEqual(query["mode"], "walk")
            self.assertEqual(query["sources"], [{"location": [place.lon, place.lat]} for place in request.places])
            self.assertEqual(query["targets"], query["sources"])
            rows = [
                [
                    {"source_index": i, "target_index": j,
                     "time": saved_matrix.seconds[positions[a.id]][positions[b.id]]}
                    for j, b in reversed(list(enumerate(request.places)))
                ]
                for i, a in enumerate(request.places)
            ]
            return io.BytesIO(json.dumps({"sources_to_targets": rows}).encode("utf-8"))

        def fake_groq(http, **_):
            self.assertEqual(http.get_header("Authorization"), "Bearer groq-test")
            payload = json.loads(http.data)
            self.assertEqual(payload["model"], GROQ_MODEL)
            schema = payload["response_format"]["json_schema"]
            self.assertTrue(schema["strict"])
            fields = schema["schema"]["$defs"]["Signal"]
            self.assertEqual(set(fields["properties"]), set(fields["required"]))
            self.assertFalse(fields["additionalProperties"])
            user = json.loads(payload["messages"][1]["content"])
            self.assertIn("user", user["sources"])
            self.assertIn(f"lunch:{TODAY}", user["visits"])
            body = {"choices": [{"finish_reason": "stop", "message": {"content": context.model_dump_json()}}]}
            return io.BytesIO(json.dumps(body).encode("utf-8"))

        with patch("src.geoapify_places.urlopen", side_effect=fake_geoapify), patch(
            "src.route_context.urlopen", side_effect=fake_groq
        ):
            run = run_pipeline(request, groq=GroqContextClient("groq-test"), geoapify=GeoapifyClient("geo-test"))
        self.assertEqual(run.plan["status"], "planned")
        self.assertEqual(run.plan["context"]["source"], GROQ_MODEL)
        self.assertEqual(run.plan["landmarks"], ["gate"])
        self.assertEqual(run.matrix.source, "Geoapify Route Matrix")

    def test_groq_failure_returns_a_marked_baseline(self):
        request = make_request(preferences="Сначала магазин")
        with patch("src.route_context.urlopen", side_effect=TimeoutError):
            plan = run_pipeline(request, matrix=make_matrix(), groq=GroqContextClient("groq-test")).plan
        self.assertEqual(plan["status"], "planned")
        self.assertEqual(plan["context"]["source"], "unavailable")
        self.assertIn("context_unavailable", {warning["code"] for warning in plan["warnings"]})


if __name__ == "__main__":
    unittest.main()
