"""Контракт между подтверждением мест и планированием поездки."""

from datetime import date as Date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


Text = Annotated[str, Field(min_length=1)]
Clock = Annotated[str, Field(pattern=r"^(?:(?:[01]\d|2[0-3]):[0-5]\d|24:00)$")]
Duration = Annotated[int, Field(strict=True, gt=0, le=1440)]
Priority = Annotated[int, Field(strict=True, ge=1, le=5)]
Latitude = Annotated[float, Field(ge=-90, le=90, allow_inf_nan=False)]
Longitude = Annotated[float, Field(ge=-180, le=180, allow_inf_nan=False)]
Seconds = Annotated[float, Field(ge=0, allow_inf_nan=False)]


def minutes(clock):
    hours, minute = map(int, clock.split(":"))
    return 60 * hours + minute


def format_clock(value):
    hours, minute = divmod(value, 60)
    return f"{hours:02d}:{minute:02d}"


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Opening(InputModel):
    opens: Clock
    closes: Clock
    last_entry: Clock | None = None

    @model_validator(mode="after")
    def validate_order(self):
        if self.opens >= self.closes:
            raise ValueError("opens должен быть раньше closes в пределах суток")
        if self.last_entry is not None and not self.opens <= self.last_entry <= self.closes:
            raise ValueError("last_entry должен попадать в часы работы")
        return self


class Booking(InputModel):
    date: Date
    start: Clock


class Place(InputModel):
    id: Text
    name: Text
    lat: Latitude
    lon: Longitude
    category: str = "other"
    visit: bool = True
    duration_min: Duration | None = None
    priority: Priority | None = None
    required: bool = False
    opening: dict[Date, list[Opening]] = Field(default_factory=dict)
    booking: Booking | None = None

    @model_validator(mode="after")
    def validate_place(self):
        if self.id.startswith("lunch:"):
            raise ValueError("Префикс lunch: зарезервирован для остановок на обед")
        if not self.visit and (self.required or self.booking):
            raise ValueError("Обязательный визит или билет требуют visit=true")
        return self


class Lunch(InputModel):
    place_id: Text
    earliest: Clock
    latest_end: Clock
    duration_min: Duration = 45

    @model_validator(mode="after")
    def validate_window(self):
        if minutes(self.latest_end) - minutes(self.earliest) < self.duration_min:
            raise ValueError("Временное окно обеда короче обеда")
        return self


class Day(InputModel):
    date: Date
    start_id: Text
    end_id: Text | None = None
    earliest_start: Clock
    latest_start: Clock | None = None
    finish_by: Clock
    lunch: Lunch | None = None

    @property
    def lunch_id(self):
        return f"lunch:{self.date}"

    @model_validator(mode="after")
    def validate_schedule(self):
        if not self.earliest_start <= (self.latest_start or self.earliest_start) < self.finish_by:
            raise ValueError("Интервал старта должен предшествовать концу дня")
        return self


class Relation(InputModel):
    kind: Literal["before", "same_day"]
    first: Text
    second: Text

    @model_validator(mode="after")
    def different_places(self):
        if self.first == self.second:
            raise ValueError("Для правила порядка или группы нужны разные остановки")
        return self


class Reel(InputModel):
    id: Text
    transcript: str = ""
    caption: str = ""


class ItineraryRequest(InputModel):
    timezone: Literal["Asia/Tokyo"] = "Asia/Tokyo"
    mode: Literal["walk"] = "walk"
    places: list[Place] = Field(min_length=1)
    days: list[Day] = Field(min_length=1)
    reels: list[Reel] = Field(default_factory=list)
    preferences: str = ""
    confirmed_rules: list[Relation] = Field(default_factory=list)
    sunset_by_date: dict[Date, Clock] = Field(default_factory=dict)
    walk_buffer: Annotated[float, Field(ge=1, allow_inf_nan=False)] = 1.2

    @model_validator(mode="after")
    def validate_references(self):
        place_ids = {place.id for place in self.places}
        if len(place_ids) != len(self.places):
            raise ValueError("ID мест должны быть уникальными")
        if len({day.date for day in self.days}) != len(self.days):
            raise ValueError("Даты маршрута должны быть уникальными")
        if len({reel.id for reel in self.reels}) != len(self.reels):
            raise ValueError("ID роликов должны быть уникальными")

        visit_ids = {place.id for place in self.places if place.visit}
        for day in self.days:
            referenced = [day.start_id, day.end_id, day.lunch.place_id if day.lunch else None]
            for place_id in referenced:
                if place_id is not None and place_id not in place_ids:
                    raise ValueError(f"День {day.date} ссылается на неизвестную точку {place_id}")
            if day.lunch:
                visit_ids.add(day.lunch_id)
        for rule in self.confirmed_rules:
            if not {rule.first, rule.second} <= visit_ids:
                raise ValueError("Подтверждённое правило ссылается на неизвестный визит")
        return self

    def text_sources(self):
        sources = {}
        if self.preferences:
            sources["user"] = self.preferences
        for reel in self.reels:
            if reel.transcript:
                sources[f"reel:{reel.id}:transcript"] = reel.transcript
            if reel.caption:
                sources[f"reel:{reel.id}:caption"] = reel.caption
        return sources

    def visit_catalog(self):
        catalog = {
            place.id: {"name": place.name, "category": place.category}
            for place in self.places if place.visit
        }
        place_names = {place.id: place.name for place in self.places}
        for day in self.days:
            if day.lunch:
                catalog[day.lunch_id] = {
                    "name": place_names[day.lunch.place_id],
                    "category": "lunch",
                    "date": day.date.isoformat(),
                }
        return catalog


class MatrixLocation(BaseModel):
    id: Text
    lat: Latitude | None = None
    lon: Longitude | None = None


class TravelMatrix(BaseModel):
    mode: Literal["walk", "foot"] = "walk"
    source: str = ""
    locations: list[MatrixLocation] = Field(min_length=1)
    seconds: list[list[Seconds | None]]

    @model_validator(mode="after")
    def validate_matrix(self):
        size = len(self.locations)
        if len({location.id for location in self.locations}) != size:
            raise ValueError("ID точек матрицы должны быть уникальными")
        if len(self.seconds) != size or any(len(row) != size for row in self.seconds):
            raise ValueError("Матрица времени должна быть квадратной и совпадать со списком точек")
        return self
