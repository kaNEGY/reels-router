import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated
from uuid import UUID

import jwt
import pytest
from fastapi import Depends, FastAPI, Response
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from reels_router.auth import (
    AuthError,
    AuthSettings,
    AuthUser,
    auth_error_handler,
    get_actor,
    get_auth_settings,
    password_hash,
    require_editor,
    router,
)
from reels_router.experiment_contract import Actor, CreateExperiment, ErrorResponse, TokenResponse


@pytest.fixture(scope="module")
def settings():
    hashed = SecretStr(password_hash.hash("test-password"))
    return AuthSettings(
        _env_file=None,
        jwt_secret=SecretStr("test-only-key-with-at-least-32-bytes"),
        users=[
            AuthUser(id="reader", role="viewer", password_hash=hashed),
            AuthUser(id="writer", role="editor", password_hash=hashed),
        ],
    )


@pytest.fixture
def client(settings):
    app = FastAPI()
    app.include_router(router)
    app.add_exception_handler(AuthError, auth_error_handler)
    app.dependency_overrides[get_auth_settings] = lambda: settings
    app.state.calls = []

    @app.post("/experiments", status_code=201)
    def create(body: CreateExperiment, actor: Annotated[Actor, Depends(require_editor)]):
        app.state.calls.append(("create", actor.id))
        return {"owner_id": actor.id, **body.model_dump()}

    @app.delete("/experiments/{experiment_id}", status_code=204)
    def delete(experiment_id: UUID, actor: Annotated[Actor, Depends(require_editor)]):
        app.state.calls.append(("delete", actor.id, str(experiment_id)))
        return Response(status_code=204)

    @app.get("/actor", response_model=Actor)
    def actor(current: Annotated[Actor, Depends(get_actor)]):
        return current

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def create_request():
    data = json.loads((Path(__file__).parent / "fixtures/checkpoint4_experiments.json").read_text())
    return data["create_request"]


@pytest.mark.parametrize("username,role", [("reader", "viewer"), ("writer", "editor")])
def test_login_returns_contract_and_verified_claims(client, settings, username, role):
    response = client.post("/auth/token", data={"username": username, "password": "test-password"})
    assert response.status_code == 200
    token = TokenResponse.model_validate(response.json())
    claims = jwt.decode(
        token.access_token,
        settings.jwt_secret.get_secret_value(),
        algorithms=["HS256"],
        issuer="reels-router",
        audience="experiments",
    )
    assert claims["sub"] == username
    assert claims["role"] == role
    assert claims["exp"] - claims["iat"] == settings.token_ttl_seconds
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"
    actor = client.get("/actor", headers={"Authorization": f"Bearer {token.access_token}"})
    assert actor.json() == {"id": username, "role": role}


@pytest.mark.parametrize("username,password", [("writer", "wrong"), ("missing", "test-password")])
def test_bad_credentials(client, username, password):
    response = client.post("/auth/token", data={"username": username, "password": password})
    assert response.status_code == 401
    assert ErrorResponse.model_validate(response.json()).code == "invalid_credentials"
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("operation", ["create", "delete"])
@pytest.mark.parametrize("authorization", [None, "Basic abc", "Bearer not-a-jwt"])
def test_unauthenticated_writes(client, create_request, operation, authorization):
    headers = {"Authorization": authorization} if authorization else {}
    if operation == "create":
        response = client.post("/experiments", json=create_request, headers=headers)
    else:
        response = client.delete(
            "/experiments/00000000-0000-4000-8000-000000000001", headers=headers
        )
    assert response.status_code == 401
    assert ErrorResponse.model_validate(response.json()).code == "invalid_token"
    assert response.headers["www-authenticate"] == "Bearer"
    assert client.app.state.calls == []


@pytest.mark.parametrize("username,status", [("reader", 403), ("writer", 201)])
def test_roles_on_create_and_delete(client, create_request, username, status):
    login = client.post("/auth/token", data={"username": username, "password": "test-password"})
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    response = client.post("/experiments", json=create_request, headers=headers)
    assert response.status_code == status
    deletion = client.delete("/experiments/00000000-0000-4000-8000-000000000001", headers=headers)
    if username == "reader":
        assert ErrorResponse.model_validate(response.json()).code == "forbidden"
        assert deletion.status_code == 403
        assert client.app.state.calls == []
    else:
        assert response.json() == {"owner_id": "writer", **create_request}
        assert deletion.status_code == 204
        assert client.app.state.calls == [
            ("create", "writer"),
            ("delete", "writer", "00000000-0000-4000-8000-000000000001"),
        ]


@pytest.mark.parametrize("operation", ["create", "delete"])
@pytest.mark.parametrize(
    "case", ["expired", "other_key", "missing_exp", "unknown_user", "old_role"]
)
def test_invalid_tokens_cannot_write(client, settings, create_request, operation, case):
    now = datetime.now(UTC)
    claims = {
        "sub": "writer",
        "role": "editor",
        "iat": now - timedelta(minutes=2),
        "exp": now + timedelta(minutes=10),
        "iss": "reels-router",
        "aud": "experiments",
    }
    key = settings.jwt_secret.get_secret_value()
    if case == "expired":
        claims["exp"] = now - timedelta(minutes=1)
    elif case == "other_key":
        key = "another-test-key-with-at-least-32-bytes"
    elif case == "missing_exp":
        del claims["exp"]
    elif case == "unknown_user":
        claims["sub"] = "removed-user"
    elif case == "old_role":
        claims["sub"] = "reader"
    token = jwt.encode(claims, key, algorithm="HS256")
    headers = {"Authorization": f"Bearer {token}"}
    if operation == "create":
        response = client.post("/experiments", json=create_request, headers=headers)
    else:
        response = client.delete(
            "/experiments/00000000-0000-4000-8000-000000000001", headers=headers
        )
    assert response.status_code == 401
    assert ErrorResponse.model_validate(response.json()).code == "invalid_token"
    assert client.app.state.calls == []


def test_missing_configuration_fails_closed(client, monkeypatch, tmp_path):
    client.app.dependency_overrides.clear()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AUTH_JWT_SECRET", raising=False)
    monkeypatch.delenv("AUTH_USERS", raising=False)
    get_auth_settings.cache_clear()
    try:
        response = client.post("/auth/token", data={"username": "writer", "password": "anything"})
        assert response.status_code == 503
        assert response.json() == {
            "code": "auth_unavailable",
            "message": "Авторизация не настроена",
        }
    finally:
        get_auth_settings.cache_clear()


def test_settings_from_environment(settings, monkeypatch):
    monkeypatch.setenv("AUTH_JWT_SECRET", settings.jwt_secret.get_secret_value())
    monkeypatch.setenv(
        "AUTH_USERS",
        json.dumps(
            [
                {
                    "id": user.id,
                    "role": user.role,
                    "password_hash": user.password_hash.get_secret_value(),
                }
                for user in settings.users
            ]
        ),
    )
    monkeypatch.setenv("AUTH_TOKEN_TTL_SECONDS", "60")
    loaded = AuthSettings(_env_file=None)
    assert loaded.token_ttl_seconds == 60
    assert loaded.users == settings.users
    assert settings.jwt_secret.get_secret_value() not in repr(loaded)
    assert settings.users[0].password_hash.get_secret_value() not in repr(loaded)


def test_settings_reject_weak_key_and_duplicate_users(settings):
    with pytest.raises(ValidationError):
        AuthSettings(_env_file=None, jwt_secret="short", users=settings.users)
    with pytest.raises(ValidationError):
        AuthSettings(
            _env_file=None,
            jwt_secret=settings.jwt_secret,
            users=[settings.users[0], settings.users[0]],
        )


def test_swagger_bearer_configuration(client):
    schema = client.get("/openapi.json").json()
    oauth = schema["components"]["securitySchemes"]["OAuth2PasswordBearer"]
    assert oauth["flows"]["password"]["tokenUrl"] == "auth/token"
    for method, path in [("post", "/experiments"), ("delete", "/experiments/{experiment_id}")]:
        assert schema["paths"][path][method]["security"] == [{"OAuth2PasswordBearer": []}]
