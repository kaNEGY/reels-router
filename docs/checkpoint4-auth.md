# Авторизация экспериментов

**Контракт**: `/auth/token` принимает форму `username`/`password`, возвращает `TokenResponse`. Имя пользователя соответствует `Actor.id`. Роль берется из серверной конфигурации. Используем PyJWT (HS256) и pwdlib (Argon2). Ошибки авторизации возвращаются как `ErrorResponse` без обертки `detail`: 401 для отсутствующего, недействительного или просроченного токена, 403 для недостаточной роли, 503 для незаданной конфигурации.

**Настройка**: `AUTH_JWT_SECRET` содержит случайный секрет длиной не менее 32 символов, `AUTH_USERS` - JSON-массив пользователей с полями `id`, `role` (`viewer` или `editor`), `password_hash`. `AUTH_TOKEN_TTL_SECONDS` по умолчанию равен 1 800, допустимы значения от 1 до 86 400. Без секрета или пользователей авторизация недоступна. Настройки кешируются до перезапуска процесса. Секреты и пароли не храним в Git; передаем токены и учетные данные по HTTPS.

```sh
python -c 'import secrets; print(secrets.token_urlsafe(32))'
python -c 'from getpass import getpass; from pwdlib import PasswordHash; print(PasswordHash.recommended().hash(getpass()))'
```

**Формат пользователей**: пример структуры, вместо `<argon2-hash>` подставляется результат второй команды.

```dotenv
AUTH_USERS='[{"id":"anton","role":"editor","password_hash":"<argon2-hash>"},{"id":"reader","role":"viewer","password_hash":"<argon2-hash>"}]'
```

**Выдача токена**: Swagger `/docs` использует OAuth2 password flow. Пароль в curl запрашивается отдельно, токен из ответа передается как `Authorization: Bearer <access_token>`.

```sh
read -r -s AUTH_PASSWORD
curl -X POST http://127.0.0.1:8000/auth/token \
  -H 'Content-Type: application/x-www-form-urlencoded' \
  --data-urlencode 'username=anton' \
  --data-urlencode "password=$AUTH_PASSWORD"
unset AUTH_PASSWORD
```

**Проверка токена**: обязательны `sub`, `role`, `iat`, `exp`, `iss=reels-router`, `aud=experiments`; подпись проверяется только с HS256. `get_actor` возвращает контрактный `Actor`, проверяя также наличие пользователя и совпадение его роли с конфигурацией процесса. `require_editor` запрещает запись для viewer. Проверка владения записью остается в `ExperimentStore.delete_run(experiment_id, owner_id=actor.id)`.

**Подключение к API**: auth-router и обработчик `AuthError` уже подключены в `reels_router.main`. В другом FastAPI-приложении подключаются оба:

```python
from reels_router.auth import AuthError, auth_error_handler, router as auth_router

app.include_router(auth_router)
app.add_exception_handler(AuthError, auth_error_handler)
```

**Защита операций**: в обработчиках запуска и удаления требуется параметр `actor: Annotated[Actor, Depends(require_editor)]`. Для чтения с авторизацией используется `Depends(get_actor)`. Импорты:

```python
from typing import Annotated

from fastapi import Depends

from reels_router.auth import get_actor, require_editor
from reels_router.experiment_contract import Actor
```

**Граница интеграции**: в исходной ветке `checkpoint-4` обработчики экспериментов отсутствуют. Здесь не добавляем их реализацию. Проверяем зависимости через TestClient на тестовых `POST /experiments` и `DELETE /experiments/{experiment_id}`, используя `create_request` из общей фикстуры. При объединении с API зависимости нужно поставить на рабочие обработчики; после объединения требуется повторить проверки уже на них.

**Локальная проверка**: Python 3.12, отдельное окружение. Сервисы, модель и PostgreSQL не нужны.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
pip install -r requirements-auth-test.txt
PYTHONPATH=src pytest tests/test_auth.py
ruff check src/reels_router/auth.py src/reels_router/experiment_contract.py tests/test_auth.py
mypy
```

**Область статических проверок**: Ruff проверяет модуль авторизации, общий контракт и тесты авторизации. Strict mypy проверяет авторизацию и контракт. Остальной существующий пайплайн в эту проверку типов не входит. Эти же команды добавлены в Python CI; полный набор тестов запускается после установки `requirements-test.txt`.
