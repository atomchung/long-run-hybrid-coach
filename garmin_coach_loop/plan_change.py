"""Project one coaching change request onto the current PlanState.

AGENTS.md invariant 4 splits the work: the model owns coaching judgment, deterministic
code owns everything mechanical. The agent-facing HTTP contract did not honour that split.
It asked for a complete candidate PlanState and a complete DecisionEvent, which are mostly
mechanical -- every unchanged field copied verbatim, plan and event versions, event
identity, hashes, timestamps, delivery bookkeeping -- and only incidentally coaching. A
model that has to rebuild all of that in order to move one session will eventually rebuild
it slightly wrong, and the validator will refuse a change the athlete actually wanted.

So the contract here carries coaching judgment only:

- which sessions to keep, move, reduce, replace, or add, and what each should now say;
- what the week, the goal, and the 28-day cycle should say;
- why: a summary, the evidence behind it, its effect, what to watch, what is unknown.

Everything else is derived here from the PlanState the store already holds. Notably:

- unchanged sessions and unchanged plan fields are *copied*, never re-authored;
- ``hard`` follows ``cost``, and ``publish_supported`` follows what delivery could
  actually send for a session, so neither can be claimed;
- ``prescription`` is rendered from the session's own plan, so the sentence the athlete
  reads and the structure the product checks can never be two different sessions;
- a change that invalidates an already-delivered workout resets that session's delivery
  observation, which is the transition the validator demands and a model kept forgetting;
- plan version, event id, event mode/action, timestamps and provenance are server-owned.

This module decides nothing about safety. It builds a candidate, and ``validate_bundle``
remains the only authority on whether that candidate may be adopted -- which is why there
is no threshold, no load rule, and no second opinion about coaching anywhere below. The
few refusals here are about the request being projectable at all: an operation naming a
session that does not exist, a "reduce" that raises the number it reduces, a running
session whose executable content changed without saying what it changed to.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
from collections.abc import Callable
from typing import Any

from .decision_scope import DECISION_SCOPE_MODES
from .delivery_content import delivery_session_content
from .prescription import (
    DEFAULT_LANGUAGE,
    SESSION_LABELS,
    language_of,
    render_prescription,
    session_title,
)
from .store import canonical_hash
from .validation import (
    ADAPTATIONS,
    ATHLETE_BASELINE_INTEGER_FIELDS,
    ATHLETE_BASELINE_NUMBER_FIELDS,
    BODY_STRESS,
    COSTS,
    DECISION_EVENT_SCHEMA_VERSION,
    PRIORITIES,
    REASON_CODES,
    SESSION_ASSESSMENT_OUTCOMES,
    SPORTS,
    STRENGTH_LOAD_FIELDS,
    STRENGTH_LOAD_OPTIONAL_FIELDS,
    anchoring_baseline,
    session_assessment_facts,
)


# The two mechanical reason codes are written only by the reconciler and by the verified
# delivery boundary. A coaching change request may never claim either, because both carry
# deterministic semantics this projection does not satisfy.
COACHING_REASON_CODES = REASON_CODES - {"planned_actual_reconciled", "delivery_verified"}

# No "remove". A session is kept, moved, reduced, or replaced -- dropping one silently is
# how a week quietly loses training nobody decided to drop. Replacing it with a rest or
# recovery session says the same thing and leaves the decision visible in history.
OPERATIONS = ("keep", "move", "reduce", "replace", "add")

_REQUIRED_FIELDS = (
    "summary",
    "reason_codes",
    "evidence",
    "goal_effect",
    "next_review_condition",
)
_OPTIONAL_FIELDS = (
    "unknowns", "sessions", "goal", "cycle", "week", "athlete_baseline", "decision_scope",
    "session_assessments",
)

_FALLBACK_ACTIONS = {"reduce", "move", "replace", "rest"}
_FALLBACK_FIELDS = ("action", "description")
_CYCLE_FIELDS = (
    "start",
    "end",
    "primary_adaptation",
    "maintenance_adaptation",
    "planned_evidence",
    "adjust_conditions",
    "stop_conditions",
    "outlook",
)
_WEEK_FIELDS = ("start", "intent")
_OUTLOOK_FIELDS = ("week_start", "intent", "key_sessions", "relation_to_primary")
_GOAL_OPTIONAL = ("measurement", "serves")
_MEASUREMENT_FIELDS = ("reference_session_id", "measurement_week_start", "compare")
_SESSION_ASSESSMENT_FIELDS = ("session_id", "date", "outcome", "basis")

# No operation accepts `prescription`: it is rendered from `plan` (archived issue #93), so a
# request that carried one would be authoring the sentence the structure already says.
# `plan` is required wherever a session is created or re-decided, and optional on
# `reduce`, which may be lowering the duration of work whose structure is unchanged.
# `purpose` is optional on `keep` alone among the untouched-schedule operations: nothing
# about the session's training moves, so match_status stays planned rather than the
# replaced a full `replace` would stamp on a rewording that changed nothing else.
# `coach_note` is optional on every operation, which is the only placement that works: the
# sentence is about the session, not about the change, and the case it exists for --
# "this week's long run is deliberately short, do not add to it" -- is most often a `keep`
# or a `reduce` rather than something the coach was rewriting anyway. Null clears it, the
# way null clears `measures` on a replace, because a note that no longer applies has to be
# removable without rewriting the session it sits on.
_COACH_NOTE = ("coach_note",)
# `label` is optional wherever a session's content is stated -- add, replace and reduce --
# and `_label` checks a sent one against the session's sport. A session without one is
# titled with its sport's own word.
_OPERATION_FIELDS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "keep": (("session_id",), ("purpose", *_COACH_NOTE)),
    "move": (("session_id", "scheduled_date"), ("time_window", *_COACH_NOTE)),
    "reduce": (
        ("session_id", "planned_minutes"),
        ("purpose", "plan", "label", *_COACH_NOTE),
    ),
    "replace": (
        ("session_id", "purpose", "adaptation", "cost", "planned_minutes", "plan"),
        (
            "sport",
            "scheduled_date",
            "body_stress",
            "priority",
            "time_window",
            "fallback",
            # Only on the two operations that decide what a session *is*. A move or a
            # reduce changes when or how much, and neither turns a session into the
            # cycle's measurement point or stops it being one.
            "measures",
            "label",
            *_COACH_NOTE,
        ),
    ),
    "add": (
        (
            "sport",
            "scheduled_date",
            "purpose",
            "adaptation",
            "body_stress",
            "cost",
            "priority",
            "planned_minutes",
            "plan",
            "fallback",
        ),
        ("time_window", "measures", "label", *_COACH_NOTE),
    ),
}

# What the athlete has to see to recognise their own week in a preview: when it happens,
# what it is, how long, how hard, and the prescription in their own wording.
_PREVIEW_SESSION_FIELDS = (
    "session_id",
    "scheduled_date",
    "sport",
    "adaptation",
    "cost",
    "priority",
    "planned_minutes",
    "prescription",
    "time_window",
    "match_status",
    # What the coach said about this session, shown in the same preview the athlete
    # confirms. A note they never saw is a note they never agreed to hand to their own
    # watch, and it is the half of the preview that says *why* the week looks like this.
    "coach_note",
)


class ChangeRequestError(RuntimeError):
    """A change request cannot be projected onto the current PlanState."""


# --------------------------------------------------------------------------------------
# A client that learns one problem per call spends a round trip per problem: a real one
# needed six before a preview was accepted, and two of the six repeated a refusal it had
# already been given (issue #400). So the structural checks below are collected rather
# than raised one at a time, in the same style `validation.py` already uses for the
# semantic layer -- an `errors` list that is appended to and read once.
#
# What it deliberately does not do is let a *semantic* check continue. Those read stored
# state, and the code around them assumes the value they just refused: the session lookup
# that raises "not a session in the current week" is what keeps the two lines after it
# from dereferencing None. Collection is for problems decidable from the request body
# alone.
class _Errors:
    """Collected structural refusals for one request."""

    def __init__(self) -> None:
        self.messages: list[str] = []

    def try_(self, call: Callable[[], Any], *, default: Any = None) -> Any:
        """Run one check; record its refusal instead of propagating it."""
        try:
            return call()
        except ChangeRequestError as exc:
            self.messages.append(str(exc))
            return default

    @property
    def clean(self) -> bool:
        return not self.messages

    def raise_collected(self) -> None:
        """One message for one problem, byte-identical to before; a list for more."""
        if not self.messages:
            return
        if len(self.messages) == 1:
            raise ChangeRequestError(self.messages[0])
        numbered = " | ".join(
            f"({position}) {message}"
            for position, message in enumerate(self.messages, start=1)
        )
        raise ChangeRequestError(f"{len(self.messages)} problems: {numbered}")


# Request-shape helpers. Every one fails closed rather than coercing.
# --------------------------------------------------------------------------------------


def _object(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ChangeRequestError(f"{field} must be an object")
    return value


def _array(value: Any, field: str) -> list[Any]:
    if not isinstance(value, list):
        raise ChangeRequestError(f"{field} must be an array")
    return value


def _keys(
    value: dict[str, Any],
    field: str,
    required: tuple[str, ...],
    optional: tuple[str, ...] = (),
) -> None:
    missing = sorted(set(required) - value.keys())
    unexpected = sorted(value.keys() - (set(required) | set(optional)))
    # Both halves in one message. Reporting the missing keys and returning sent a client
    # that had also misspelled one back for a second refusal it could have been told
    # about here (issue #400); the single-problem wording is unchanged either way.
    problems = []
    if missing:
        problems.append(f"is missing {', '.join(missing)}")
    if unexpected:
        problems.append(f"does not accept {', '.join(unexpected)}")
    if problems:
        raise ChangeRequestError(f"{field} {' and '.join(problems)}")


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ChangeRequestError(f"{field} must be a non-empty string")
    return value


def _enum(value: Any, field: str, allowed: set[str]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ChangeRequestError(f"{field} must be one of {', '.join(sorted(allowed))}")
    return str(value)


STRENGTH_MINUTES_DEFAULT = 60


def strength_minutes_default(context: dict[str, Any] | None) -> int:
    """The duration a strength session is prefilled with when the coach states none.

    A strength session's content is movements and sets, which carry no duration, so a
    coach asked for one had nothing to go on and either asked the athlete or made one up.
    The figure still matters -- the week's planned minutes, the no-added-volume check while
    a symptom stands, and matching a delivered session to what the watch recorded all read
    it -- so it is prefilled from what this athlete's own recent strength sessions took
    (the lower median), and from a fixed hour when none is on record.
    """
    rows = (context or {}).get("recent_actuals")
    durations = sorted(
        row["duration_minutes"]
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict)
        and row.get("sport") == "strength"
        and isinstance(row.get("duration_minutes"), int)
        and not isinstance(row.get("duration_minutes"), bool)
        and row["duration_minutes"] > 0
    )
    if not durations:
        return STRENGTH_MINUTES_DEFAULT
    return durations[(len(durations) - 1) // 2]


def _prefill_strength_minutes(
    request: dict[str, Any], before: dict[str, Any], minutes: int
) -> dict[str, Any]:
    """Fill planned_minutes on a strength add or replace that left it out."""
    operations = request.get("sessions")
    if not isinstance(operations, list):
        return request
    stored = _sessions_by_id(before)
    filled: list[Any] = []
    for op in operations:
        # Malformed operations pass through untouched; the shape checks refuse them.
        if (
            isinstance(op, dict)
            and op.get("operation") in ("add", "replace")
            and "planned_minutes" not in op
        ):
            sport = op.get("sport")
            if sport is None and op.get("operation") == "replace":
                sport = (stored.get(str(op.get("session_id"))) or {}).get("sport")
            if sport == "strength":
                op = {**op, "planned_minutes": minutes}
        filled.append(op)
    return {**request, "sessions": filled}


def _minutes(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ChangeRequestError(f"{field} must be an integer >= 0")
    return value


def _date(value: Any, field: str) -> str:
    try:
        return dt.date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        raise ChangeRequestError(f"{field} must be an ISO date, for example 2026-08-20") from None


def _text_array(value: Any, field: str, *, minimum: int = 0) -> list[str]:
    items = _array(value, field)
    if len(items) < minimum:
        raise ChangeRequestError(f"{field} must contain at least {minimum} item(s)")
    return [_text(item, f"{field}[{index}]") for index, item in enumerate(items)]


def _sessions_by_id(plan: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        session["session_id"]: session
        for session in ((plan.get("week") or {}).get("sessions") or [])
        if isinstance(session, dict) and isinstance(session.get("session_id"), str)
    }


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _utc_iso(moment: dt.datetime) -> str:
    return (
        moment.astimezone(dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


# --------------------------------------------------------------------------------------
# The coaching half of the request: prose, evidence, and the plan-level intent
# --------------------------------------------------------------------------------------


def _evidence(value: Any, errors: _Errors | None = None) -> list[dict[str, str]]:
    items = _array(value, "change_request.evidence")
    if not items:
        raise ChangeRequestError("change_request.evidence must cite at least one observation")
    evidence = []
    for index, raw in enumerate(items):
        field = f"change_request.evidence[{index}]"
        if errors is None:
            item = _object(raw, field)
            _keys(item, field, ("field", "observation"))
            evidence.append(
                {
                    "field": _text(item.get("field"), f"{field}.field"),
                    "observation": _text(item.get("observation"), f"{field}.observation"),
                }
            )
            continue
        # An item whose own type or key set is wrong is reported once and not descended
        # into. Substituting {} and carrying on would add ".field must be a non-empty
        # string" beneath "is missing field" -- true of the substitute, and one more
        # line for the caller to read that names nothing it did not already know.
        item = errors.try_(lambda raw=raw, field=field: _object(raw, field))
        if item is None:
            continue
        before_keys = len(errors.messages)
        errors.try_(
            lambda item=item, field=field: _keys(item, field, ("field", "observation"))
        )
        if len(errors.messages) != before_keys:
            continue
        evidence.append(
            {
                "field": errors.try_(
                    lambda item=item, field=field: _text(item.get("field"), f"{field}.field"),
                    default="",
                ),
                "observation": errors.try_(
                    lambda item=item, field=field: _text(
                        item.get("observation"), f"{field}.observation"
                    ),
                    default="",
                ),
            }
        )
    return evidence


def _goal_effect(value: Any) -> dict[str, str]:
    effect = _object(value, "change_request.goal_effect")
    _keys(effect, "change_request.goal_effect", ("week", "cycle"))
    return {
        "week": _text(effect.get("week"), "change_request.goal_effect.week"),
        "cycle": _text(effect.get("cycle"), "change_request.goal_effect.cycle"),
    }


def _reason_codes(value: Any) -> list[str]:
    codes = _text_array(value, "change_request.reason_codes", minimum=1)
    for index, code in enumerate(codes):
        _enum(code, f"change_request.reason_codes[{index}]", COACHING_REASON_CODES)
    if len(set(codes)) != len(codes):
        raise ChangeRequestError("change_request.reason_codes must not repeat a code")
    return codes


def _apply_goal(after: dict[str, Any], value: Any) -> None:
    if value is None:
        return
    goal = _object(value, "change_request.goal")
    _keys(goal, "change_request.goal", ("outcome", "measurement_protocol"), _GOAL_OPTIONAL)
    rewritten = {
        "outcome": _text(goal.get("outcome"), "change_request.goal.outcome"),
        "measurement_protocol": _text(
            goal.get("measurement_protocol"), "change_request.goal.measurement_protocol"
        ),
    }
    if goal.get("measurement") is not None:
        rewritten["measurement"] = _measurement(
            goal["measurement"], "change_request.goal.measurement"
        )
    if goal.get("serves") is not None:
        rewritten["serves"] = _serves(goal["serves"], "change_request.goal.serves")
    after["goal"] = rewritten


def _serves(value: Any, field: str) -> list[str]:
    """The long-term goal metrics a cycle serves; an empty list says it serves none."""
    metrics = _text_array(value, field)
    if len(set(metrics)) != len(metrics):
        raise ChangeRequestError(f"{field} must not repeat a metric")
    return metrics


def _apply_cycle(after: dict[str, Any], value: Any) -> None:
    """Merge a partial cycle change onto the current one.

    Partial on purpose: changing the primary adaptation should not require restating the
    stop conditions, and restating them is how they drift.
    """
    if value is None:
        return
    cycle = _object(value, "change_request.cycle")
    _keys(cycle, "change_request.cycle", (), _CYCLE_FIELDS)
    if not cycle:
        raise ChangeRequestError("change_request.cycle must name at least one cycle field")
    current = dict(after.get("cycle") or {})
    for field in ("start", "end"):
        if field in cycle:
            current[field] = _date(cycle[field], f"change_request.cycle.{field}")
    if "primary_adaptation" in cycle:
        current["primary_adaptation"] = _enum(
            cycle["primary_adaptation"], "change_request.cycle.primary_adaptation", ADAPTATIONS
        )
    if "maintenance_adaptation" in cycle:
        maintenance = cycle["maintenance_adaptation"]
        current["maintenance_adaptation"] = (
            None
            if maintenance is None
            else _enum(
                maintenance, "change_request.cycle.maintenance_adaptation", ADAPTATIONS
            )
        )
    for field in ("planned_evidence", "adjust_conditions", "stop_conditions"):
        if field in cycle:
            current[field] = _text_array(
                cycle[field], f"change_request.cycle.{field}", minimum=1
            )
    if "outlook" in cycle:
        current["outlook"] = _outlook(cycle["outlook"], "change_request.cycle.outlook")
    after["cycle"] = current


def _retire_carried_measurement(
    before: dict[str, Any], after: dict[str, Any], request: dict[str, Any]
) -> None:
    """Drop a stored goal.measurement the request's new cycle window has left behind.

    Issue #593. A measurement names one week of the cycle it was declared in. When a
    request moves the cycle window and does not restate ``goal``, the stored one is
    carried over by the copy, and its week now lies outside the cycle: nothing can read
    it (the context reads a comparison only inside its week) and validation refuses the
    plan for holding it. Removing it is reconciliation, not judgment: the preview shows
    the goal's before/after, and validation still warns once the plan is past its first
    week that the new cycle declares no measurement.

    Runs after the sessions are projected, because one of them may still be the
    comparison: a session in the new plan whose ``measures`` names the stored reference
    is the coach scheduling that measurement now. Dropping the definition under it would
    turn the comparison into an ordinary run without a word, so that case is refused
    instead, naming the weeks a restated ``goal.measurement`` may use. A request that
    sends ``goal`` itself is the coach's own statement and is validated as written.
    """
    if request.get("goal") is not None:
        return
    goal = after.get("goal")
    measurement = goal.get("measurement") if isinstance(goal, dict) else None
    if not isinstance(measurement, dict):
        return
    before_cycle, after_cycle = before.get("cycle") or {}, after.get("cycle") or {}
    if all(before_cycle.get(key) == after_cycle.get(key) for key in ("start", "end")):
        return
    try:
        week = dt.date.fromisoformat(str(measurement.get("measurement_week_start")))
        start = dt.date.fromisoformat(str(after_cycle.get("start")))
        end = dt.date.fromisoformat(str(after_cycle.get("end")))
    except ValueError:
        return  # Not a date this can reason about: validation reports it as before.
    if start <= week <= end and (week - start).days % 7 == 0:
        return
    reference = measurement.get("reference_session_id")
    comparison = next(
        (
            session.get("session_id")
            for session in (after.get("week") or {}).get("sessions") or []
            if isinstance(session, dict)
            and reference
            and session.get("measures") == reference
            and start.isoformat() <= str(session.get("scheduled_date")) <= end.isoformat()
        ),
        None,
    )
    if comparison is not None:
        weeks = ", ".join(
            (start + dt.timedelta(days=7 * offset)).isoformat()
            for offset in range(4)
            if start + dt.timedelta(days=7 * offset) <= end
        )
        raise ChangeRequestError(
            f"change_request.goal is required: session {comparison!r} measures "
            f"{reference!r}, but the stored goal.measurement week {week.isoformat()} is "
            f"not one of the new cycle's weeks ({weeks}); send goal with "
            "measurement.measurement_week_start set to the week that session falls in"
        )
    after["goal"] = {key: value for key, value in goal.items() if key != "measurement"}


def _measurement(value: Any, field: str) -> dict[str, Any]:
    """The runnable half of the cycle's protocol (issues #13, #75).

    Three facts and no verdict: which ordinary session this cycle measures against, which
    of its weeks repeats that session, and what to hold constant while reading the two.
    Whether the second reading is better than the first is not in here and is not
    computed anywhere -- it is what the coach answers at the review.
    """
    measurement = _object(value, field)
    _keys(measurement, field, _MEASUREMENT_FIELDS)
    return {
        "reference_session_id": _text(
            measurement.get("reference_session_id"), f"{field}.reference_session_id"
        ),
        "measurement_week_start": _date(
            measurement.get("measurement_week_start"), f"{field}.measurement_week_start"
        ),
        "compare": _text(measurement.get("compare"), f"{field}.compare"),
    }


def _outlook_week(raw: Any, item_field: str) -> dict[str, Any]:
    item = _object(raw, item_field)
    _keys(item, item_field, _OUTLOOK_FIELDS)
    return {
        "week_start": _date(item.get("week_start"), f"{item_field}.week_start"),
        "intent": _text(item.get("intent"), f"{item_field}.intent"),
        "key_sessions": _text_array(
            item.get("key_sessions"), f"{item_field}.key_sessions", minimum=1
        ),
        "relation_to_primary": _text(
            item.get("relation_to_primary"), f"{item_field}.relation_to_primary"
        ),
    }


def _outlook(value: Any, field: str, errors: _Errors | None = None) -> list[dict[str, Any]]:
    """The rest of the cycle as the athlete will see it (issue #61).

    Shape only. The dates are checked for being dates and the strings for being
    non-empty; whether the weeks are the right weeks, and whether their shape is the
    right shape, are checked once by the validator and decided once by the coach.

    Note what an entry cannot hold: no session id, no execution, no prescription. That
    is what keeps an outlined week out of delivery, reconciliation and staleness without
    any of those paths needing to know it exists.

    Sibling weeks are independent request-shape checks, so a malformed outlook names
    every week it can rather than stopping at the first (issues #400, #427).
    """
    own = errors is None
    if errors is None:
        errors = _Errors()
    items = errors.try_(lambda: _array(value, field))
    weeks: list[dict[str, Any]] = []
    if items is not None:
        for index, raw in enumerate(items):
            item_field = f"{field}[{index}]"
            week = errors.try_(
                lambda raw=raw, item_field=item_field: _outlook_week(raw, item_field)
            )
            if week is not None:
                weeks.append(week)
    if own:
        errors.raise_collected()
    return weeks


def _baseline_integer(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ChangeRequestError(f"{field} must be an integer >= 1")
    return value


def _baseline_number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ChangeRequestError(f"{field} must be a number >= 0")
    return value


def _upsert_strength_loads(
    current: list[dict[str, Any]], value: Any
) -> list[dict[str, Any]]:
    """Update or add the movements the request names; every other movement stays.

    Upsert rather than whole-list replacement for the same reason OPERATIONS has no
    "remove": a restated list is how a movement nobody decided to drop goes missing,
    and with it the anchor every future prescription of that lift checks against.
    Matching reuses ``anchoring_baseline`` -- the one resolution of a movement name to
    its baseline entry -- so "bench_press" and a display name reach the same entry
    here exactly as they do everywhere else.

    Within an entry, ``load_kg`` and ``assist_kg`` move as one pair: they are the two
    directions of a single measurement, so naming either replaces both (the absent one
    to null), which is how an assisted lift becomes a loaded one without dragging the
    old assistance along. ``scheme`` and ``display_name`` are kept from the existing
    entry when not restated. There is no removal: forgetting a lift is a local
    `set-baseline` act, never a side effect of updating another one.
    """
    field = "change_request.athlete_baseline.strength_loads"
    entries = value if isinstance(value, list) else None
    if not entries:
        raise ChangeRequestError(f"{field} must be a non-empty array")
    result = [dict(load) for load in current]
    for index, raw in enumerate(entries):
        item_field = f"{field}[{index}]"
        item = _object(raw, item_field)
        _keys(item, item_field, ("exercise",), STRENGTH_LOAD_OPTIONAL_FIELDS + (
            "load_kg", "assist_kg", "scheme",
        ))
        exercise = _text(item.get("exercise"), f"{item_field}.exercise")
        if "load_kg" not in item and "assist_kg" not in item and "scheme" not in item:
            raise ChangeRequestError(
                f"{item_field} must carry load_kg, assist_kg, or scheme -- an exercise "
                "name alone changes nothing"
            )
        load_kg = item.get("load_kg")
        assist_kg = item.get("assist_kg")
        if load_kg is not None:
            load_kg = _baseline_number(load_kg, f"{item_field}.load_kg")
        if assist_kg is not None:
            assist_kg = _baseline_number(assist_kg, f"{item_field}.assist_kg")
        if ("load_kg" in item or "assist_kg" in item) and load_kg is None and assist_kg is None:
            raise ChangeRequestError(
                f"{item_field} must carry a measured load_kg or assist_kg -- clearing "
                "a measurement back to unknown is a local set-baseline act"
            )
        entry = anchoring_baseline(exercise, result)
        if entry is None:
            entry = {name: None for name in STRENGTH_LOAD_FIELDS}
            entry["exercise"] = exercise
            result.append(entry)
        if "load_kg" in item or "assist_kg" in item:
            entry["load_kg"] = load_kg
            entry["assist_kg"] = assist_kg
        if "scheme" in item:
            entry["scheme"] = (
                None
                if item.get("scheme") is None
                else _text(item.get("scheme"), f"{item_field}.scheme")
            )
        if "display_name" in item:
            entry["display_name"] = _text(
                item.get("display_name"), f"{item_field}.display_name"
            )
    return result


def _apply_athlete_baseline(after: dict[str, Any], value: Any) -> None:
    """Merge a partial baseline change onto the current one.

    Partial like ``cycle``, and for the same reason: updating the bench figure should
    not require restating the threshold pace, and restating it is how it drifts. A
    scalar arrives as a measured value, never null -- clearing an anchor back to
    "not known" is a local `set-baseline` act, and refusing null here is what keeps a
    model that pads every field with null from silently wiping anchors it never meant
    to touch. What the new figure should be, and whether the evidence justifies it,
    stays coaching judgment held by `validate_bundle` like every other change.
    """
    if value is None:
        return
    field = "change_request.athlete_baseline"
    baseline = _object(value, field)
    scalar_fields = ATHLETE_BASELINE_INTEGER_FIELDS + ATHLETE_BASELINE_NUMBER_FIELDS
    _keys(baseline, field, (), scalar_fields + ("strength_loads",))
    if not baseline:
        raise ChangeRequestError(f"{field} must name at least one baseline field")
    current = copy.deepcopy(after.get("athlete_baseline") or {})
    for name in scalar_fields:
        current.setdefault(name, None)
    current.setdefault("strength_loads", [])
    for name in ATHLETE_BASELINE_INTEGER_FIELDS:
        if name in baseline:
            current[name] = _baseline_integer(baseline[name], f"{field}.{name}")
    for name in ATHLETE_BASELINE_NUMBER_FIELDS:
        if name in baseline:
            current[name] = _baseline_number(baseline[name], f"{field}.{name}")
    if "strength_loads" in baseline:
        current["strength_loads"] = _upsert_strength_loads(
            current.get("strength_loads") or [], baseline["strength_loads"]
        )
    after["athlete_baseline"] = current


def _apply_week(after: dict[str, Any], value: Any) -> None:
    if value is None:
        return
    week = _object(value, "change_request.week")
    _keys(week, "change_request.week", (), _WEEK_FIELDS)
    if not week:
        raise ChangeRequestError("change_request.week must name at least one week field")
    if "start" in week:
        after["week"]["start"] = _date(week["start"], "change_request.week.start")
    if "intent" in week:
        after["week"]["intent"] = _text(week["intent"], "change_request.week.intent")


def _roll_past_sessions(
    before: dict[str, Any], after: dict[str, Any], records: list[dict[str, str]]
) -> list[dict[str, Any]]:
    """Let the week the plan holds move on, leaving the days it passed behind.

    The plan holds exactly one week, so a start that moves forward is the ordinary
    weekly review. Work still ahead of the athlete moves with it -- that is a ``move``,
    and it is theirs to do on its new day. What cannot move is a day that already
    happened: rescheduling a session the athlete already did would report last week's
    training as next week's plan. Those sessions belong to the commit chain from here on,
    which is where ``store.cycle_sessions`` reads a cycle's whole record back from, and
    carrying them instead would leave each one outside the week it claims to be in, with
    no operation able to fix it.

    So this runs after the operations, never instead of them: whatever the request moved
    into the new week stays, and only what the new week has already passed is left
    behind. It leaves in whatever state it was last written with, including a delivered
    workout's id -- the athlete did that day, and nothing about it is withdrawn from
    their calendar.

    What leaves is returned rather than simply dropped, because the reason there is no
    ``remove`` operation applies to a roll exactly as it applies inside a week: a session
    that disappears without the athlete being told is training their week lost that
    nobody decided to lose. The caller puts these in the preview and in the event's own
    narrative, so the roll is named in the record instead of being read off a shrunken
    total.

    A session this same request operated on may not leave this way. The request said what
    should happen to it and the roll would then overrule that silently -- so it is
    refused, with both dates in the message, and the coach either moves it into the new
    week or leaves it to the week it belongs to.
    """
    previous = (before.get("week") or {}).get("start")
    start = (after.get("week") or {}).get("start")
    if not isinstance(previous, str) or not isinstance(start, str) or start <= previous:
        return []
    carried: list[dict[str, Any]] = []
    rolled: list[dict[str, Any]] = []
    for session in after["week"].get("sessions") or []:
        if not isinstance(session, dict) or str(session.get("scheduled_date", "")) >= start:
            carried.append(session)
            continue
        rolled.append(session)
    touched = {record["session_id"] for record in records}
    for session in rolled:
        session_id = str(session.get("session_id"))
        if session_id in touched:
            raise ChangeRequestError(
                f"change_request operates on {session_id}, dated "
                f"{session.get('scheduled_date')}, which the week starting {start} has "
                "already passed; move it into the new week or leave it to the week it is in"
            )
    after["week"]["sessions"] = carried
    return rolled


# --------------------------------------------------------------------------------------
# The session operations
# --------------------------------------------------------------------------------------


def _fallback(value: Any, field: str) -> dict[str, str]:
    fallback = _object(value, field)
    _keys(fallback, field, _FALLBACK_FIELDS)
    return {
        "action": _enum(fallback.get("action"), f"{field}.action", _FALLBACK_ACTIONS),
        "description": _text(fallback.get("description"), f"{field}.description"),
    }


def _label(op: dict[str, Any], sport: str, field: str) -> str | None:
    """The label a request sends, checked against the session's sport; None when absent.

    Optional: a session without one is titled with its sport's own word. A sent one has to
    be a key of that sport, and a sport with no labels carries none. Null is the same as
    leaving it out.
    """
    labels = SESSION_LABELS.get(sport)
    value = op.get("label")
    if value is None:
        return None
    if labels is None:
        raise ChangeRequestError(
            f"{field}.label is only for a running or strength session; a {sport} "
            "session carries none"
        )
    if value not in labels:
        raise ChangeRequestError(
            f"{field}.label must be one of {', '.join(labels)} for a {sport} session"
        )
    return str(value)


def _new_session_id(sport: str, scheduled_date: str, taken: set[str]) -> str:
    """A stable id for a session the coach just added.

    Derived from what the session *is* rather than from a counter or a clock, so preparing
    and applying the same request twice name the same session both times.
    """
    candidate = f"{sport}-{scheduled_date}"
    suffix = 1
    while candidate in taken:
        suffix += 1
        candidate = f"{sport}-{scheduled_date}-{suffix}"
    return candidate


def _added_session(
    op: dict[str, Any], field: str, taken: set[str], language: str
) -> dict[str, Any]:
    sport = _enum(op.get("sport"), f"{field}.sport", SPORTS)
    scheduled_date = _date(op.get("scheduled_date"), f"{field}.scheduled_date")
    cost = _enum(op.get("cost"), f"{field}.cost", COSTS)
    session: dict[str, Any] = {
        "session_id": _new_session_id(sport, scheduled_date, taken),
        "sport": sport,
        "scheduled_date": scheduled_date,
        "time_window": (
            None
            if op.get("time_window") is None
            else _text(op.get("time_window"), f"{field}.time_window")
        ),
        "purpose": _text(op.get("purpose"), f"{field}.purpose"),
        "adaptation": _enum(op.get("adaptation"), f"{field}.adaptation", ADAPTATIONS),
        "body_stress": _enum(op.get("body_stress"), f"{field}.body_stress", BODY_STRESS),
        "cost": cost,
        "priority": _enum(op.get("priority"), f"{field}.priority", PRIORITIES),
        "planned_minutes": _minutes(op.get("planned_minutes"), f"{field}.planned_minutes"),
        "hard": cost == "hard",
        "plan": _object(op.get("plan"), f"{field}.plan"),
        "fallback": _fallback(op.get("fallback"), f"{field}.fallback"),
        "execution": {
            "publish_supported": False,
            "external_id": None,
            "delivery_state": "not_published",
        },
        "match_status": "planned",
    }
    if op.get("measures") is not None:
        session["measures"] = _text(op["measures"], f"{field}.measures")
    label = _label(op, sport, field)
    if label is not None:
        session["label"] = label
    _coach_note(session, op, field)
    # Rendered, never taken from the request: two sessions with the same plan read the
    # same way, and validation refuses any other value.
    session["prescription"] = render_prescription(session["plan"], language)
    return session


def _coach_note(session: dict[str, Any], op: dict[str, Any], field: str) -> None:
    """Set, clear or leave alone the sentence the coach wants beside this session.

    One helper for all five operations, because the field means the same thing on every
    one of them: absent leaves whatever the session held, a string replaces it, and null
    removes it. That last case is why the field is nullable at all -- a note explaining a
    deliberate cutback outlives its reason, and the coach has to be able to take it off
    without rewriting the session to do it.
    """
    if "coach_note" not in op:
        return
    if op["coach_note"] is None:
        session.pop("coach_note", None)
    else:
        session["coach_note"] = _text(op["coach_note"], f"{field}.coach_note")


def _keep(session: dict[str, Any], op: dict[str, Any], field: str) -> None:
    """Reword a session's purpose while claiming no other change.

    ``keep`` is otherwise a no-op by construction -- the session is found and left alone
    -- so this is the one place the sentence saying why a session exists can move without
    also moving the schedule, the structure, or match_status: everything about training
    stays kept, only the description of it changes.
    """
    if "purpose" in op:
        session["purpose"] = _text(op["purpose"], f"{field}.purpose")
    _coach_note(session, op, field)


def _move(session: dict[str, Any], op: dict[str, Any], field: str) -> None:
    session["scheduled_date"] = _date(op.get("scheduled_date"), f"{field}.scheduled_date")
    if "time_window" in op:
        session["time_window"] = (
            None
            if op["time_window"] is None
            else _text(op["time_window"], f"{field}.time_window")
        )
    _coach_note(session, op, field)
    session["match_status"] = "moved"


def _reduce(session: dict[str, Any], op: dict[str, Any], field: str) -> None:
    minutes = _minutes(op.get("planned_minutes"), f"{field}.planned_minutes")
    current = session.get("planned_minutes")
    if isinstance(current, int) and not isinstance(current, bool) and minutes >= current:
        raise ChangeRequestError(
            f"{field} reduces {session['session_id']} to {minutes} minutes, which is not "
            f"below its current {current}; use replace to prescribe something different"
        )
    session["planned_minutes"] = minutes
    if "purpose" in op:
        session["purpose"] = _text(op["purpose"], f"{field}.purpose")
    # Assigned whole, so a restated plan leaves nothing of the one it replaced behind
    # (archived issue #100). A reduce that restates nothing is lowering the duration of work whose
    # structure did not change: the plan stays, and so does the sentence rendered from it,
    # which is the same sentence because the same plan renders it.
    if "plan" in op:
        session["plan"] = _object(op["plan"], f"{field}.plan")
    # Kept unless restated: lowering how much a session holds does not change what kind of
    # session it is.
    label = _label(op, str(session.get("sport")), field)
    if label is not None:
        session["label"] = label
    _coach_note(session, op, field)


def _replace(session: dict[str, Any], op: dict[str, Any], field: str) -> None:
    sport = (
        _enum(op["sport"], f"{field}.sport", SPORTS) if "sport" in op else session.get("sport")
    )
    session["sport"] = sport
    session["purpose"] = _text(op.get("purpose"), f"{field}.purpose")
    # Re-decided with the rest of what the session is, so a replace that sends none is
    # titled with its sport's word rather than carrying the kind it used to be.
    label = _label(op, sport, field)
    if label is None:
        session.pop("label", None)
    else:
        session["label"] = label
    session["adaptation"] = _enum(op.get("adaptation"), f"{field}.adaptation", ADAPTATIONS)
    session["cost"] = _enum(op.get("cost"), f"{field}.cost", COSTS)
    session["planned_minutes"] = _minutes(
        op.get("planned_minutes"), f"{field}.planned_minutes"
    )
    # Required, and assigned whole. A replace re-decides what the session executes, so
    # nothing structural survives from the session it replaced -- the case archived issue #100 had
    # to pop field by field, and which the sport moving no longer changes.
    session["plan"] = _object(op.get("plan"), f"{field}.plan")
    if "measures" in op:
        # Null clears it: a replace that rewrites the session out of the measurement's
        # specification should be able to say it is no longer the comparison, rather than
        # leaving a link to a reference it no longer repeats.
        if op["measures"] is None:
            session.pop("measures", None)
        else:
            session["measures"] = _text(op["measures"], f"{field}.measures")
    if "scheduled_date" in op:
        session["scheduled_date"] = _date(op["scheduled_date"], f"{field}.scheduled_date")
    if "body_stress" in op:
        session["body_stress"] = _enum(
            op["body_stress"], f"{field}.body_stress", BODY_STRESS
        )
    if "priority" in op:
        session["priority"] = _enum(op["priority"], f"{field}.priority", PRIORITIES)
    if "time_window" in op:
        session["time_window"] = (
            None
            if op["time_window"] is None
            else _text(op["time_window"], f"{field}.time_window")
        )
    if "fallback" in op:
        session["fallback"] = _fallback(op["fallback"], f"{field}.fallback")
    # Kept unless restated, like time_window, body_stress and priority above -- and null
    # is how a replace says the sentence no longer applies to what this session now is.
    _coach_note(session, op, field)
    session["match_status"] = "replaced"


def _reset_stale_delivery(before: dict[str, Any] | None, session: dict[str, Any]) -> None:
    """Withdraw a delivery observation the change just invalidated.

    A session already accepted by Intervals whose executable content moves no longer
    describes what was delivered. Validation demands that the observation be reset rather
    than carried forward, and doing it here is what keeps that from being one more thing
    the model has to remember.

    Resetting the observation does not remove the event: Intervals still shows the athlete
    the workout they were previously told to follow, on its original date, until something
    replaces or withdraws it (archived issue #113). So the id it was delivered under is kept here
    rather than dropped -- a plan that says nothing about an event it created cannot say
    the calendar matches.
    """
    if before is None or (before.get("execution") or {}).get("delivery_state") != "intervals_accepted":
        return
    if delivery_session_content(before) == delivery_session_content(session):
        return
    session["execution"] = {
        **session.get("execution", {}),
        "external_id": None,
        "delivery_state": "not_published",
        "superseded_external_id": (before.get("execution") or {}).get("external_id"),
    }


def _check_fields(value, field, required, optional, checks, errors):
    """Check present sibling fields independently; never descend into a bad container."""
    obj = errors.try_(lambda: _object(value, field))
    if obj is None:
        return
    errors.try_(lambda: _keys(obj, field, required, optional))
    for name, check in checks.items():
        if name in obj:
            errors.try_(lambda name=name, check=check: check(obj[name], f"{field}.{name}"))


def _nullable_text(value, field):
    return None if value is None else _text(value, field)


def _check_direction_fields(request, errors):
    """Request-only fields; stored-week refusal stays in the projection below."""
    specs = {
        "goal": (("outcome", "measurement_protocol"), _GOAL_OPTIONAL, {
            "outcome": _text, "measurement_protocol": _text,
            "measurement": lambda v, f: None if v is None else _measurement(v, f),
            "serves": lambda v, f: None if v is None else _serves(v, f),
        }),
        "week": ((), _WEEK_FIELDS, {"start": _date, "intent": _text}),
        "cycle": ((), _CYCLE_FIELDS, {
            "start": _date, "end": _date,
            "primary_adaptation": lambda v, f: _enum(v, f, ADAPTATIONS),
            "maintenance_adaptation": lambda v, f: None if v is None else _enum(v, f, ADAPTATIONS),
            **{name: lambda v, f: _text_array(v, f, minimum=1)
               for name in ("planned_evidence", "adjust_conditions", "stop_conditions")},
            "outlook": _outlook,
        }),
    }
    for name, (required, optional, checks) in specs.items():
        if request.get(name) is not None:
            _check_fields(request[name], f"change_request.{name}", required, optional, checks, errors)
            if name in {"week", "cycle"} and request[name] == {}:
                errors.messages.append(f"change_request.{name} must name at least one {name} field")


def _check_session_shapes(value: Any, errors: _Errors) -> None:
    """Every structurally decidable problem in the sessions list, in one pass.

    Shape only: is it a list, is each item an object, is its operation one of the five,
    does it carry that operation's own fields. Nothing here reads the current week, so
    nothing here can be answered "it depends what is stored" -- which is exactly why
    these are the ones worth collecting.

    The operation enum is a hard gate per item. ``_OPERATION_FIELDS[operation]`` is a
    bare index whose safety is that ``_enum`` refused first, so an item whose operation
    is wrong is reported once and skipped rather than descended into.
    """
    operations = errors.try_(lambda: _array(value, "change_request.sessions"))
    if operations is None:
        return
    for index, raw in enumerate(operations):
        field = f"change_request.sessions[{index}]"
        op = errors.try_(lambda raw=raw, field=field: _object(raw, field))
        if op is None:
            continue
        operation = errors.try_(
            lambda op=op, field=field: _enum(
                op.get("operation"), f"{field}.operation", set(OPERATIONS)
            )
        )
        if operation is None:
            continue
        required, optional = _OPERATION_FIELDS[operation]
        checks = {
            "session_id": _text, "purpose": _text, "scheduled_date": _date,
            "planned_minutes": _minutes, "plan": _object, "fallback": _fallback,
            "time_window": _nullable_text, "coach_note": _nullable_text,
            "measures": _nullable_text,
            **{name: (lambda v, f, allowed=allowed: _enum(v, f, allowed))
               for name, allowed in (("sport", SPORTS), ("adaptation", ADAPTATIONS),
                   ("body_stress", BODY_STRESS), ("cost", COSTS), ("priority", PRIORITIES))},
        }
        _check_fields(op, field, ("operation", *required), optional,
                      {name: check for name, check in checks.items()
                       if name in (*required, *optional)}, errors)
        # A sent label is checked against the sport here when the request names it; a
        # replace that does not is checked against the stored session when applied.
        sport = op.get("sport")
        if operation in {"add", "replace"} and isinstance(sport, str) and sport in SPORTS:
            errors.try_(lambda op=op, field=field: _label(op, op["sport"], field))


def _apply_sessions(
    before: dict[str, Any],
    after: dict[str, Any],
    value: Any,
    language: str,
) -> list[dict[str, str]]:
    operations = _array(value, "change_request.sessions")
    sessions = after["week"]["sessions"]
    before_by_id = _sessions_by_id(before)
    records: list[dict[str, str]] = []
    touched: set[str] = set()

    for index, raw in enumerate(operations):
        field = f"change_request.sessions[{index}]"
        op = _object(raw, field)
        operation = _enum(op.get("operation"), f"{field}.operation", set(OPERATIONS))
        required, optional = _OPERATION_FIELDS[operation]
        _keys(op, field, ("operation", *required), optional)

        if operation == "add":
            taken = {str(item.get("session_id")) for item in sessions if isinstance(item, dict)}
            session = _added_session(op, field, taken, language)
            _insert_in_date_order(sessions, session)
        else:
            session_id = _text(op.get("session_id"), f"{field}.session_id")
            session = next(
                (
                    item
                    for item in sessions
                    if isinstance(item, dict) and item.get("session_id") == session_id
                ),
                None,
            )
            if session is None:
                raise ChangeRequestError(
                    f"{field} names {session_id}, which is not a session in the current week"
                )
            if operation == "keep":
                _keep(session, op, field)
            elif operation == "move":
                _move(session, op, field)
            elif operation == "reduce":
                _reduce(session, op, field)
            elif operation == "replace":
                _replace(session, op, field)

        session_id = str(session["session_id"])
        if session_id in touched:
            raise ChangeRequestError(
                f"{field} changes {session_id} again; give each session one operation"
            )
        touched.add(session_id)

        if operation == "reduce" and session.get("plan", {}).get("kind") == "time_axis":
            # A time axis *is* the duration, so lowering planned_minutes without saying
            # what the axis now holds leaves the structure stale -- and the stale one is
            # still what delivery would send to the watch. A movement list and an
            # unstructured session carry no duration to contradict, so neither is asked
            # for a plan it did not change. Moving a session to another day changes
            # nothing it executes, and add and replace already require their plan.
            if "plan" not in op:
                raise ChangeRequestError(
                    f"{field} shortens {session_id}, whose plan lays work out along time, "
                    "so it needs the plan that now matches it"
                )
        # A bare keep changes nothing, so it is the one operation that may skip
        # bookkeeping entirely -- unless it reworded purpose or moved the coach note, both
        # of which are delivered content (delivery_content.delivery_session_content) and
        # so still have to be checked against an already-delivered observation exactly
        # like any other operation.
        if operation != "keep" or "purpose" in op or "coach_note" in op:
            _bookkeeping(
                session,
                before_by_id.get(session_id),
                # The flag is derived from the session, so every operation that hands a
                # session new content re-derives it -- including reduce, which the check
                # above requires to bring a matching plan, and move, which executes the
                # same thing on another day but is also how a plan stored under an older
                # rule has its flag brought back in line with the session. A keep that
                # reworded purpose needs no recompute: purpose decides nothing about
                # whether a session publishes.
                recompute_publish=operation in {"add", "replace", "reduce", "move"},
                language=language,
            )
        records.append({"operation": operation, "session_id": session_id})
    return records


def publish_supported(session: dict[str, Any]) -> bool:
    """Whether delivery has something it could actually send for this session.

    Sport decides *how* a session is delivered, and both ways are implemented: a running
    session is written as the workout its time_axis plan describes, and every other sport
    as a calendar entry whose title is composed from its label or its sport, so every one
    has something to send. Rest is the exception, and the reason is the same rule: it has
    no title (``session_title``), because an empty day is the rest day. Reading this flag
    as "a run along a time axis" described only the first way, so every strength session a
    writer touched came out unpublishable and the delivery boundary then refused a sport
    the product had already been putting on the athlete's calendar.
    """
    if session.get("sport") == "running":
        plan = session.get("plan")
        return isinstance(plan, dict) and plan.get("kind") == "time_axis"
    return session_title(session) is not None


# plan_init imports the underscored name.
_publish_supported = publish_supported


def _bookkeeping(
    session: dict[str, Any],
    before: dict[str, Any] | None,
    *,
    recompute_publish: bool,
    language: str,
) -> None:
    """Derive what a session's own content already decides, then fix delivery state."""
    session["hard"] = session.get("cost") == "hard"
    # The sentence is a rendering of the plan, so it is re-derived after every operation
    # rather than carried: no operation may leave a session describing itself as what it
    # used to be.
    session["prescription"] = render_prescription(session.get("plan"), language)
    if recompute_publish:
        # Whether the product can publish a session is a fact about what delivery could
        # send for it, not a flag anybody gets to assert.
        session["execution"]["publish_supported"] = publish_supported(session)
    _reset_stale_delivery(before, session)


def _insert_in_date_order(sessions: list[Any], session: dict[str, Any]) -> None:
    date = session["scheduled_date"]
    for index, existing in enumerate(sessions):
        if isinstance(existing, dict) and str(existing.get("scheduled_date", "")) > date:
            sessions.insert(index, session)
            return
    sessions.append(session)


# --------------------------------------------------------------------------------------
# What changed, said in exact values
# --------------------------------------------------------------------------------------


def _session_line(session: dict[str, Any]) -> str:
    parts = [session.get("session_id"), session.get("scheduled_date"), session.get("sport")]
    minutes = session.get("planned_minutes")
    if isinstance(minutes, int) and not isinstance(minutes, bool):
        parts.append(f"{minutes}min")
    parts.append(session.get("cost"))
    line = " ".join(str(part) for part in parts if part)
    prescription = session.get("prescription")
    if isinstance(prescription, str) and prescription.strip():
        return f"{line}: {prescription.strip()}"
    return line


def _cycle_line(plan: dict[str, Any]) -> str:
    cycle = plan.get("cycle") or {}
    return (
        f"cycle: {cycle.get('primary_adaptation')} "
        f"{cycle.get('start')}..{cycle.get('end')}"
    )


def _week_line(plan: dict[str, Any]) -> str:
    week = plan.get("week") or {}
    return f"week from {week.get('start')}: {week.get('intent')}"


def _week_header(plan: dict[str, Any]) -> dict[str, Any]:
    week = plan.get("week") or {}
    return {field: week.get(field) for field in _WEEK_FIELDS}


def _strength_load_phrase(load: dict[str, Any] | None) -> str:
    if load is None:
        return "not set"
    parts: list[str] = []
    if load.get("load_kg") is not None:
        parts.append(f"{load['load_kg']}kg")
    if load.get("assist_kg") is not None:
        parts.append(f"assist {load['assist_kg']}kg")
    if load.get("scheme"):
        parts.append(str(load["scheme"]))
    return " ".join(parts) if parts else "no figure"


def _baseline_lines(
    before_baseline: dict[str, Any], after_baseline: dict[str, Any]
) -> tuple[str, str]:
    """Both sides of a baseline change, changed fields only.

    The whole baseline would bury the one anchor that moved under six that did not;
    the narrative exists so the athlete can see exactly what the coach re-measured.
    """
    before_parts: list[str] = []
    after_parts: list[str] = []
    scalar_fields = ATHLETE_BASELINE_INTEGER_FIELDS + ATHLETE_BASELINE_NUMBER_FIELDS
    for name in scalar_fields:
        if before_baseline.get(name) != after_baseline.get(name):
            before_parts.append(f"{name}: {before_baseline.get(name)}")
            after_parts.append(f"{name}: {after_baseline.get(name)}")
    before_loads = [
        load for load in before_baseline.get("strength_loads") or [] if isinstance(load, dict)
    ]
    for load in after_baseline.get("strength_loads") or []:
        if not isinstance(load, dict):
            continue
        previous = anchoring_baseline(load.get("exercise"), before_loads)
        if previous != load:
            name = load.get("display_name") or load.get("exercise")
            before_parts.append(f"{name}: {_strength_load_phrase(previous)}")
            after_parts.append(f"{name}: {_strength_load_phrase(load)}")
    return (
        f"baseline {' | '.join(before_parts)}",
        f"baseline {' | '.join(after_parts)}",
    )


def _change_narrative(
    before: dict[str, Any],
    after: dict[str, Any],
    changed_ids: list[str],
    rolled_out: list[dict[str, Any]],
) -> tuple[str, str]:
    """The two sides of the change, in the plan's own values.

    Derived rather than asked for: a coach describing their own edit from memory is
    exactly the reconstruction the athlete should not have to trust.
    """
    before_by_id, after_by_id = _sessions_by_id(before), _sessions_by_id(after)
    before_parts: list[str] = []
    after_parts: list[str] = []
    if before.get("goal") != after.get("goal"):
        before_parts.append(f"goal: {(before.get('goal') or {}).get('outcome')}")
        after_parts.append(f"goal: {(after.get('goal') or {}).get('outcome')}")
    if before.get("cycle") != after.get("cycle"):
        before_parts.append(_cycle_line(before))
        after_parts.append(_cycle_line(after))
    if before.get("athlete_baseline") != after.get("athlete_baseline"):
        baseline_before, baseline_after = _baseline_lines(
            before.get("athlete_baseline") or {}, after.get("athlete_baseline") or {}
        )
        before_parts.append(baseline_before)
        after_parts.append(baseline_after)
    if _week_header(before) != _week_header(after):
        before_parts.append(_week_line(before))
        after_parts.append(_week_line(after))
    for session_id in changed_ids:
        before_session = before_by_id.get(session_id)
        before_parts.append(
            _session_line(before_session) if before_session else f"{session_id}: not in the week"
        )
        after_parts.append(_session_line(after_by_id[session_id]))
    # A rolled-out session is in `before` and in no `changed_ids`, because that list can
    # only name what `after` still holds. Left out, the event would describe a week
    # rolling forward as though nothing had left it.
    for session in rolled_out:
        before_parts.append(_session_line(session))
        after_parts.append(f"{session.get('session_id')}: rolled out of the week")
    if not before_parts:
        unchanged = f"{before.get('plan_id')} v{before.get('version')} unchanged"
        return unchanged, unchanged
    return " | ".join(before_parts), " | ".join(after_parts)


def _session_view(session: dict[str, Any] | None) -> dict[str, Any] | None:
    if session is None:
        return None
    plan = session.get("plan") if isinstance(session.get("plan"), dict) else {}
    return {
        # `prescription` is already in _PREVIEW_SESSION_FIELDS, and it is the rendering of
        # the very plan below -- every movement, set, rep and load the athlete is about to
        # adopt. archived issue #100 had to put the structured list beside the sentence because the
        # two were authored separately and could disagree; here one generates the other, so
        # what is confirmed is the record and not a paraphrase of it.
        **{field: session.get(field) for field in _PREVIEW_SESSION_FIELDS},
        "plan_kind": plan.get("kind"),
        # The title the calendar entry would carry, composed the way delivery composes
        # it and in the language of the prescription beside it; null for rest, which
        # does not deliver.
        "workout_name": session_title(
            session, language_of(session.get("plan"), session.get("prescription"))
        ),
        "delivery_state": (session.get("execution") or {}).get("delivery_state"),
    }


def _rolled_out_view(session: dict[str, Any]) -> dict[str, Any]:
    """A retiring session, plus the one obligation that cannot follow it out of the week.

    ``superseded_external_id`` names an Intervals event the plan stopped describing and
    nobody removed. Withdrawal is how it goes, and withdrawal reads the current week --
    so once the week rolls past this session, the athlete has no way left to name that
    event. For the day it was delivered for, that is the product's own rule rather than a
    loss: a past day's record is never removed. For a week the roll skips over, it is the
    last moment the event can still be taken off the calendar.

    Either way it is said here, in the preview the athlete confirms, instead of being
    discovered later as an entry nothing explains.
    """
    execution = session.get("execution") if isinstance(session.get("execution"), dict) else {}
    return {
        **(_session_view(session) or {}),
        "unwithdrawn_external_id": execution.get("superseded_external_id"),
    }


def _changed_fields(before: dict[str, Any] | None, after: dict[str, Any]) -> list[str]:
    if before is None:
        return []
    return sorted(
        field
        for field in set(before) | set(after)
        if _canonical(before.get(field)) != _canonical(after.get(field))
    )


def _weekly_minutes(plan: dict[str, Any]) -> int | None:
    values = [
        session.get("planned_minutes") for session in ((plan.get("week") or {}).get("sessions") or [])
        if isinstance(session, dict)
    ]
    if any(isinstance(value, bool) or not isinstance(value, int) for value in values):
        return None
    return sum(values)


def _hard_count(plan: dict[str, Any]) -> int:
    return sum(
        session.get("hard") is True
        for session in ((plan.get("week") or {}).get("sessions") or [])
        if isinstance(session, dict)
    )


def _preview(
    before: dict[str, Any],
    after: dict[str, Any],
    records: list[dict[str, str]],
    rolled_out: list[dict[str, Any]],
    *,
    material_change: bool,
) -> dict[str, Any]:
    """The before/after an athlete confirms: values, not field names.

    Every number here is copied out of the two PlanStates the server itself just built, so
    confirming the preview and confirming the change are the same act.
    """
    before_by_id, after_by_id = _sessions_by_id(before), _sessions_by_id(after)
    return {
        "material_change": material_change,
        "base_version": before.get("version"),
        "resulting_version": after.get("version"),
        "goal": (
            None
            if before.get("goal") == after.get("goal")
            else {"before": before.get("goal"), "after": after.get("goal")}
        ),
        "cycle": (
            None
            if before.get("cycle") == after.get("cycle")
            else {"before": before.get("cycle"), "after": after.get("cycle")}
        ),
        "athlete_baseline": (
            None
            if before.get("athlete_baseline") == after.get("athlete_baseline")
            else {
                "before": before.get("athlete_baseline"),
                "after": after.get("athlete_baseline"),
            }
        ),
        "week": (
            None
            if _week_header(before) == _week_header(after)
            else {"before": _week_header(before), "after": _week_header(after)}
        ),
        "sessions": [
            {
                "operation": record["operation"],
                "session_id": record["session_id"],
                "changed_fields": _changed_fields(
                    before_by_id.get(record["session_id"]), after_by_id[record["session_id"]]
                ),
                "before": _session_view(before_by_id.get(record["session_id"])),
                "after": _session_view(after_by_id[record["session_id"]]),
            }
            for record in records
        ],
        # The sessions the week moved past. They are not an operation and never appear in
        # `sessions` above, so without this the only trace of a whole week retiring is
        # `weekly_planned_minutes` falling -- a total the athlete would have to infer a
        # roll from. Their last written state travels with them, including what was
        # delivered, because that is what is being handed to history.
        "rolled_out": [_rolled_out_view(session) for session in rolled_out],
        "weekly_planned_minutes": {
            "before": _weekly_minutes(before),
            "after": _weekly_minutes(after),
        },
        "hard_sessions": {"before": _hard_count(before), "after": _hard_count(after)},
    }


# --------------------------------------------------------------------------------------
# The DecisionEvent
# --------------------------------------------------------------------------------------


def _derive_mode(
    before: dict[str, Any], after: dict[str, Any], *, decision_scope: str | None,
) -> str:
    """Declared scope is authoritative; omission preserves the old client contract.

    New clients declare intent, so a cycle reassessment can atomically change its week
    while an explicit week decision cannot rewrite its cycle, even a new window.

    Clients holding the previous catalogue can omit scope. Only that compatibility
    path retains the conservative diff rule: moving the window is a cycle decision;
    otherwise moving the week is a week decision, and a cycle/goal-only change is a
    cycle decision. Omission therefore does not unlock the cycle+week operation.
    """
    # Only review_week and review_cycle. plan_cycle, plan_week and revisit_today
    # remain in the DecisionEvent enum for stored history and are never derived
    # here (issue #315).
    if decision_scope is not None:
        return DECISION_SCOPE_MODES[decision_scope]
    before_cycle = before.get("cycle") or {}
    after_cycle = after.get("cycle") or {}
    if any(before_cycle.get(field) != after_cycle.get(field) for field in ("start", "end")):
        return "review_cycle"
    if before.get("week") != after.get("week"):
        return "review_week"
    if before.get("goal") != after.get("goal") or before_cycle != after_cycle:
        return "review_cycle"
    return "review_week"


def _session_assessments(
    value: Any, before: dict[str, Any], context: dict[str, Any]
) -> list[dict[str, Any]]:
    """Bind the coach's judgment to a prescribed session and the observed day."""
    field = "change_request.session_assessments"
    items = _array(value, field)
    sessions = session_assessment_facts(before, context)
    held = {
        (row["cycle_start"], row["session_id"], row["date"]): row
        for row in context.get("session_assessments") or []
    }
    seen = set()
    changes = []
    for index, raw in enumerate(items):
        path = f"{field}[{index}]"
        item = _object(raw, path)
        _keys(item, path, _SESSION_ASSESSMENT_FIELDS)
        sid = _text(item["session_id"], f"{path}.session_id")
        date = _date(item["date"], f"{path}.date")
        session = sessions.get((sid, date))
        if session is None:
            raise ChangeRequestError(f"{path} must name a prescribed training session on or before the evidence date")
        if (sid, date) in seen:
            raise ChangeRequestError(f"{path} repeats a session assessment")
        seen.add((sid, date))
        outcome = _enum(item["outcome"], f"{path}.outcome", SESSION_ASSESSMENT_OUTCOMES)
        basis = _text(item["basis"], f"{path}.basis")
        if len(basis) > 400:
            raise ChangeRequestError(f"{path}.basis must be at most 400 characters")
        record = {
            **session,
            "outcome": outcome,
            "basis": basis,
        }
        previous = held.get((record["cycle_start"], sid, date), {})
        if record != {key: previous.get(key) for key in record}:
            changes.append(record)
    return changes


def _decision_event(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    request: dict[str, Any],
    coaching: dict[str, Any],
    context: dict[str, Any],
    changed_ids: list[str],
    rolled_out: list[dict[str, Any]],
    material_change: bool,
    issued_at: dt.datetime,
) -> dict[str, Any]:
    """Build the event this projection represents. Every mechanical field is derived.

    Scope controls mode; validation holds the goal and cycle fixed for week scope.
    The request is part of event identity, binding declared intent to confirmation.
    """
    reason_codes = list(coaching["reason_codes"])
    if not material_change and "plan_kept_no_material_change" not in reason_codes:
        reason_codes.append("plan_kept_no_material_change")

    inputs_used = [f"plan_state:{before['plan_id']}@v{before['version']}"]
    context_id = context.get("context_id")
    if isinstance(context_id, str) and context_id.strip():
        inputs_used.append(f"coach_context:{context_id}")
    inputs_used.append("coach_change_request")

    context_unknowns = context.get("unknowns")
    unknowns = sorted(
        set(coaching["unknowns"])
        | {item for item in (context_unknowns or []) if isinstance(item, str)}
    )
    change_before, change_after = _change_narrative(before, after, changed_ids, rolled_out)
    identity = canonical_hash(
        {
            "plan_id": before["plan_id"],
            "base_version": before["version"],
            "change_request": request,
            "issued_at": _utc_iso(issued_at),
        }
    )
    return {
        "schema_version": DECISION_EVENT_SCHEMA_VERSION,
        "event_id": f"decision-{identity[:24]}",
        "mode": _derive_mode(before, after, decision_scope=coaching["decision_scope"]),
        "plan_id": before["plan_id"],
        "plan_version_before": before["version"],
        "plan_version_after": after["version"],
        "action": "adjust" if material_change else "keep",
        "session_id": changed_ids[0] if len(changed_ids) == 1 else None,
        "inputs_used": inputs_used,
        "evidence": coaching["evidence"],
        "unknowns": unknowns,
        "reason_codes": reason_codes,
        "change": {
            "before": change_before,
            "after": change_after,
            "summary": coaching["summary"],
        },
        "goal_effect": coaching["goal_effect"],
        "next_review_condition": coaching["next_review_condition"],
        "created_at": _utc_iso(issued_at),
        **({"session_assessments": coaching["session_assessments"]}
           if coaching["session_assessments"] else {}),
    }


# --------------------------------------------------------------------------------------
# The projection
# --------------------------------------------------------------------------------------


def project_change_request(
    before: dict[str, Any],
    change_request: Any,
    *,
    context: dict[str, Any],
    issued_at: dt.datetime,
    language: str = DEFAULT_LANGUAGE,
) -> dict[str, Any]:
    """Turn one coaching change request into a candidate PlanState and DecisionEvent.

    Pure and total: the same current plan, request, instant and language always produce
    the same two artifacts, byte for byte, which is what lets a confirmation bind them
    without either being stored or round-tripped through the agent.

    ``language`` reaches only the sessions this request actually touches. A session the
    change leaves alone keeps the sentence it was written with, so an athlete who switches
    language does not silently rewrite the week they are already training -- their next
    change is written the new way, and the week converges as it is edited.
    """
    # The one unguarded gate: nothing below is decidable about a body that is not an
    # object, so this raises on its own exactly as it always has.
    request = _object(change_request, "change_request")
    if "session_assessments" in request and request.keys() <= {"decision_scope", "session_assessments"}:
        request = {
            "summary": "Assess execution against the prescribed training goal",
            "reason_codes": ["plan_kept_no_material_change"],
            "evidence": [{"field": "session_assessments", "observation": "Reviewed the prescription and actual evidence"}],
            "goal_effect": {"week": "Prescription retained", "cycle": "Direction retained"},
            "next_review_condition": "Reassess when new training evidence changes this reading",
            **request,
        }

    request = _prefill_strength_minutes(request, before, strength_minutes_default(context))

    errors = _Errors()
    errors.try_(
        lambda: _keys(request, "change_request", _REQUIRED_FIELDS, _OPTIONAL_FIELDS)
    )
    # A field the line above already reported as absent does not get a second refusal
    # for the shape it does not have.
    absent = set(_REQUIRED_FIELDS) - request.keys()

    def unless_absent(name: str, check: Callable[[], Any], *, default: Any = None) -> Any:
        return default if name in absent else errors.try_(check, default=default)

    coaching = {
        "decision_scope": (
            errors.try_(
                lambda: _enum(
                    _text(request["decision_scope"], "change_request.decision_scope"),
                    "change_request.decision_scope", set(DECISION_SCOPE_MODES),
                )
            )
            if "decision_scope" in request else None
        ),
        "summary": unless_absent(
            "summary", lambda: _text(request.get("summary"), "change_request.summary"),
            default="",
        ),
        "reason_codes": unless_absent(
            "reason_codes", lambda: _reason_codes(request.get("reason_codes")), default=[]
        ),
        "evidence": unless_absent(
            "evidence", lambda: _evidence(request.get("evidence"), errors), default=[]
        ),
        "goal_effect": unless_absent(
            "goal_effect", lambda: _goal_effect(request.get("goal_effect")), default={}
        ),
        "next_review_condition": unless_absent(
            "next_review_condition",
            lambda: _text(
                request.get("next_review_condition"), "change_request.next_review_condition"
            ),
            default="",
        ),
        "unknowns": errors.try_(
            lambda: _text_array(request.get("unknowns") or [], "change_request.unknowns"),
            default=[],
        ),
        "session_assessments": (
            errors.try_(lambda: _session_assessments(request["session_assessments"], before, context), default=[])
            if "session_assessments" in request else []
        ),
    }

    after = copy.deepcopy(before)
    _check_direction_fields(request, errors)
    errors.try_(lambda: _apply_athlete_baseline(after, request.get("athlete_baseline")))
    _check_session_shapes(request.get("sessions") or [], errors)
    # Everything below reads the stored week, so nothing below may run against a request
    # already known to be malformed -- and every refusal below stays exactly as it was.
    errors.raise_collected()

    _apply_goal(after, request.get("goal"))
    _apply_cycle(after, request.get("cycle"))
    _apply_week(after, request.get("week"))
    records = _apply_sessions(before, after, request.get("sessions") or [], language)
    _retire_carried_measurement(before, after, request)
    rolled_out = _roll_past_sessions(before, after, records)

    # The store's own rule, applied to the same comparison it makes: a version is spent
    # only when the plan actually moved.
    material_change = canonical_hash(before) != canonical_hash(after)
    after["version"] = before["version"] + (1 if material_change else 0)

    before_by_id, after_by_id = _sessions_by_id(before), _sessions_by_id(after)
    changed_ids = [
        session_id
        for session_id in after_by_id
        if _canonical(before_by_id.get(session_id)) != _canonical(after_by_id[session_id])
    ]
    event = _decision_event(
        before,
        after,
        request=request,
        coaching=coaching,
        context=context if isinstance(context, dict) else {},
        changed_ids=changed_ids,
        rolled_out=rolled_out,
        material_change=material_change,
        issued_at=issued_at,
    )
    return {
        "after_plan": after,
        "decision_event": event,
        "preview": {
            "decision_scope": next(
                scope for scope, mode in DECISION_SCOPE_MODES.items() if mode == event["mode"]
            ),
            **_preview(before, after, records, rolled_out, material_change=material_change),
            **({"session_assessments": coaching["session_assessments"]}
               if "session_assessments" in request else {}),
        },
        "material_change": material_change,
    }
