"""Подготовка направленной пешей матрицы из Geoapify или снимка."""

import math

from .itinerary_types import TravelMatrix


def fetch_matrix(request, client):
    places = request.places
    points = [[place.lon, place.lat] for place in places]
    size = len(points)
    seconds = [[None] * size for _ in points]
    # Geoapify принимает до 1000 пар за запрос.
    block_size = 31
    for row in range(0, size, block_size):
        sources = points[row:row + block_size]
        for column in range(0, size, block_size):
            targets = points[column:column + block_size]
            record = client.route_matrix(sources, targets, mode=request.mode)
            try:
                matrix = record["payload"]["sources_to_targets"]
                parsed = {}
                for entries in matrix:
                    for entry in entries:
                        i, j = entry["source_index"], entry["target_index"]
                        if type(i) is not int or type(j) is not int:
                            raise ValueError("Geoapify вернул неверные индексы матрицы")
                        if (i, j) in parsed or not (0 <= i < len(sources) and 0 <= j < len(targets)):
                            raise ValueError("Geoapify вернул повторные или неверные индексы матрицы")
                        parsed[i, j] = entry["time"]
                if len(parsed) != len(sources) * len(targets):
                    raise ValueError("Geoapify вернул неполную матрицу")
            except (KeyError, TypeError):
                raise ValueError("Некорректный формат матрицы Geoapify") from None
            for (i, j), time_seconds in parsed.items():
                seconds[row + i][column + j] = time_seconds
    return TravelMatrix(
        mode=request.mode,
        source="Geoapify Route Matrix",
        locations=[{"id": place.id, "lat": place.lat, "lon": place.lon} for place in places],
        seconds=seconds,
    )


def prepare_walk(request, matrix):
    positions = {point.id: index for index, point in enumerate(matrix.locations)}
    for place in request.places:
        if place.id not in positions:
            raise ValueError(f"В матрице отсутствует место {place.id}")
        location = matrix.locations[positions[place.id]]
        for attribute in ("lat", "lon"):
            coordinate = getattr(location, attribute)
            if coordinate is not None and not math.isclose(
                coordinate, getattr(place, attribute), abs_tol=0.00001
            ):
                raise ValueError(f"Координаты {place.id} отличаются от снимка матрицы")
    walk = {}
    for origin in request.places:
        for destination in request.places:
            pair = (origin.id, destination.id)
            seconds = matrix.seconds[positions[origin.id]][positions[destination.id]]
            if origin.id == destination.id:
                walk[pair] = 0
            else:
                walk[pair] = None if seconds is None else math.ceil(seconds * request.walk_buffer / 60)
    return walk
