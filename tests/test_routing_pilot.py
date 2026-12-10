from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from reels_router.main import app


def case():
    job_id, first, second, unconfirmed = (uuid4() for _ in range(4))
    ids = [first, second, unconfirmed]
    places = [
        {"id": uuid4(), "video_id": uuid4(), "has_selection": i < 2,
         "candidate_id": candidate_id if i < 2 else None,
         "candidates": [{"id": candidate_id, "provider_place_id": f"place-{i}", "label": f"POI {i}",
                         "latitude": 35.67 + i * 0.01, "longitude": 139.7}]}
        for i, candidate_id in enumerate(ids)
    ]
    open_day = "2026-12-16"
    body = {
        "dates": ["2026-12-15", open_day], "start": "09:00", "finish": "11:00",
        "origin": {"name": "Tokyo Station", "lat": 35.68, "lon": 139.76},
        "visits": {
            str(first): {"duration_min": 30, "opening": {"2026-12-15": [],
                         open_day: [{"opens": "09:00", "closes": "11:00"}]}},
            str(second): {"duration_min": 20, "opening": {"2026-12-15": [
                          {"opens": "09:00", "closes": "11:00"}], open_day: [
                          {"opens": "09:00", "closes": "11:00"}]}},
        },
        "matrix": {
            "mode": "foot", "source": "saved-test-matrix",
            # Deliberately different order from the requested visits.
            "locations": [{"id": str(second), "lat": 35.68, "lon": 139.7},
                          {"id": "base", "lat": 35.68, "lon": 139.76},
                          {"id": str(first), "lat": 35.67, "lon": 139.7}],
            "seconds": [[0, 60, 120], [60, 0, 60], [120, 60, 0]],
        },
        "reviewed_advice": {str(first): {"source_ref": "reel:test:speech:2", "duration_min": 60}},
        "include_reference": True,
    }
    return {"id": job_id, "status": "completed", "places": places}, body, ids


@pytest.mark.asyncio
async def test_itinerary_endpoint_compares_planners_and_replays_reviewed_advice(monkeypatch):
    job, body, ids = case()
    repo = SimpleNamespace(get=AsyncMock(return_value=job))
    monkeypatch.setattr(app.state, "settings", SimpleNamespace(internal_api_token="routing-test"), raising=False)
    monkeypatch.setattr(app.state, "repository", repo, raising=False)

    url = f"/internal/jobs/{job['id']}/itinerary"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        blocked = await client.post(url, json=body)
        assert blocked.status_code == 401
        repo.get.assert_not_awaited()
        response = await client.post(url, json=body, headers={"X-Internal-Token": "routing-test"})
    assert response.status_code == 200, response.text
    result = response.json()
    assert {row["candidate_id"] for row in result["confirmed_places"]} == {str(ids[0]), str(ids[1])}
    assert result["reference"]["plans"]["exact"]["visited_count"] == 2
    assert result["reference"]["plans"]["two_opt"]["visited_count"] == 2

    def stop(plan):
        return next((day["date"], row["start"], row["end"])
                    for day in plan["days"] for row in day["stops"] if row["id"] == str(ids[0]))

    date, start, end = stop(result["plan"])
    assert date == "2026-12-16"
    assert (start, end) == ("09:01", "09:31")
    assert stop(result["plan_with_reviewed_advice"]) == (date, start, "10:01")
    repo.get.assert_awaited_once_with(job["id"])


@pytest.mark.asyncio
async def test_itinerary_rejects_unconfirmed_place_and_stale_matrix(monkeypatch):
    job, body, ids = case()
    repo = SimpleNamespace(get=AsyncMock(return_value=job))
    monkeypatch.setattr(app.state, "settings", SimpleNamespace(internal_api_token="routing-test"), raising=False)
    monkeypatch.setattr(app.state, "repository", repo, raising=False)
    headers = {"X-Internal-Token": "routing-test"}
    url = f"/internal/jobs/{job['id']}/itinerary"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        body["matrix"]["locations"][0]["lat"] = 35.69
        stale = await client.post(url, json=body, headers=headers)
        assert stale.status_code == 422 and "Координаты" in stale.json()["detail"]

        old, new = map(str, ids[1:])
        body["visits"][new] = body["visits"].pop(old)
        body["matrix"]["locations"][0]["id"] = new
        unconfirmed = await client.post(url, json=body, headers=headers)
        assert unconfirmed.status_code == 422 and "не подтверждено" in unconfirmed.json()["detail"]
