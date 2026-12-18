"""Read-only planning projection. Takes one normalized window from the same build.

A workout title, a plan and a recording are distinct claims. Only the last
supports an observed date. No schedule or intensity is computed here.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, timedelta

from evals.ab.coaching_brief import _compact, _cycle, _table

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _observations(rows: list[dict], today: date) -> dict:
    """Show dated exposures without inferring adherence or type from duration."""
    runs = defaultdict(list)
    lifts = defaultdict(list)
    unmeasured = []
    for row in rows:
        day = date.fromisoformat(row["date"])
        if not today - timedelta(days=41) <= day <= today:
            continue
        if row["sport"] == "strength" and row.get("session_label"):
            lifts[row["session_label"]].append([day.isoformat(), row["activity_id"]])
        if row["sport"] != "running":
            continue
        if row.get("duration_minutes") is None:
            unmeasured.append([day.isoformat(), row["activity_id"]])
            continue
        runs[day - timedelta(days=day.weekday())].append(row)

    longest = []
    for monday, week in sorted(runs.items()):
        duration = max(row["duration_minutes"] for row in week)
        for row in sorted(week, key=lambda r: (r["date"], r["activity_id"])):
            if row["duration_minutes"] == duration:
                day = date.fromisoformat(row["date"])
                longest.append([
                    day.isoformat(), WEEKDAYS[day.weekday()],
                    duration, row.get("distance_km"), row["activity_id"], len(week),
                ])
    return {
        "range": [(today - timedelta(days=41)).isoformat(), today.isoformat()],
        "weekly_longest_observed_by_minutes": {
            "cols": ["date", "weekday", "minutes", "km", "activity_id", "timed_runs_in_week"],
            "rows": longest,
        },
        "unknown_run_durations": sorted(unmeasured),
        "strength_activity_titles": {k: sorted(v) for k, v in sorted(lifts.items())},
    }


def _timeline(ctx: dict) -> list[dict]:
    """Keep identity-linked observations separate from their prescriptions."""
    # A verified attachment may have been reduced to identity-only in recent_actuals.
    # Restore only the measured fields and only for a unique, same-date join.
    attached = defaultdict(list)
    for row in ctx.get("cycle_sessions") or []:
        actual = row.get("activity")
        if actual and actual.get("activity_id"):
            attached[row["date"], actual["activity_id"]].append(actual)
    records = []
    recent = ctx["recent_actuals"]
    counts = Counter(row["activity_id"] for row in recent)
    for row in recent:
        matches = attached[row["date"], row["activity_id"]]
        evidence = matches[0] if len(matches) == 1 and counts[row["activity_id"]] == 1 else {}
        actual = {**evidence, **row}
        records.append({k: v for k, v in actual.items()
                        if k not in ("body_stress", "adaptation", "cost")})
    return sorted(records, key=lambda r: (r["date"], r["activity_id"]))


def planning_view(response: dict, window: list[dict] | None, target: date) -> dict:
    """Condense a full-product planning read; keep unfamiliar reads unchanged."""
    ctx = response.get("context") or {}
    plan = (response.get("plan_state") or {}).get("current_plan")
    if (response.get("status") != "passed" or not plan
            or not isinstance(ctx.get("recent_actuals"), list)
            or not isinstance(ctx.get("cycle_sessions"), list)
            or (response.get("delivery") or {}).get("unresolved_delivery")):
        return response
    today = date.fromisoformat(ctx["as_of"][:10])
    fresh = ctx["freshness"]["activities"] == "fresh"
    week = plan["week"]
    sessions = []
    for row in week["sessions"]:
        session = {k: row[k] for k in (
            "scheduled_date", "session_id", "sport", "label", "purpose", "planned_minutes",
            "prescription", "priority", "body_stress", "hard", "coach_note", "measures",
        ) if k in row}
        if not session.get("prescription"):
            session["plan"] = row.get("plan")
        if row["scheduled_date"] >= today.isoformat():
            session["execution"] = row.get("execution")
            session["fallback"] = row.get("fallback")
            session["time_window"] = row.get("time_window")
        sessions.append(session)
    # Only the planning view uses the narrower projection. Full evidence remains
    # in the original snapshot; an absent measurement is not a negative verdict.
    history = _observations(window, today) if fresh and window is not None else None
    records = _timeline(ctx)
    focus = {
        "goal_context": ctx["goal_context"],
        "review_frame": ctx["review_frame"],
        "target_week": [target.isoformat(), (target + timedelta(days=6)).isoformat()],
        "measurement_evidence": ctx.get("measurement_evidence"),
        "observed_history": history,
        "recent_actuals": _table(records),
        "step_execution": ctx.get("step_execution"),
        "constraints": ctx["constraints"],
    }
    # Project only the original prescription half for cycle rows already represented
    # by the stored week. Retain every original attachment not covered by a record.
    known = {(s["scheduled_date"], s["session_id"], s.get("prescription")) for s in sessions}
    past = []
    for row in _cycle(ctx["cycle_sessions"], records):
        item = dict(row)
        if (row["date"], row["session_id"], row.get("prescription")) in known:
            item.pop("prescription", None)
        past.append(item)
    focus["cycle_sessions"] = _table(past)
    # Past delivery and the editing grammar do not answer this advisory turn.
    # Retain a route to the source evidence instead of repeating its full index.
    for key, value in ctx.items():
        if key in focus:
            continue
        if key == "current_calendar" and isinstance(value, list):
            value = [s for s in value if s["date"] >= today.isoformat()]
        if key == "baseline_evidence" and isinstance(value, list):
            value = [r for r in value if r.get("observed") is not None]
        focus[key] = _compact(value)
    delivery = response.get("delivery") or {}
    index = response.get("evidence_index") or {}
    available = [group["group"] for group in index.get("not_loaded", [])]
    if "sessions" in delivery:
        delivery = {**delivery, "sessions": _compact([
            s for s in delivery["sessions"] if s["scheduled_date"] >= today.isoformat()
        ])}
    if "unknowns" in response and response["unknowns"] != ctx.get("unknowns"):
        focus["read_unknowns"] = response.get("unknowns")
    return {
        "context": focus,
        "plan_state": {
            **response["plan_state"],
            "current_plan": {
                **plan, "week": {**week, "sessions": _table(sessions)},
            },
        },
        **{k: v for k, v in response.items()
           if k not in ("context", "plan_state", "delivery", "unknowns", "evidence_index")
           and not (k == "context_id" and v == focus.get("context_id"))},
        "additional_evidence_groups": available,
        "delivery": delivery,
    }


def _patterns(history: dict, target: date) -> dict:
    """Observed dates and gaps to possible dates, without picking one."""
    runs = history["weekly_longest_observed_by_minutes"]["rows"]
    summary = {}
    by_weekday = defaultdict(list)
    for row in runs:
        by_weekday[row[1]].append(row[0])
    summary["weekly_maximum_duration_run_dates_by_weekday"] = dict(by_weekday)
    prior = [date.fromisoformat(row[0]) for row in runs if date.fromisoformat(row[0]) < target]
    if prior:
        last = max(prior)
        summary["days_from_observation"] = {
            "from": last.isoformat(),
            "to": {name: (target - last).days + i for i, name in enumerate(WEEKDAYS)},
        }
    return summary


def coach_read(response: dict, window: list[dict] | None, target: date) -> dict:
    """Separate elapsed plans from the open part of a cycle on an advisory read."""
    view = planning_view(response, window, target)
    if view is response:
        return response
    ctx = view["context"]
    history = ctx["observed_history"]
    if history:
        history = {**_patterns(history, target), **history}
    plan = view["plan_state"]["current_plan"]
    today = ctx["as_of"][:10]
    # Do not present the expired menu as the prescription to follow now.
    if (date.fromisoformat(plan["week"]["start"]) + timedelta(days=6)).isoformat() < today:
        plan["elapsed_week_prescription"] = plan.pop("week")
    cycle = plan["cycle"]
    outlook = []
    for week in cycle["outlook"]:
        end = date.fromisoformat(week["week_start"]) + timedelta(days=6)
        if end.isoformat() >= today:
            outlook.append({**week, "week_end": end.isoformat()})
    plan["cycle"] = {**cycle, "outlook": outlook}
    step = ctx.get("step_execution") or {}
    dates = sorted({row["date"] for row in step.get("sessions", [])})
    frame = ctx["review_frame"]
    view["context"] = {
        "as_of": ctx["as_of"],
        "cycle_day": frame["cycle_day"],
        "goal_context": ctx["goal_context"],
        "target_week": ctx["target_week"],
        "recorded_patterns_not_prescriptions": history,
        "dates_with_step_evidence": dates,
        "constraints": ctx["constraints"],
        **{k: v for k, v in ctx.items() if k != "observed_history"},
    }
    return view


def _step_values(value: dict) -> dict:
    """Transpose the original step columns into named series with explicit units."""
    names = value["row_fields"]

    def step(block: dict) -> dict:
        if "steps" in block:
            return {**block, "steps": [step(child) for child in block["steps"]]}
        rows = block.get("rows")
        if not rows or any(len(row) != len(names) for row in rows):
            return block
        columns = {key: list(values) for key, values in zip(names, zip(*rows), strict=True)}
        pace = columns.get("pace_sec_per_km")
        if pace and all(v is None or type(v) is int and v >= 0 for v in pace):
            columns.pop("pace_sec_per_km")
            columns["pace_mm_ss_per_km"] = [
                None if v is None else f"{v // 60}:{v % 60:02}" for v in pace
            ]
        return {**{k: v for k, v in block.items() if k != "rows"}, "observed": columns}

    return {**value, "sessions": [step(session) for session in value["sessions"]]}


def _summary(history: dict, target: date) -> list[str]:
    """Group observations by weekday. Never choose which one to carry forward."""
    observations = history["weekly_longest_observed_by_minutes"]["rows"]
    result = []
    for weekday, dates in history["weekly_maximum_duration_run_dates_by_weekday"].items():
        seen = sorted(set(dates))
        if not seen:
            continue
        matching = [row for row in observations if row[1] == weekday]
        minutes = [row[2] for row in matching]
        count = len({date.fromisoformat(r[0]).isocalendar()[:2] for r in observations})
        result.append(
            f"{weekday}: {len(seen)} of {count} observed weeks had a longest recorded run "
            f"on this weekday ({', '.join(seen)}; minutes {minutes})."
        )
    gap = history.get("days_from_observation")
    if gap:
        result.append(f"Calendar days since {gap['from']} by possible date: " + ", ".join(
            f"{name} {(target + timedelta(days=i)).isoformat()} = {gap['to'][name]}"
            for i, name in enumerate(WEEKDAYS)
        ))
    return result


def decision_read(response: dict, window: list[dict] | None, target: date) -> dict:
    """Render the 28-day goal and facts beside the outlook they inform."""
    view = coach_read(response, window, target)
    if view is response:
        return view
    ctx = view["context"]
    history = ctx["recorded_patterns_not_prescriptions"]
    if history:
        history["summary"] = _summary(history, target)
        history.pop("weekly_maximum_duration_run_dates_by_weekday")
        history.pop("days_from_observation", None)
    if ctx.get("step_execution"):
        ctx["step_execution"] = _step_values(ctx["step_execution"])
    plan = view["plan_state"]["current_plan"]
    cycle = plan["cycle"]
    remaining = cycle.pop("outlook")
    focus = {
        "as_of": ctx["as_of"],
        "cycle_day": ctx["cycle_day"],
        "goal": ctx.pop("goal_context"),
        "availability_and_symptoms": ctx.pop("constraints"),
        "observed_rhythm": history.pop("summary") if history else None,
        "observed_steps": ctx.pop("step_execution"),
        "remaining_outlook_subject_to_revision": remaining,
    }
    ctx.pop("dates_with_step_evidence")
    return {**view, "planning_evidence": focus}


def proposal_view(response: dict, window: list[dict] | None, target: date) -> dict:
    """The actual planning horizon and the reason for each comparison, read-only."""
    view = decision_read(response, window, target)
    if view is response:
        return view
    ctx = view["context"]
    today = date.fromisoformat(ctx["as_of"][:10])
    last = date.fromisoformat(ctx["review_frame"]["cycle_end"])
    first = max(target, today)
    focus = view.pop("planning_evidence")
    focus["open_dates_this_week"] = [
        [day.isoformat(), WEEKDAYS[day.weekday()]]
        for day in (target + timedelta(days=i) for i in range(7)) if first <= day <= last
    ]
    focus["remaining_in_cycle_including_today"] = max(0, (last - today).days + 1)
    focus["planned_measurement_readings"] = ctx.pop("measurement_evidence")
    # Put the scheduling evidence next to the athlete's question. The earlier
    # prescription is historical, not an instruction to reschedule it.
    view["planning_evidence"] = focus
    return view


def remaining_cycle(response: dict, window: list[dict] | None, target: date) -> dict:
    """Show which parts of the cycle are still open without pro-rating a dose."""
    view = proposal_view(response, window, target)
    if view is response:
        return response
    plan = view["plan_state"]["current_plan"]
    cycle = plan["cycle"]
    focus = view["planning_evidence"]
    today = date.fromisoformat(view["context"]["as_of"][:10])
    windows = []
    for week in focus.pop("remaining_outlook_subject_to_revision"):
        start = date.fromisoformat(week["week_start"])
        end = date.fromisoformat(week["week_end"])
        windows.append({
            "open_from": max(today, start).isoformat(),
            "through": end.isoformat(),
            "elapsed_days": max(0, (today - start).days),
            "original_full_week_direction": week["intent"],
            "original_full_week_examples_not_owed": week["key_sessions"],
            "relation_to_primary": week["relation_to_primary"],
        })
    focus["remaining_weeks"] = windows
    focus["reasons_to_reconsider_cycle_direction"] = cycle.pop("adjust_conditions")
    focus["cycle_stop_conditions"] = cycle.pop("stop_conditions")
    return view


def boundary_read(response: dict, window: list[dict] | None, target: date) -> dict:
    """Put uninterrupted recorded running days beside the first possible new date.

    A fact about adjacency, with no threshold or prescribed change. Never turn a
    future day or a gap in observations into rest.
    """
    ctx = response.get("context") or {}
    if not ctx.get("as_of"):
        return response
    today = date.fromisoformat(ctx["as_of"][:10])
    project = remaining_cycle if target < today <= target + timedelta(days=6) else proposal_view
    result = project(response, window, target)
    if result is response or not window or ctx["freshness"]["activities"] != "fresh":
        return result
    focus = result["planning_evidence"]
    dates = focus["open_dates_this_week"]
    if not dates or today < target:
        return result
    runs = defaultdict(list)
    for row in window:
        if row["sport"] == "running":
            runs[row["date"]].append([row["activity_id"], row.get("duration_minutes")])
    if today.isoformat() in runs:
        return result
    day = today - timedelta(days=1)
    preceding = []
    while day.isoformat() in runs and day >= today - timedelta(days=41):
        preceding.append([day.isoformat(), runs[day.isoformat()]])
        day -= timedelta(days=1)
    if preceding:
        focus["first_open_date_context"] = {
            "consecutive_recorded_run_days_before_today": list(reversed(preceding)),
            "columns": ["date", "runs_as_activity_id_and_minutes"],
            "if_running_today": f"{len(preceding) + 1} consecutive days including {today.isoformat()}",
        }
    return result
