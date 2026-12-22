# Хранилище экспериментов чекпоинта 4

Команды выполняются из корня репозитория в окружении Python 3.12. Для импорта достаточно PostgreSQL. Для пересчёта нужны сохранённые предсказания из Git LFS. Кадры, ключи провайдеров, Kafka и запуск FastAPI для этих команд не нужны.

## Миграция и повторный импорт

Подготовьте пустую локальную БД и задайте `PG_HOST`, `PG_PORT`, `PG_DATABASE`, `PG_USER`, `PG_PASSWORD` и `PG_SSLMODE` в окружении или в `.env` по [примеру](../.env.example). Для локального сервера без TLS укажите `PG_SSLMODE=disable`. Роли нужны права на создание схемы и таблиц.

```sh
python -m pip install -r requirements-test.txt
export PYTHONPATH=src
alembic upgrade head
alembic check
python -m scripts.experiments import tests/fixtures/checkpoint4_experiments.json
python -m scripts.experiments import tests/fixtures/checkpoint4_experiments.json
```

В PowerShell задайте `$env:PYTHONPATH = "src"`. Alembic создаёт таблицы `reels_router.experiments` и `reels_router.experiment_metrics` независимо от SQL-миграций основного сервиса. Откат до `base` удаляет обе таблицы с данными, оставляя общую схему.

Импорт читает `experiments` и `metrics` из [фикстуры](../tests/fixtures/checkpoint4_experiments.json). Каждому UUID соответствует один отчёт, а внутри отчёта уникальна пара `(name, split)`. Повторный импорт заменяет набор метрик этого UUID в одной транзакции. При конфликте с пользовательским запуском или ошибке в отчёте откатывается весь файл. После обоих импортов в пустой базе останутся два эксперимента и две метрики.

## Офлайн-пересчёт

```sh
git lfs pull --include="dataset/final_dataset.json"
python -m scripts.experiments recalculate
```

Команда читает описания экспериментов, проверяет SHA-256 датасета и заново сопоставляет предсказания с ручной разметкой через [evaluate_places](../scripts/evaluate_dataset.py). Вариант `strict` сравнивает нормализованные названия, а `reviewed_aliases` учитывает [проверенные варианты](../dataset/place_name_aliases.json). Как в [ML.ipynb](../ML.ipynb), micro-F1 равен `2 × TP / (2 × TP + FP + FN)` по суммарным счётчикам всех публикаций.

| Протокол | Публикаций | micro_f1 |
| --- | ---: | ---: |
| `strict` | 117 | 0.41316685584562995 |
| `reviewed_aliases` | 117 | 0.8581157775255391 |

Команда `recalculate` работает без подключения к БД. Чтобы загрузить пересчитанные результаты, сохраните JSON через `--output` и передайте его импорту.

```sh
python -m scripts.experiments recalculate --output checkpoint4-results.json
python -m scripts.experiments import checkpoint4-results.json
```

## Пользовательские запуски

При старте сервиса `app.state.experiment_store` получает [реализацию](../src/reels_router/experiment_store.py) интерфейса [ExperimentStore](../src/reels_router/experiment_contract.py). Каждый метод открывает новую сессию. Список упорядочен по `created_at`, затем по UUID. Поле `total` учитывает фильтры до применения `limit` и `offset`.

`POST /experiments` пересчитывает и сохраняет метрики до ответа HTTP 201. Для уже сохранённого запуска со статусом `queued` укажите UUID и идентификатор владельца. Команда доступна из локального окружения с доступом к БД.

```sh
python -m scripts.experiments run "$RUN_ID" --owner-id "$OWNER_ID"
```

Для `poi_eval` на `reels-117-v1` команда определяет модель и хеш по описанию соответствующего эксперимента. Затем она пересчитывает метрику, повторно проверяет владельца и состояние записи и сохраняет результат со статусом `completed`. Автоматического обработчика очереди нет. Хранилище поддерживает `routing_eval`, но для маршрутов в фикстуре нет данных для пересчёта.

Удалить можно только свой запуск. PostgreSQL каскадно удаляет его метрики. Для импортированных и чужих записей `delete_run` возвращает `forbidden`, для отсутствующих — `missing`.

## Проверка на PostgreSQL

Используйте выделенную локальную БД с применённой миграцией и без посторонних записей. Укажите её имя в `TEST_PG_DATABASE` (в примере это `reels_experiments_test`). Остальные параметры берутся из тех же `PG_*`. При отсутствии `TEST_PG_DATABASE` pytest пропускает интеграционные проверки. Для проверки полного датасета загрузите JSON из Git LFS.

```sh
TEST_PG_DATABASE=reels_experiments_test python -m pytest -q tests/test_experiment_store.py
```
