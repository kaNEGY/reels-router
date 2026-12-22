# Исследовательское API Reels Router

В четвертом чекпоинте сервис показывает результаты извлечения мест из 117 публикаций, пересчитывает micro-F1 по разметке и сохраняет эксперименты в PostgreSQL. [Контракт](../src/reels_router/experiment_contract.py) описывает поля запросов и ответов.

## Запуск для проверки

Нужны Git LFS, Python 3.12 и Docker с Compose v2. Команды для Bash выполняются из корня репозитория.

```sh
git lfs pull --include="dataset/final_dataset.json"
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-auth-test.txt
```

Создайте отдельный `.env.research`. Команда попросит выбрать два локальных пароля и запишет только их Argon2-хеши. Пароль базы и секрет JWT генерируются автоматически.

```sh
python - <<'PY'
import getpass
import json
import secrets

from pwdlib import PasswordHash

hasher = PasswordHash.recommended()
users = [
    {"id": role, "role": role, "password_hash": hasher.hash(getpass.getpass(f"{role}: "))}
    for role in ("editor", "viewer")
]
with open(".env.research", "x", encoding="utf-8") as config:
    config.write(f"PG_PASSWORD={secrets.token_urlsafe(24)}\n")
    config.write(f"AUTH_JWT_SECRET={secrets.token_urlsafe(48)}\n")
    config.write(f"AUTH_USERS='{json.dumps(users)}'\n")
PY

docker compose --env-file .env.research -f compose.research.yaml up --build --wait
curl --fail http://127.0.0.1:8010/health
curl --fail http://127.0.0.1:8010/info
```

Compose поднимает PostgreSQL и приложение. При старте приложения Alembic создаёт таблицы, затем импортируются две оценки чекпоинта 3. Повторный запуск сохраняет пользовательские эксперименты. API использует сеть контейнера БД и доступен с хоста на loopback. Порт можно задать переменной `RESEARCH_PORT`. Отдельные сервисы Kafka, MinIO и модели для этой проверки не требуются.

Откройте [Swagger UI](http://127.0.0.1:8010/docs). Для защищённых запросов нажмите **Authorize**, введите логин `editor` или `viewer` и выбранный пароль. Запуск основного сервиса со скачиванием публикаций описан [отдельно](service-foundation.md).

## Маршруты

| Метод | Путь | Результат |
| --- | --- | --- |
| GET | `/info` | Назначение, трек и модель |
| GET | `/health` | Готовность API и таблиц экспериментов |
| POST | `/auth/token` | JWT по имени и паролю |
| GET | `/experiments` | Параметры, версии и статусы с фильтрами и пагинацией |
| GET | `/experiments/{experiment_id}/metrics` | Метрики эксперимента |
| GET | `/models/compare` | Сравнение двух экспериментов для одной метрики и подвыборки |
| POST | `/forward` | Предсказание GLM и цитаты источников для подготовленного Reel |
| POST | `/experiments` | Пересчёт и сохранение метрик с HTTP 201 |
| DELETE | `/experiments/{experiment_id}` | Удаление своего запуска с HTTP 204 |

Чтение экспериментов и сохранённый `forward` доступны обеим ролям. Пересчёт, удаление и живой `forward` доступны роли `editor`. Swagger описывает ошибки, включая HTTP 400 для несовместимого сравнения, 401 для невалидного JWT, 403 для недостаточных прав, 404 для неизвестного эксперимента и 422 для ошибки входной схемы.

## Пример на данных проекта

```sh
API=http://127.0.0.1:8010
read -rs -p 'Пароль editor: ' EDITOR_PASSWORD
printf '\n'
TOKEN=$(curl --fail --silent "$API/auth/token" \
  --data-urlencode 'username=editor' \
  --data-urlencode "password=$EDITOR_PASSWORD" | python -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')
unset EDITOR_PASSWORD

curl --fail "$API/experiments?kind=poi_eval&status=completed&limit=1&offset=0" \
  -H "Authorization: Bearer $TOKEN"
curl --fail "$API/models/compare?left_id=00000000-0000-4000-8000-000000000001&right_id=00000000-0000-4000-8000-000000000002&metric=micro_f1" \
  -H "Authorization: Bearer $TOKEN"
curl --fail "$API/forward" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"publication":"Deo6s-wMczX","model_id":"glm-5.3-flash","mode":"saved"}'

RUN_ID=$(curl --fail --silent "$API/experiments" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"dataset_version":"reels-117-v1","config":{"kind":"poi_eval","protocol":"reviewed_aliases"}}' \
  | python -c 'import json,sys; print(json.load(sys.stdin)["id"])')

curl --fail "$API/experiments/$RUN_ID/metrics" -H "Authorization: Bearer $TOKEN"
docker compose --env-file .env.research -f compose.research.yaml restart api
curl --retry 10 --retry-connrefused --retry-delay 1 --fail "$API/health"
curl --fail "$API/experiments/$RUN_ID/metrics" -H "Authorization: Bearer $TOKEN"
curl -i -X DELETE "$API/experiments/$RUN_ID" -H "Authorization: Bearer $TOKEN"
curl -i "$API/experiments/$RUN_ID/metrics" -H "Authorization: Bearer $TOKEN"
```

Сравнение выдаёт **41,3%** в строгом протоколе и **85,8%** при учёте проверенных вариантов написания. Это два способа сопоставления названий у одной модели. Сохранённый `forward` возвращает 18 прогнозов GLM с `source: "saved"`. После пересчёта создаётся отдельный эксперимент с метрикой по 117 публикациям. После удаления метрики этого запуска возвращают HTTP 404. [Методика пересчёта](experiment-store.md).

## Живой forward

Для `mode: "live"` используйте тот же shortcode. Загрузите кадры командой `git lfs pull --include="dataset/frames/000001/**"` и задайте `RESEARCH_ENABLE_LIVE=true`, `GLM_BASE_URL`, `GLM_MODEL` и `GLM_API_KEY` в локальном `.env.research`. После обновления конфигурации повторите команду `up --build --wait`. Адаптер использует сохранённые подпись, транскрипт и кадры, запускает те же этапы извлечения и возвращает `source: "live"`. Запросы тарифицируются провайдером. Таймаут возвращается как HTTP 504, недоступность модели или файлов — как HTTP 503.

## Проверки

```sh
PYTHONPATH=src python -m pytest tests
ruff check src/reels_router/auth.py src/reels_router/experiment_*.py src/reels_router/experiments_api.py src/reels_router/research_app.py tests/test_auth.py tests/test_experiment* scripts/checkpoint4_smoke.py
mypy
docker compose --env-file .env.research -f compose.research.yaml down
```

Pytest требует `requirements-test.txt` и `requirements-auth-test.txt`. Тесты PostgreSQL запускаются с отдельной тестовой базой по [инструкции](experiment-store.md#проверка-на-postgresql). GitHub Actions дополнительно запускает PostgreSQL и API через Compose и проверяет JWT, сохранение метрик после перезапуска и удаление. `down` останавливает сервисы, том с экспериментами сохраняется.
