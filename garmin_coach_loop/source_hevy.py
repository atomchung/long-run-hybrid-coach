"""Read a completed-workouts snapshot for one local context build."""

import math
from dataclasses import replace
from datetime import datetime

from .context_core import BuildWindow, SourceDomain


def _rows(value):
    if not isinstance(value, list) or not all(isinstance(x, dict) for x in value):
        raise ValueError("Hevy expected an array of objects")
    return value


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Hevy missing identifier or exercise title")
    return value.strip()


def _time(value):
    instant = datetime.fromisoformat(_text(value).replace("Z", "+00:00"))
    if instant.tzinfo is None:
        raise ValueError("Hevy timestamps need offsets")
    return instant


def _number(value, integer=False):
    if value is None:
        return None
    if (type(value) not in (float, int) or not math.isfinite(value)
            or value < 0 or (integer and int(value) != value)):
        raise ValueError("Invalid Hevy set measurement")
    return int(value) if integer else value


def _exercise(row, day, workout_id, index):
    title = _text(row.get("title"))
    assisted = row.get("exercise_template_id") == "E9E4089F" or "(assisted)" in title.casefold()
    basis = row.get("load_basis", "assistance" if assisted else "as_logged")
    reps = row.get("rep_basis", "as_logged")
    if basis not in ("as_logged", "per_hand", "assistance") or reps not in ("as_logged", "per_side"):
        raise ValueError("Unsupported Hevy load or repetition basis")
    notes = [f"Hevy {workout_id}, exercise {index}"]
    if basis != "as_logged":
        notes.append(f"Athlete load: {basis}" if basis == "per_hand" else "Assistance")
    if reps == "per_side":
        notes.append("Athlete reps: per_side")
    sets = []
    for n, raw in enumerate(_rows(row.get("sets")), 1):
        kind = raw.get("type", "normal")
        if kind not in ("normal", "warmup", "dropset", "failure"):
            raise ValueError("Unknown Hevy set type")
        if kind != "normal":
            notes.append(f"Set {n}: {kind}")
        kg = _number(raw.get("weight_kg"))
        sets.append({
            "set": n, "weight_kg": None if basis == "assistance" else kg,
            "assist_kg": kg if basis == "assistance" else None,
            "reps": _number(raw.get("reps"), integer=True), "rpe": _number(raw.get("rpe")),
        })
    if not sets:
        raise ValueError("Hevy exercise has no sets")
    return dict(date=day, exercise=title, category=None, source="hevy", sets=sets, notes=notes)


def read_snapshot(snapshot: dict, window: BuildWindow, domain: SourceDomain):
    """Keep one provider event and replace only its set evidence, never its physiology."""
    sessions, seen, linked, ignored = [], {}, set(), set()
    actuals = {row["activity_id"]: row for row in domain.recent_actuals}
    for workout in _rows(snapshot.get("workouts")):
        key = _text(workout.get("id"))
        if key in seen:
            if workout != seen[key]:
                raise ValueError("Conflicting Hevy snapshots for one workout")
            continue
        seen[key] = workout
        start, end = _time(workout.get("start_time")), _time(workout.get("end_time"))
        if start >= end or end > window.as_of:
            raise ValueError("Expected a completed Hevy workout as of context time")
        day = start.astimezone(window.as_of.tzinfo).date()
        if not window.window42_start <= day <= window.window42_end:
            continue
        exercises = _rows(workout.get("exercises"))
        if not exercises:
            raise ValueError("Hevy workout has no exercises")
        rows = [_exercise(row, day.isoformat(), key, n) for n, row in enumerate(exercises, 1)]
        # The provider context carries dates, not start instants. Same day alone
        # cannot identify a workout, much less prove a short one was a test.
        tests = workout.get("test_activity_ids", [])
        if not isinstance(tests, list):
            raise ValueError("Expected a list of test activity IDs")
        main = workout.get("activity_id")
        if main is not None or tests:
            for raw in [main, *tests]:
                identity = _text(raw)
                event = actuals.get(identity)
                if (not event or event["date"] != day.isoformat() or event["sport"] != "strength"
                        or identity in linked):
                    raise ValueError("Expected a unique same-day strength activity ID")
                linked.add(identity)
                if identity != main:
                    ignored.add(identity)
            rows[0]["notes"].append(f"Provider activity: {main}")
        sessions.extend(rows)

    structure = domain.set_structure
    if structure and linked:
        remaining = [r for r in structure["activities"] if r["activity_id"] not in linked]
        structure = dict(structure, activities=remaining) if remaining else None
    return sessions, replace(
        domain, set_structure=structure,
        recent_actuals=[r for r in domain.recent_actuals if r["activity_id"] not in ignored],
    )
