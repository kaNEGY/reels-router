"""Метрики извлечения и геокодирования по сохранённому датасету."""

import math
import re
import unicodedata
from collections import Counter


def normalize_name(name):
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", name).casefold()))


def flatten_places(places):
    for place in places:
        yield place
        yield from flatten_places(place.get("children", []))


def match_places(predictions, references, aliases):
    prediction_names = [normalize_name(place["name"]) for place in predictions]
    reference_names = [normalize_name(place["name"]) for place in references]
    available = dict(enumerate(reference_names))
    pairs = {}
    for include_aliases in (False, True):
        for index, name in enumerate(prediction_names):
            if index in pairs:
                continue
            key = aliases.get(name) if include_aliases else name
            candidate = next((i for i, value in available.items() if value == key), None)
            if candidate is not None:
                pairs[index] = candidate
                del available[candidate]
    return pairs


def has_coordinates(point):
    return isinstance(point, dict) and all(isinstance(point.get(k), (int, float)) for k in ("lat", "lon"))


def usable_reference(place):
    return (
        has_coordinates(place.get("coordinates"))
        and place.get("status") != "verified_area"
        and place.get("address_status") != "conflicting_sources"
    )


def distance_m(a, b):
    lat1, lat2 = math.radians(a["lat"]), math.radians(b["lat"])
    delta_lat = lat2 - lat1
    delta_lon = math.radians(b["lon"] - a["lon"])
    h = math.sin(delta_lat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(delta_lon / 2) ** 2
    return 12_742_000 * math.asin(math.sqrt(min(1, h)))


def evaluate_places(publications, aliases_by_shortcode):
    """Вернуть TP/FP/FN по публикациям и счётчики попаданий Geoapify."""
    counts = {"exact": [], "reviewed": []}
    geo = Counter()
    for publication in publications:
        predictions = publication["model_result"]["result"]["places"]
        references = list(flatten_places(publication["target_human_fixed"]["places"]))
        aliases = {
            normalize_name(prediction): normalize_name(reference)
            for prediction, reference in aliases_by_shortcode.get(publication["shortcode"], {}).items()
        }
        exact = match_places(predictions, references, {})
        reviewed = match_places(predictions, references, aliases)
        for rule, pairs in (("exact", exact), ("reviewed", reviewed)):
            tp = len(pairs)
            counts[rule].append({"tp": tp, "fp": len(predictions) - tp, "fn": len(references) - tp})

        candidates = [p.get("geocoding", {}).get("candidates", []) for p in predictions]
        geo["predictions"] += len(predictions)
        geo["predictions_with_candidates"] += sum(bool(items) for items in candidates)
        geo["reference_with_coordinates"] += sum(usable_reference(place) for place in references)
        for prediction_index, reference_index in reviewed.items():
            reference = references[reference_index]
            if not usable_reference(reference):
                continue
            geo["matched_reference_with_coordinates"] += 1
            distances = [
                distance_m(reference["coordinates"], item)
                for item in candidates[prediction_index] if has_coordinates(item)
            ]
            for radius in (100, 250, 500):
                for top in (1, 3):
                    geo[f"hits_top{top}_{radius}m"] += any(d <= radius for d in distances[:top])
    return counts, geo
