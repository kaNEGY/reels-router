from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Annotated

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from jwt.exceptions import InvalidTokenError
from pwdlib import PasswordHash
from pwdlib.exceptions import UnknownHashError
from pydantic import Field, SecretStr, ValidationError, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .experiment_contract import Actor, ErrorResponse, TokenResponse

password_hash = PasswordHash.recommended()
dummy_hash = password_hash.hash("unused-login-password")
bearer = OAuth2PasswordBearer(tokenUrl="auth/token", auto_error=False)
router = APIRouter(prefix="/auth", tags=["auth"])


class AuthUser(Actor):
    id: str = Field(min_length=1)
    password_hash: SecretStr


class AuthSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="AUTH_", extra="ignore")

    jwt_secret: SecretStr = Field(min_length=32)
    users: list[AuthUser] = Field(min_length=1)
    token_ttl_seconds: int = Field(default=1800, ge=1, le=86400)

    @model_validator(mode="after")
    def unique_users(self) -> "AuthSettings":
        if len({user.id for user in self.users}) != len(self.users):
            raise ValueError("Повторяющиеся id пользователей")
        return self


class AuthError(HTTPException):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        headers = {"WWW-Authenticate": "Bearer"} if status_code == 401 else None
        super().__init__(
            status_code, ErrorResponse(code=code, message=message).model_dump(), headers
        )


async def auth_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, AuthError)
    return JSONResponse(status_code=exc.status_code, content=exc.detail, headers=exc.headers)


@lru_cache
def get_auth_settings() -> AuthSettings:
    try:
        return AuthSettings()
    except ValidationError:
        raise AuthError(503, "auth_unavailable", "Авторизация не настроена") from None


@router.post(
    "/token",
    response_model=TokenResponse,
    responses={401: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
)
def issue_token(
    form: Annotated[OAuth2PasswordRequestForm, Depends()],
    settings: Annotated[AuthSettings, Depends(get_auth_settings)],
    response: Response,
) -> TokenResponse:
    user = next((user for user in settings.users if user.id == form.username), None)
    hashed = user.password_hash.get_secret_value() if user else dummy_hash
    try:
        valid = password_hash.verify(form.password, hashed)
    except (UnknownHashError, ValueError):
        raise AuthError(503, "auth_unavailable", "Авторизация не настроена") from None
    if not valid or user is None:
        raise AuthError(401, "invalid_credentials", "Неверное имя пользователя или пароль")
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "sub": user.id,
            "role": user.role,
            "iat": now,
            "exp": now + timedelta(seconds=settings.token_ttl_seconds),
            "iss": "reels-router",
            "aud": "experiments",
        },
        settings.jwt_secret.get_secret_value(),
        algorithm="HS256",
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return TokenResponse(access_token=token)


def get_actor(
    token: Annotated[str | None, Depends(bearer)],
    settings: Annotated[AuthSettings, Depends(get_auth_settings)],
) -> Actor:
    if not token:
        raise AuthError(401, "invalid_token", "Требуется Bearer-токен")
    try:
        claims = jwt.decode(
            token,
            settings.jwt_secret.get_secret_value(),
            algorithms=["HS256"],
            issuer="reels-router",
            audience="experiments",
            options={"require": ["sub", "role", "iat", "exp", "iss", "aud"]},
        )
        actor = Actor(id=claims["sub"], role=claims["role"])
    except (InvalidTokenError, ValidationError):
        raise AuthError(401, "invalid_token", "Токен недействителен или просрочен") from None
    if not any(user.id == actor.id and user.role == actor.role for user in settings.users):
        raise AuthError(401, "invalid_token", "Пользователь или роль больше не действуют")
    return actor


def require_editor(actor: Annotated[Actor, Depends(get_actor)]) -> Actor:
    if actor.role != "editor":
        raise AuthError(403, "forbidden", "Требуется роль editor")
    return actor
