# Запуск планировщика

Планировщик строит пешие маршруты по подтверждённым точкам в часовом поясе `Asia/Tokyo`. [Схема и модули](../research/route_planning/README.md)

## Пример на сохранённых данных

Из корня репозитория запусти на Python 3.12.

```sh
python -m pip install -r requirements-itinerary.txt
```

В примере уже есть матрица OSRM и JSON с пожеланиями из ролика.

```sh
python -X utf8 -m src.itinerary research/route_planning/example_request.json --matrix research/route_planning/walk_matrix.json --context research/route_planning/example_context.json
```

## Запуск с Groq и Geoapify

Задай `GROQ_API_KEY` и `GEOAPIFY_API_KEY` в окружении или в `.env`. Для другого файла используй `--env-file`.

```sh
python -X utf8 -m src.itinerary research/route_planning/example_request.json --save-context outputs/context.json --save-matrix outputs/matrix.json --output outputs/itinerary.json
```

Флаг `--skip-context` считает маршрут по подтверждённым полям. При сбое Groq планировщик сам переходит в этот режим и добавляет предупреждение `context_unavailable`. [Structured Outputs в Groq](https://console.groq.com/docs/structured-outputs) · [Geoapify Route Matrix](https://apidocs.geoapify.com/docs/route-matrix/)

## Вход и выход

| Поле | Смысл |
| --- | --- |
| `places` | ID, имя и координаты. Укажи `visit: false` для точки старта, финиша или кафе, которое нужно только для обеда. Для визита можно задать длительность, приоритет, обязательность и билет |
| `places[].opening` | Часы работы по датам. В каждом окне есть `opens`, `closes` и при необходимости `last_entry`. Пустой список означает закрытие. Если для даты нет записи, часы неизвестны |
| `days` | Дата, старт, необязательный финиш и границы дня. Для гибкого старта задай `earliest_start` и `latest_start`. Для обеда укажи место, окно и длительность |
| `reels` и `preferences` | Транскрипты, подписи и пожелания пользователя |
| `confirmed_rules` | Правила `before` и `same_day` с полями `first` и `second`. Если оба визита вошли в план, он соблюдает эти правила. ID обеда имеет вид `lunch:YYYY-MM-DD` |
| `sunset_by_date` | Локальное время заката по датам |
| `walk_buffer` | Запас на ходьбу. По умолчанию 1,2, то есть 20% поверх времени из матрицы |

[Пример запроса](../research/route_planning/example_request.json) содержит террасу в Асакусе, обед в том же инфоцентре и визит на Skytree в момент заката.

Функция [`run_pipeline()`](../src/itinerary.py) возвращает план, матрицу и извлечённые пожелания. В каждой остановке есть время прибытия, время визита, минуты ходьбы и ожидания. У готового плана статус `planned`. При неизвестных часах одного из визитов ставим `provisional`. Если обязательный визит не помещается ни в одно окно, ставим `blocked`. Результат поиска без расписания имеет статус `search_limit` или `no_plan`.

## Проверки

```sh
python -X utf8 -m unittest discover -s tests -v
```

Тесты проверяют запросы к Groq и Geoapify через HTTP-заглушки, порядок визитов, обед, билет, закрытие и недоступные переходы. [Результаты пилота](../research/route_planning/README.md)
