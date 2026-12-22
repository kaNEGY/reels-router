"""Сквозная проверка API с тестовыми пользователями и отдельной PostgreSQL."""

import argparse
import os

import httpx

STRICT = "00000000-0000-4000-8000-000000000001"
REVIEWED = "00000000-0000-4000-8000-000000000002"
CREATE = {
    "dataset_version": "reels-117-v1",
    "config": {"kind": "poi_eval", "protocol": "reviewed_aliases"},
}
FORWARD = {"publication": "Deo6s-wMczX", "model_id": "glm-5.3-flash"}


def check(response: httpx.Response, status: int) -> httpx.Response:
    if response.status_code != status:
        raise AssertionError(
            f"{response.request.method} {response.request.url.path}: "
            f"HTTP {response.status_code}, ожидался {status}"
        )
    return response


def login(client: httpx.Client, user: str, password_env: str) -> dict[str, str]:
    response = check(client.post("/auth/token", data={
        "username": user, "password": os.environ[password_env],
    }), 200)
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def verify_metrics(client: httpx.Client, run_id: str) -> None:
    metrics = check(client.get(f"/experiments/{run_id}/metrics"), 200).json()["metrics"]
    assert len(metrics) == 1
    assert metrics[0]["name"] == "micro_f1"
    assert metrics[0]["sample_size"] == 117
    assert abs(metrics[0]["value"] - 756 / 881) < 1e-12


def create(client: httpx.Client, viewer: dict[str, str]) -> str:
    assert check(client.get("/health"), 200).json() == {"status": "ready"}
    assert check(client.get("/info"), 200).json()["track"] == "research"
    check(client.get("/docs"), 200)
    paths = check(client.get("/openapi.json"), 200).json()["paths"]
    assert paths["/experiments"]["post"]["security"]
    assert "204" in paths["/experiments/{experiment_id}"]["delete"]["responses"]
    check(client.post("/experiments", json=CREATE, headers={"Authorization": "Bearer invalid"}), 401)
    check(client.post("/experiments", json=CREATE, headers=viewer), 403)

    filters = {"dataset_version": "reels-117-v1", "kind": "poi_eval", "status": "completed", "limit": 1}
    page = check(client.get("/experiments", params=filters), 200).json()
    next_page = check(client.get("/experiments", params={**filters, "offset": 1}), 200).json()
    assert page["total"] == next_page["total"] >= 2
    assert page["items"][0]["id"] != next_page["items"][0]["id"]
    check(client.get("/experiments", params={"limit": 0}), 422)

    compared = check(client.get("/models/compare", params={
        "left_id": STRICT, "right_id": REVIEWED,
    }), 200).json()
    assert abs(compared["left"]["metric"]["value"] - 364 / 881) < 1e-12
    assert abs(compared["right"]["metric"]["value"] - 756 / 881) < 1e-12
    check(client.get("/models/compare", params={"left_id": STRICT, "right_id": STRICT}), 400)
    saved = check(client.post("/forward", json=FORWARD), 200).json()
    assert saved["source"] == "saved" and len(saved["places"]) == 18

    run = check(client.post("/experiments", json=CREATE), 201).json()
    assert run["status"] == "completed" and run["model_id"] == "glm-5.3-flash"
    verify_metrics(client, run["id"])
    return str(run["id"])


def verify_and_delete(client: httpx.Client, run_id: str, viewer: dict[str, str]) -> None:
    verify_metrics(client, run_id)
    check(client.get("/models/compare", params={"left_id": REVIEWED, "right_id": run_id}), 200)
    check(client.delete(f"/experiments/{run_id}", headers=viewer), 403)
    check(client.delete(f"/experiments/{REVIEWED}"), 403)
    check(client.delete(f"/experiments/{run_id}"), 204)
    check(client.get(f"/experiments/{run_id}/metrics"), 404)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8010")
    parser.add_argument("--verify", metavar="EXPERIMENT_UUID")
    args = parser.parse_args()
    with httpx.Client(base_url=args.url, timeout=30, trust_env=False) as client:
        viewer = login(client, "viewer", "RESEARCH_VIEWER_PASSWORD")
        client.headers.update(login(client, "editor", "RESEARCH_EDITOR_PASSWORD"))
        if args.verify:
            verify_and_delete(client, args.verify, viewer)
            print("Сохранение после перезапуска API и удаление проверены")
        else:
            print(create(client, viewer))


if __name__ == "__main__":
    main()
