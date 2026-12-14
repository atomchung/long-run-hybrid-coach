"""Offline planning view over one successful, already projected session read.

Keep the calendar and actuals in date order, index explicit labels separately,
and use the rendered prescription instead of repeating its execution grammar.
This is a reading experiment, never a replacement for an editable PlanState.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, timedelta
from typing import Any

ABSENT = "<absent>"


def _table(rows: list[dict]) -> dict:
    """Pack dict rows into a column table; absent keys stay distinct from null."""
    cols = list(dict.fromkeys(k for row in rows for k in row))
    return {"cols": cols, "rows": [[row.get(c, ABSENT) for c in cols] for row in rows]}


def _compact(value: Any) -> Any:
    """Use a table only for repeated records. Preserve unread and empty fields."""
    if isinstance(value, list) and len(value) > 1 and all(isinstance(v, dict) for v in value):
        return _table(value)
    if isinstance(value, dict):
        return {k: _compact(v) for k, v in value.items()}
    return value


def _by_kind(rows: list[dict], label: str, date: str, identity: str) -> dict:
    """Index explicit labels by day and id. A plan label never classifies an actual."""
    groups = defaultdict(list)
    for row in sorted(rows, key=lambda r: str(r.get(date))):
        if row.get(label):
            groups[row[label]].append([row.get(date), row.get(identity)])
    return dict(groups)


def _trajectory(ctx: dict, recent: list[dict]) -> dict:
    """Index recorded efforts by sport even when no reliable workout label exists."""
    today = date.fromisoformat(ctx["as_of"][:10])
    sports = defaultdict(list)
    for row in sorted(recent, key=lambda r: r["date"]):
        days = (today - date.fromisoformat(row["date"])).days
        sports[row["sport"]].append([
            row["date"], days, row["activity_id"], row.get("duration_minutes"),
            row.get("distance_km"), row.get("average_hr"),
        ])
    return {"cols": ["date", "days_ago", "activity_id", "min", "km", "avg_hr"],
            "by_sport": dict(sports)}


def _cycle(rows: list[dict], recent: list[dict]) -> list[dict]:
    """Reference an actual only if its complete attachment is already visible."""
    counts = Counter(r.get("activity_id") for r in recent)
    unique = {r["activity_id"]: r for r in recent
              if r.get("activity_id") and counts[r["activity_id"]] == 1}
    result = []
    for session in rows:
        activity = session.get("activity")
        actual = unique.get(activity.get("activity_id")) if activity else None
        if actual and all(k in actual and actual[k] == v for k, v in activity.items()):
            session = {**session, "activity": {"ref_activity_id": actual["activity_id"]}}
        result.append(session)
    return result


def _session(row: dict) -> dict:
    """The prescription is already rendered by the real gateway for this read."""
    if not row.get("prescription"):
        return row
    return {k: v for k, v in row.items() if k != "plan"}


def _handoff(ctx: dict, plan: dict, target: date) -> dict:
    """Put the target dates beside the prior prescription and its attributed evidence.

    Elapsed days describe calendar dates, never a claim that a dose was completed.
    Label attribution needs a single plan row matching both id and day.
    """
    labels = defaultdict(list)
    for session in plan["week"]["sessions"]:
        labels[session["scheduled_date"], session["session_id"]].append(session.get("label"))
    rows = []
    for row in ctx.get("cycle_sessions") or []:
        matches = labels[row["date"], row["session_id"]]
        activity = row.get("activity") or {}
        offset = (target - date.fromisoformat(row["date"])).days
        rows.append([
            row["date"], matches[0] if len(matches) == 1 else None, row["session_id"],
            row.get("prescription"), row.get("activity_evidence"), activity.get("activity_id"),
            activity.get("match_confidence"), activity.get("duration_minutes"),
            [offset, offset + 6],
        ])
    return {
        "goal": ctx.get("goal_context"),
        "cycle_day": ctx["review_frame"]["cycle_day"],
        "target_dates": [target.isoformat(), (target + timedelta(days=6)).isoformat()],
        "prior_sessions": {
            "cols": ["date", "planned_label", "session_id", "prescribed_only",
                     "evidence", "activity_id", "link_confidence", "observed_minutes",
                     "days_from_row_date_to_target_start_end"],
            "rows": rows,
        },
        "step_execution": ctx.get("step_execution"),
        "measurement_evidence": ctx.get("measurement_evidence"),
        "constraints": ctx.get("constraints"),
    }


def build_brief(response: dict, *, target: date | None = None) -> dict:
    """Return a compact experimental reading without mutating the source snapshot."""
    state = response.get("plan_state") or {}
    plan = state.get("current_plan")
    if response.get("status") != "passed" or not plan or not response.get("context"):
        return response
    week = plan["week"]
    sessions = [_session(s) for s in week["sessions"]]
    ctx = dict(response["context"])
    handoff = {}
    if target is not None:
        handoff["handoff"] = _handoff(ctx, plan, target)
        for key in ("goal_context", "measurement_evidence", "step_execution", "constraints"):
            ctx.pop(key, None)
    recent = ctx.get("recent_actuals") or []
    if ctx.get("cycle_sessions"):
        ctx["cycle_sessions"] = _cycle(ctx["cycle_sessions"], recent)
    brief = {
        **response,
        "plan_state": {**state, "current_plan": {
            **plan, "week": {**week, "sessions": _table(sessions)},
        }},
        "context": _compact(ctx),
        "by_kind": {
            "planned_date_id": _by_kind(sessions, "label", "scheduled_date", "session_id"),
            "recorded_date_id": _by_kind(recent, "session_label", "date", "activity_id"),
        },
    }
    if recent:
        brief["by_kind"]["recent_actuals"] = _trajectory(ctx, recent)
    if "delivery" in response:
        brief["delivery"] = _compact(response["delivery"])
    if "unknowns" in ctx and response.get("unknowns") == ctx["unknowns"]:
        brief.pop("unknowns", None)
    return {**handoff, **brief}
