"""One selected observation from a client-authorized source, separate from provider actuals."""

from __future__ import annotations

import datetime as dt
import math
import re
from typing import Any
from zoneinfo import ZoneInfo

from .athlete_evidence import AthleteEvidenceError, evidence_path, load_evidence
from .store import (
    _atomic_json,
    _exclusive_lock,
    _refuse_when_handed_off,
    canonical_hash,
    resolve_state_root,
)

SOURCE = r"[A-Za-z][A-Za-z0-9 ._-]{0,39}"
SPORTS = ("running", "cycling", "swimming", "walking", "other")
SETS = ("normal", "warmup", "dropset", "failure")
FIELDS = {
    "activity": {"sport", "distance_m"},
    "sleep": {"asleep_minutes"},
    "strength": {"title", "exercises"},
}
UTC = dt.timezone.utc


def _require(ok, message="Check the record fields and units."):
    if not ok:
        raise AthleteEvidenceError(message)


def _timestamp(value):
    try:
        _require(isinstance(value, str) and len(value) <= 45)
        stamp = dt.datetime.fromisoformat(value)
        _require(stamp.tzinfo is not None, "Include the time zone on both timestamps.")
        return stamp.astimezone(UTC)
    except (ValueError, OverflowError):
        raise AthleteEvidenceError(
            "Use ISO timestamps including their UTC offsets."
        ) from None


def _label(value, limit=160):
    _require(
        isinstance(value, str)
        and value.isprintable()
        and value.strip()
        and len(value) <= limit
        and not re.search(r"(?i)://|\bwww\.|\b(?:mailto|data|javascript):", value),
        "Use a short label without links.",
    )
    return value.strip()


def _number(value, limit, *, integer=False):
    if value is None:
        return None
    _require(
        type(value) in (int, float) and 0 <= value <= limit and math.isfinite(value)
    )
    _require(not integer or type(value) is int)
    return int(value) if value == int(value) else value


def _exercises(value):
    _require(isinstance(value, list) and 1 <= len(value) <= 100)
    exercises = []
    count = 0
    for ex in value:
        _require(isinstance(ex, dict) and set(ex) == {"title", "sets"})
        _require(isinstance(ex["sets"], list) and ex["sets"])
        count += len(ex["sets"])
        _require(count <= 500, "Send at most 500 sets per workout.")
        sets = []
        for row in ex["sets"]:
            _require(
                isinstance(row, dict) and set(row) == {"type", "weight_kg", "reps"}
            )
            _require(row["type"] in SETS)
            sets.append(
                dict(
                    type=row["type"],
                    weight_kg=_number(row["weight_kg"], 10000),
                    reps=_number(row["reps"], 100000, integer=True),
                )
            )
        exercises.append(dict(title=_label(ex["title"], 150), sets=sets))
    return exercises


def normalize(record: Any, now: dt.datetime) -> dict:
    """Reject unrecognized fields at every level; never retain the originating payload."""
    _require(isinstance(record, dict))
    kind = record.get("kind")
    _require(isinstance(kind, str) and kind in FIELDS)
    _require(set(record) == {"source", "kind", "start_time", "end_time"} | FIELDS[kind])
    source = record["source"]
    _require(
        isinstance(source, str)
        and re.fullmatch(SOURCE, source)
        and not source.lower().startswith("www."),
        "Use a short service name, never a URL or credential.",
    )
    start, end = (_timestamp(record[k]) for k in ("start_time", "end_time"))
    _require(
        start < end <= now,
        "Only completed records with ordered timestamps can be imported.",
    )
    item = dict(
        source=" ".join(source.split()),
        kind=kind,
        start_time=start.isoformat(),
        end_time=end.isoformat(),
    )
    if kind == "sleep":
        minutes = record["asleep_minutes"]
        _require(
            type(minutes) is int
            and 0 < minutes <= 1440
            and dt.timedelta(minutes=minutes) <= end - start <= dt.timedelta(days=1),
            "Check asleep minutes against the supplied time interval.",
        )
        item.update(asleep_minutes=minutes)
    elif kind == "activity":
        _require(record["sport"] in SPORTS)
        item.update(
            sport=record["sport"], distance_m=_number(record["distance_m"], 10000000)
        )
    else:
        item.update(
            title=_label(record["title"]), exercises=_exercises(record["exercises"])
        )
    return item


def _slot(item):
    return (item["source"].lower(), item["kind"], item["start_time"])


def _id(item):
    return canonical_hash(dict(item, source=item["source"].lower()))


def _receipt(rows, item):
    duplicate = False
    for row in rows:
        if _slot(row) == _slot(item):
            _require(
                _id(row) == _id(item),
                "Different record already stored for this service, kind and start. "
                "Review the original before retracting it.",
            )
            duplicate = True
    return dict(record_id=_id(item), saved=False, duplicate=duplicate, record=item)


def preview(state_dir, record, *, now):
    """No lock file, directory, preview token or receipt is written by a read."""
    item = normalize(record, now)
    return _receipt(load_evidence(state_dir).get("external_records", []), item)


def save(state_dir, record, *, now, confirmed):
    """Write one confirmed record under the same owner lock as conversational evidence."""
    _require(
        confirmed is True, "Saving an external record requires explicit confirmation."
    )
    item = normalize(record, now)
    root = resolve_state_root(state_dir)
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    with _exclusive_lock(root, operation="import-record"):
        _refuse_when_handed_off(root, "import-record")
        evidence = load_evidence(root)
        rows = evidence.setdefault("external_records", [])
        result = _receipt(rows, item)
        if not result["duplicate"]:
            rows.append(item)
            _atomic_json(evidence_path(root), evidence)
            result["saved"] = True
        return result


def retract(state_dir, record_id):
    """Remove only the exact contents previously read, never another revision at that time."""
    _require(
        isinstance(record_id, str) and re.fullmatch("[a-f0-9]{64}", record_id),
        "Provide the record_id from the external record.",
    )
    root = resolve_state_root(state_dir)
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    with _exclusive_lock(root, operation="retract-record"):
        _refuse_when_handed_off(root, "retract-record")
        evidence = load_evidence(root)
        rows = evidence.get("external_records", [])
        removed = None
        for i, row in enumerate(rows):
            if _id(row) == record_id:
                rows.pop(i)
                removed = dict(
                    record_id=record_id, kind=row["kind"], source=row["source"]
                )
                _atomic_json(evidence_path(root), evidence)
                break
        return dict(
            retracted=True,
            removed=removed,
            record_count=len(rows),
            note="Removed one external record."
            if removed
            else "No matching external record.",
        )


def _work(exercises):
    """Compare only complete ordinary working sets for an unambiguous movement."""
    groups = {}
    for ex in exercises:
        title = ex["title"].casefold()
        sets = [s for s in ex["sets"] if s["type"] != "warmup"]
        if (
            title in groups
            or not sets
            or any(
                s["type"] != "normal" or s["weight_kg"] is None or s["reps"] is None
                for s in sets
            )
        ):
            groups[title] = None
        else:
            groups[title] = (
                [s["weight_kg"] for s in sets],
                sum(s["reps"] for s in sets),
            )
    return {k: v for k, v in groups.items() if v}


def _metric(row):
    if row["kind"] == "sleep":
        return dict(asleep_minutes=row["asleep_minutes"])
    if row["kind"] == "activity":
        return dict(
            sport=row["sport"],
            distance_m=row["distance_m"],
            seconds=(
                _timestamp(row["end_time"]) - _timestamp(row["start_time"])
            ).total_seconds(),
        )
    return dict(
        exercises=len(row["exercises"]),
        sets=sum(len(ex["sets"]) for ex in row["exercises"]),
    )


def _overlaps(rows):
    """Mark both sides of every overlap, even across providers and page boundaries."""
    latest = {}
    ambiguous = set()
    for row in sorted(rows, key=lambda r: _timestamp(r["start_time"])):
        key = row["kind"]
        prior = latest.get(key)
        if prior and _timestamp(row["start_time"]) < _timestamp(prior["end_time"]):
            ambiguous.update((_slot(row), _slot(prior)))
        if not prior or _timestamp(row["end_time"]) > _timestamp(prior["end_time"]):
            latest[key] = row
    return ambiguous


def _summary(row, earlier, zone, ambiguous):
    result = dict(
        record_id=_id(row),
        source=row["source"],
        kind=row["kind"],
        start_time=_timestamp(row["start_time"]).astimezone(zone).isoformat(),
        end_time=_timestamp(row["end_time"]).astimezone(zone).isoformat(),
        **_metric(row),
    )
    if _slot(row) in ambiguous:
        return dict(result, overlap_unresolved=True)
    # Different sports can share the fallback label.
    if row.get("sport") == "other":
        return result
    current = _work(row["exercises"]) if row["kind"] == "strength" else None
    changes = []
    for other in earlier:
        if _slot(row)[:2] != _slot(other)[:2] or row.get("sport") != other.get("sport"):
            continue
        if _slot(other) in ambiguous:
            continue
        if current is None:
            result["previous"] = dict(record_id=_id(other), **_metric(other))
            break
        if not current:
            break
        # Consume the first occurrence of each movement, even if its details
        # are incomplete or the load changed. Never cherry-pick an older match.
        previous = _work(other["exercises"])
        for ex in other["exercises"]:
            name = ex["title"].casefold()
            if name in current:
                weights, reps = current.pop(name)
                if name in previous and weights == previous[name][0]:
                    changes.append(reps - previous[name][1])
    if changes:
        result["same_load_and_sets"] = dict(
            more_reps=sum(n > 0 for n in changes),
            same_reps=changes.count(0),
            fewer_reps=sum(n < 0 for n in changes),
        )
    return result


def review(state_dir, *, now, timezone_name, before=None):
    """Bound the model-facing page. Retain older records for inspection and retraction."""
    rows = load_evidence(state_dir).get("external_records", [])
    ordered = sorted(
        (r for r in rows if _timestamp(r["end_time"]) <= now),
        key=lambda r: (_timestamp(r["end_time"]), _id(r)),
        reverse=True,
    )
    index = 0
    if before is not None:
        index = next((i + 1 for i, r in enumerate(ordered) if _id(r) == before), None)
        _require(index is not None, "Unknown external record cursor.")
    if index >= len(ordered):
        return {}
    zone = ZoneInfo(timezone_name)
    ambiguous = _overlaps(ordered)
    page = [
        _summary(row, ordered[i + 1 :], zone, ambiguous)
        for i, row in enumerate(ordered[index : index + 8], index)
    ]
    return dict(
        records=page,
        more_before=page[-1]["record_id"] if index + len(page) < len(ordered) else None,
        provenance="Client-supplied observations. May overlap provider data. "
        "Never evidence of a plan match. Compare within each source only.",
    )
