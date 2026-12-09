"""Independent schedule checks and measurements for the Tokyo pilot."""

from pilot_model import day_windows, hours_on, minute


def audit(case, plan, locations, walk, check_request=True):
    """Check the emitted schedule from inputs and the official schedule."""
    if plan["status"] != "planned":
        if plan["status"] == "unavailable" and case["goal"]["kind"] == "closed":
            place = case["goal"]["place"]
            if all(hours_on(locations[place], day["date"]) is None for day in case["days"]):
                return []
        return [{"code": "no_itinerary"}]

    issues = []
    seen = set()
    context_durations = case["context"].get("durations", {}) if check_request else {}
    ticket = case["context"].get("ticket") if check_request else None
    requested_days = {day.date: day for day in day_windows(case)}
    for route in plan["days"]:
        day = requested_days[route["date"]]
        if not day.start <= route["start"] <= day.latest_start:
            issues.append({"code": "invalid_departure", "date": day.date})
        previous_end, previous_place = route["start"], day.origin
        for stop in route["stops"]:
            place = stop["place"]
            location = locations[place]
            elapsed = stop["end"] - stop["start"]
            actual_end = stop["start"] + max(elapsed, context_durations.get(place, 0))
            hours = hours_on(location, day.date)
            if place in seen:
                issues.append({"code": "duplicate_visit", "place": place})
            seen.add(place)
            if (
                hours is None or stop["start"] < minute(hours[0]) or actual_end > minute(hours[1])
                or location.get("last_entry") and stop["start"] > minute(location["last_entry"])
            ):
                issues.append({"code": "outside_hours", "place": place})
            if elapsed < context_durations.get(place, 0):
                issues.append({"code": "visit_too_short", "place": place})
            if stop["start"] < previous_end + walk[previous_place, place]:
                issues.append({"code": "late_arrival", "place": place})
            if stop["start"] < route["start"] or actual_end > day.end:
                issues.append({"code": "daily_limit", "place": place})
            if place == "cafe" and (
                day.date != case["lunch"]["date"] or stop["start"] < minute(case["lunch"]["from"])
                or stop["end"] > minute(case["lunch"]["to"]) or elapsed != 45
            ):
                issues.append({"code": "invalid_lunch", "place": place})
            if ticket and place == ticket["place"] and (
                day.date != ticket["date"] or not minute(ticket["from"]) <= stop["start"] <= minute(ticket["to"])
            ):
                issues.append({"code": "missed_ticket", "place": place})
            previous_end, previous_place = actual_end, place
        return_walk = walk[previous_place, day.destination] if day.destination else 0
        if route["end"] > day.end or previous_end + return_walk > route["end"]:
            issues.append({"code": "late_finish", "date": day.date})
    required = set(case["required"]) | ({"cafe"} if "lunch" in case else set())
    issues.extend({"code": "required_missing", "place": place} for place in sorted(required - seen))
    return issues


def goal_met(goal, plan, issues):
    if issues:
        return False
    if goal["kind"] == "closed":
        return plan["status"] == "unavailable" and goal["place"] in plan["blocked"]
    stops = [
        dict(stop, date=day["date"])
        for day in plan["days"] for stop in day["stops"] if stop["place"] == goal.get("place")
    ]
    match goal["kind"]:
        case "legal":
            return plan["status"] == "planned"
        case "exclude":
            return not stops
        case "include":
            return bool(stops)
        case "duration":
            return any(stop["end"] - stop["start"] >= goal["minutes"] for stop in stops)
        case "present_at":
            return any(stop["date"] == goal["date"] and stop["start"] <= minute(goal["time"]) < stop["end"] for stop in stops)
        case "ticket":
            return any(stop["date"] == goal["date"] and stop["start"] == minute(goal["time"]) for stop in stops)
        case "date":
            return any(stop["date"] == goal["date"] for stop in stops)
    raise ValueError(f"Unknown test goal {goal['kind']}")


def measure(case, plan, locations, walk, stress_walk):
    issues = audit(case, plan, locations, walk)
    stops = [stop for day in plan["days"] for stop in day["stops"]]
    return dict(
        plan,
        goal_met=goal_met(case["goal"], plan, issues),
        issues=issues,
        stress_issues=audit(case, plan, locations, stress_walk) if plan["status"] == "planned" else None,
        metrics={
            "visits": sum(stop["place"] != "cafe" for stop in stops),
            "walk": sum(stop["walk"] for stop in stops) + sum(day["return_walk"] for day in plan["days"]),
            "wait": sum(stop["wait"] for stop in stops),
            "elapsed": sum(day["end"] - day["start"] for day in plan["days"]),
        },
    )
