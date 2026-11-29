"""Approved, deterministic delivery of current PlanState workouts to Intervals.icu.

The model chooses the workout once, as canonical executable content inside PlanState.
This module derives the exact preview and provider payload from that session, writes one
product-owned event after approval, reads it back, and returns an observation only when
all three representations match. It does not claim Garmin Connect or device delivery.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Protocol, Sequence

from .plan_change import publish_supported
from .prescription import duration_text as _duration_text
from .prescription import pace_text as _pace_text
from .prescription import language_of as _language_of
from .prescription import session_title as _session_title
from .source_intervals import (
    BASE_URL,
    REQUEST_TIMEOUT_SECONDS,
    USER_AGENT,
    Fetcher,
    IntervalsCredentials,
    ProviderAuthError,
    ProviderBudgetExhaustedError,
    ProviderError,
    ProviderPermissionError,
    ProviderResponse,
    ProviderResponseShapeError,
    ProviderUnavailableError,
    authorization_header,
    classify_provider_http_error,
    count_provider_call,
    note_provider_quota,
    note_provider_quota_values,
)
from .store import (
    StateStoreError,
    apply_delivery_observations,
    apply_delivery_withdrawals,
    canonical_hash,
    close_delivery_attempt,
    delivery_session_content_hash,
    mark_delivery_attempt_recorded,
    open_delivery_attempt,
    pending_delivery_attempt,
    read_current_plan,
    record_delivery_attempt_operation,
    unresolved_delivery_operations,
)
from .validation import validate_plan_state


PROPOSAL_SCHEMA_VERSION = "1.0"
APPROVAL_SCHEMA_VERSION = "1.0"
DELIVERY_SET_SCHEMA_VERSION = "1.0"

# Which way a confirmed set moves the calendar. Two directions reach the provider through
# one confirmation boundary -- publishing a workout and removing a superseded one -- and
# the athlete confirms one of them, never "a delivery". So the direction is a *hashed
# field of the set*, written before `proposal_hash` is computed and checked by the
# validator that every apply path already runs.
#
# It was briefly a label carried beside the set instead, outside the hash, defended by
# the observation that a delivery item and a withdrawal item share no fields and so
# cannot validate as each other. That defence is real but incidental: it holds only while
# the two item shapes stay disjoint, it is not what AGENTS.md 7 asks for ("approval bound
# to the exact proposed delivery"), and nothing fails when a later field makes the shapes
# overlap. Inside the hash, flipping the direction breaks the approval itself, which is
# the same mechanism that already protects every other claim in the set.
DELIVER_DIRECTION = "deliver"
WITHDRAW_DIRECTION = "withdraw"


# Tokens the Intervals workout-text grammar reads as executable meaning. The emitted line
# is `- {name} {duration}{target}`, so the parser sees the name and the duration as one
# stream: a name carrying one of these rewrites the step the watch enforces.
#
# Blocking validator, per AGENTS.md 6:
#   invariant/harm -- the structured content the watch enforces must be exactly the
#     approved content. Live, 2026-08-13 (archived issue #75): the step named `門檻 1000m` had its
#     `1000m` read as 1000 *minutes*, producing 60000s per rep and dropping the real 1 km,
#     so the provider recorded 805695 m / 301440 s for a 5x1000 m threshold session.
#   why a warning is insufficient -- the corruption happens inside the provider's parse,
#     after approval and before read-back. The only point at which it can be prevented is
#     refusing the name before the provider write.
#   valid workflows kept -- purpose-first Chinese step names pass untouched; a digit with
#     no unit (`第 3 趟`) passes. Every run, strength and mobility name is expressible
#     without a digit+unit token, because the numbers belong in the plan, not the name.
#   false-positive cost -- one rename at prepare time, named exactly. Nothing else blocks,
#     and nothing is silently rewritten: a sanitised name is a name the athlete never
#     approved.
#
# The unit ends in `(?![A-Za-z])` rather than `\b`, for the same reason `intent_text`
# gives: the athlete names steps in Chinese and CJK is a word character to `re`, so `\b`
# would catch `間歇 400m` and let `間歇400m快` through -- the same token, in the naming
# style this product actually produces. What the lookahead still excludes is a longer
# English word, so a step called `5 minutes easy` is not a duration token.
#
# Every branch here is one token the provider's published syntax guide defines, checked
# against that guide rather than against memory of an incident (archived issue #129): the unit
# letters and their `mtr`-not-`m` rule for metres, the `5'`/`30"` short forms, the `mm:ss`
# absolute-pace form, the `Nx` repeat, the `N%` intensity and the `ZN` zone. The short
# forms were the gap that audit found -- they are durations exactly as `5m` is, and a step
# named `節奏 5'` would have been read as five minutes, which is the 2026-08-13 failure
# again under a different spelling.
_STEP_NAME_GRAMMAR_COLLISION = re.compile(
    r"""
    \d+\s*(?:km|mi|mtr|yd|min|mins|sec|secs|hrs|hr|[mshd])(?![A-Za-z])  # 1000m, 5km, 30s
    | \d+\s*['’\"”]                                          # 5' and 30" short forms
    | \d+\s*:\s*\d{2}                                                  # 5:30 clock form
    | \d+\s*[xX](?![A-Za-z])                                            # 5x repeat count
    | \d+\s*%                                                          # 85% intensity
    | (?<![A-Za-z0-9])[zZ]\d(?![0-9A-Za-z])                              # Z2 zone
    """,
    re.VERBOSE,
)


class DeliveryError(RuntimeError):
    """A delivery boundary was blocked before observable state could advance."""


class DeliveryPermissionError(ProviderPermissionError, DeliveryError):
    """HTTP 403 on a delivery call: one capability, not the whole credential.

    Still a ``DeliveryError``, so reservation settlement is unchanged. Still a
    ``ProviderPermissionError``, so the gateway can refuse the action without
    forgetting the connection.
    """


class DeliveryUnavailableError(ProviderUnavailableError, DeliveryError):
    """Retry-exhausted network or 5xx on a delivery call.

    May leave a delivery attempt unresolved. Is not authentication failure.
    """


class DeliveryBudgetExhaustedError(ProviderBudgetExhaustedError, DeliveryError):
    """Intervals refused a delivery call with HTTP 429: the shared pool, not this grant.

    Named apart from the permission failures ``_call`` explains, because the two read
    identically to an athlete and want opposite advice: a 403 is fixed by reconnecting
    and ticking the missing consent box, a 429 is fixed by nothing this athlete can do
    -- the application-wide quota recovers on its own. A ``DeliveryError`` like the
    rest, so the reservation semantics are unchanged: the open ``delivery-attempt``
    journal still fences the store, and the retry that converges it is the same
    approved delivery set, sent again once the budget has room (issue #260).
    """


def _delivery_permission_detail(method: str, path: str) -> str:
    """Name the Intervals consent box this 403 is asking for. Path prefix only."""
    if path.startswith("/sport-settings/") and method == "PUT":
        return (
            ": this connection was not granted Intervals Settings update access. "
            "Reconnect Intervals and tick Settings update, then retry the same "
            "confirmed delivery."
        )
    if path.startswith("/sport-settings"):
        return (
            ": this connection cannot read Intervals Settings. Reconnect Intervals "
            "and grant Settings access, then preview again."
        )
    if path.startswith("/events"):
        return (
            ": this connection was not granted the Intervals calendar. Reconnect "
            "Intervals and grant calendar access, then retry the same delivery."
        )
    return ""


def _utc_iso(moment: dt.datetime | None = None) -> str:
    value = moment or dt.datetime.now(dt.timezone.utc)
    if value.tzinfo is None:
        raise DeliveryError("delivery timestamp must include a timezone")
    return value.astimezone(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _exact_keys(value: dict[str, Any], required: set[str], optional: set[str], field: str) -> None:
    missing = required - set(value)
    extra = set(value) - required - optional
    if missing or extra:
        raise DeliveryError(
            f"{field} fields do not match the contract"
            f"; missing={sorted(missing)}; extra={sorted(extra)}"
        )


def _mapping(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise DeliveryError(f"{field} must be an object")
    return value


def _whole(value: float, field: str) -> int:
    rounded = round(value)
    if abs(value - rounded) > 1e-9:
        raise DeliveryError(f"{field} must resolve to a whole device unit")
    return int(rounded)


def _is_positive_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and value > 0
    )


def session_content_hash(session: dict[str, Any]) -> str:
    """Compatibility entry point for the store-owned compare-and-commit hash."""
    return delivery_session_content_hash(session)


def _contains_pace_target(steps: list[dict[str, Any]]) -> bool:
    return any(
        step["target"]["kind"] == "pace"
        if step["kind"] == "work"
        else _contains_pace_target(step["steps"])
        for step in steps
    )


# The non-binding lower edge of a delivered ceiling, as a percentage of threshold HR.
#
# The plan states a ceiling and no floor, but the only encoding that reaches the watch is
# a range, so one has to be chosen. 50% of threshold is below any running heart rate the
# athlete can produce, which is the point: it occupies the slot the grammar requires
# without adding an instruction the plan never gave.
HR_CEILING_FLOOR_PERCENT_LTHR = 50


def _resolved_ceiling_bpm(percent: int, run_threshold_hr: int) -> int:
    """The highest bpm `percent% LTHR` can resolve to against this threshold.

    Live 2026-08-14, threshold 163: `50-86% LTHR` reached the watch as `81-140 bpm`, so
    the provider truncates (86% of 163 is 140.18, and 50% is 81.5 arriving as 81). This
    rounds half up instead, which is never lower than truncation. Modelling the provider
    as the *looser* of the two is what makes the guarantee hold if it ever rounds: an
    encoding this function calls safe is safe under either rule, and the number reported
    to the athlete can only overstate the ceiling by one bpm, never understate it.
    """
    return int(run_threshold_hr * percent / 100 + 0.5)


def hr_ceiling_percent_lthr(ceiling_bpm: int, run_threshold_hr: int) -> tuple[int, int]:
    """The `% LTHR` band whose upper edge resolves at or below the plan's bpm ceiling.

    Absolute bpm is not expressible in the provider's workout text at all, and the
    structured `workout_doc` that could carry it reached the watch as 1-252 bpm -- a
    target that displays and constrains nothing (issue #22, device-verified 2026-08-14).
    `% LTHR` is the one encoding the provider parses, analyses and exports intact, so a
    ceiling is delivered as the largest whole percent that still resolves under it. The
    percent is never rounded up to the nearer value: an encoding that resolved one bpm
    above the plan would be the same silent loosening this replaces.
    """
    if isinstance(ceiling_bpm, bool) or not isinstance(ceiling_bpm, int) or ceiling_bpm < 1:
        raise DeliveryError("hr_ceiling target requires a positive whole ceiling_bpm")
    if (
        isinstance(run_threshold_hr, bool)
        or not isinstance(run_threshold_hr, int)
        or run_threshold_hr < 1
    ):
        raise DeliveryError("resolving an hr_ceiling requires a positive Run threshold HR")
    low = HR_CEILING_FLOOR_PERCENT_LTHR
    # Capped at 100 rather than extrapolated past threshold: a ceiling at or above
    # threshold is not binding anyway, and 100% is the highest edge this has evidence for.
    candidates = [
        percent
        for percent in range(low + 1, 101)
        if _resolved_ceiling_bpm(percent, run_threshold_hr) <= ceiling_bpm
    ]
    if not candidates:
        raise DeliveryError(
            f"an hr_ceiling of {ceiling_bpm}bpm cannot be delivered against this "
            f"Intervals Run threshold HR of {run_threshold_hr}bpm: every percentage of "
            f"threshold above the {low}% floor resolves above the ceiling. Either the "
            "ceiling or the account's Run threshold HR (Intervals -> Settings -> Sport "
            "Settings -> Run) is wrong; correct one of them and preview again."
        )
    return (low, max(candidates))


def _work_line(step: dict[str, Any], run_threshold_hr: int | None) -> str:
    target = step["target"]
    target_text = ""
    if target["kind"] == "pace":
        target_text = (
            f" {_pace_text(target['low_seconds_per_km'])}-"
            f"{_pace_text(target['high_seconds_per_km'])}/km Pace"
        )
    elif target["kind"] == "hr_ceiling":
        if run_threshold_hr is None:
            raise DeliveryError(_MISSING_RUN_THRESHOLD_HR)
        low, high = hr_ceiling_percent_lthr(target["ceiling_bpm"], run_threshold_hr)
        target_text = f" {low}-{high}% LTHR"
    return f"- {step['name']} {_duration_text(step['duration'])}{target_text}"


def intervals_description(
    steps: list[dict[str, Any]], run_threshold_hr: int | None = None
) -> str:
    lines: list[str] = []
    for step in steps:
        if step["kind"] == "work":
            lines.append(_work_line(step, run_threshold_hr))
            continue
        if lines and lines[-1] != "":
            lines.append("")
        lines.append(f"{step['repetitions']}x")
        lines.extend(_work_line(child, run_threshold_hr) for child in step["steps"])
        lines.append("")
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines)


# Blocking validator, per AGENTS.md 6:
#   invariant/harm -- a recovery run *is* its ceiling. Threshold HR is the denominator
#     the provider resolves `% LTHR` against, and it is the only encoding of a ceiling
#     that reaches the watch. Without it there is no correct number to send, and the two
#     ways of continuing are both the failure this replaces: an open target the athlete
#     confirmed as a ceiling, or a guessed denominator resolving somewhere unknown.
#   why a warning is insufficient -- the athlete confirms an exact preview. A preview
#     that names a ceiling it could not resolve is the 2026-08-14 device failure again,
#     where the watch showed a heart-rate target that permitted everything.
#   valid workflows kept -- open-target runs, pace runs and every calendar entry never
#     reach this, a ride or a swim planned under a ceiling included: its targets travel as
#     prose. A ceiling run reaches it once, and only while the account setting is missing.
#   false-positive cost -- one setting the athlete fills in once, named exactly, at
#     preview rather than after a provider write.
_MISSING_RUN_THRESHOLD_HR = (
    "this workout prescribes a heart-rate ceiling, and this Intervals account's Run "
    "threshold HR could not be read. Intervals resolves a ceiling against that number, "
    "and absolute bpm does not survive the export to the watch, so there is no correct "
    "workout to send without it. Set the Run threshold HR in Intervals (Settings -> "
    "Sport Settings -> Run), then preview again."
)


def _reject_ambiguous_step_names(steps: list[dict[str, Any]], field: str = "steps") -> None:
    """Refuse a step name the provider's own grammar would read as a duration.

    See ``_STEP_NAME_GRAMMAR_COLLISION`` for the invariant, the live failure, and the
    false-positive cost. The error names the step and the token so the fix is one rename.
    """
    for index, step in enumerate(steps):
        where = f"{field}[{index}]"
        if step.get("kind") == "repeat":
            _reject_ambiguous_step_names(step.get("steps") or [], f"{where}.steps")
            continue
        name = step.get("name")
        if not isinstance(name, str):
            continue
        collision = _STEP_NAME_GRAMMAR_COLLISION.search(name)
        if collision is not None:
            raise DeliveryError(
                f"{where} name {name!r} contains {collision.group(0)!r}, which Intervals "
                "reads as a duration, distance, repeat count or intensity; rename the step "
                "in the plan (the numbers belong in the step's duration and target, not in "
                "its name)"
            )


def _session_coach_note(session: dict[str, Any]) -> str | None:
    """The coach's sentence for this session, or ``None`` when it carries none."""
    note = session.get("coach_note")
    if not isinstance(note, str) or not note.strip():
        return None
    return note.strip()


def _with_coach_note(description: str, note: str | None) -> str:
    """Append the coach's sentence to what the athlete reads on the calendar (issue #56).

    At the tail, after a blank line, and never in the middle. The provider's published
    syntax makes exactly one position dangerous -- "any text before the first duration
    becomes the cue text" (issue #21) -- so a line placed above the steps would be read as
    part of the workout, while one placed below every step is past everything the grammar
    is looking for. The blank line is the same separator the repeat blocks already emit,
    so the note reads as its own paragraph on Garmin Connect, which renders this string
    verbatim as the workout's Notes.

    A calendar entry has no grammar at all -- its description is the prescription as plain
    text -- so the same append is unconditional there for free.
    """
    if note is None:
        return description
    return f"{description}\n\n{note}" if description else note


def _reject_ambiguous_coach_note(session: dict[str, Any]) -> None:
    """Refuse a coach note the provider's grammar would read as executable content.

    Blocking validator, per AGENTS.md 6:

    - **invariant/harm** -- the same one ``_STEP_NAME_GRAMMAR_COLLISION`` protects: the
      structured content the watch enforces must be exactly the approved content. A note
      joins the workout text, so a token the parser recognises inside it can become a step
      the athlete never approved, or displace one they did. That is the 2026-08-13 failure
      (archived issue #75) reachable through a new field, and the note is a whole sentence rather
      than a two-word step name, so the surface is wider rather than narrower.
    - **why a warning is insufficient** -- the corruption happens inside the provider's
      parse, after approval and before read-back. Read-back does fail closed on it, but
      only *after* the provider write has already landed; the only point at which it can
      be prevented is here, before the write.
    - **valid workflows kept** -- every sentence a coach actually writes. All three of
      issue #56's own examples pass except the one carrying `2 公里`, which the number rule
      already refuses one layer up and which belongs in `plan`. A digit with no unit
      passes, and so does a Chinese duration (`跑 30 分鐘`), which is not a token the
      provider's grammar defines.
    - **false-positive cost** -- one rewording at preview time, with the token named.
      Nothing is silently sanitised: a note the athlete never approved is worse than a
      rewrite the coach is told about.

    Only for a workout whose description *is* workout text. A calendar entry's description
    is plain prose the provider never parses, and refusing a token there would cost the
    coach a sentence for a hazard that does not exist on that path.
    """
    note = _session_coach_note(session)
    if note is None:
        return
    collision = _STEP_NAME_GRAMMAR_COLLISION.search(note)
    if collision is not None:
        raise DeliveryError(
            f"coach_note {note!r} contains {collision.group(0)!r}, which Intervals reads "
            "as a duration, distance, repeat count or intensity inside the workout text; "
            "reword the note in the plan (the numbers belong in the session's plan, not "
            "in a sentence about it)"
        )


def _plan_session(plan: dict[str, Any], session_id: str) -> dict[str, Any]:
    if not isinstance(session_id, str) or not session_id.strip():
        raise DeliveryError("delivery session_id must be a non-empty string")
    matches = [
        session for session in (plan.get("week") or {}).get("sessions", [])
        if isinstance(session, dict) and session.get("session_id") == session_id
    ]
    if len(matches) != 1:
        raise DeliveryError(f"current plan must contain exactly one session {session_id!r}")
    return matches[0]


def _current_plan_is_valid(plan: dict[str, Any]) -> None:
    report = validate_plan_state(plan)
    if report["status"] != "passed":
        raise DeliveryError(f"current PlanState is invalid: {report['errors']}")


# The Intervals event type each delivered sport is written as, and the one table that owns
# it: the docs and contracts name this table instead of restating it. Running is the one
# sport delivered as a workout the watch executes; every other sport is a calendar entry
# with a title and a description. Rest is absent: it is never sent, because an empty day is
# the rest day.
#
# Every type reads back as the same sport through `source_intervals._map_activity_sport`,
# so a planned session and the activity the watch records line up for reconciliation --
# except recovery's `Workout`, deliberately: a generic workout activity is too broad to
# read as recovery. A recorded `Workout` is carried in `other_activities` with no activity
# id, so nothing can attach to a planned recovery session; the athlete reports that
# session, or confirms it was not trained.
_PROVIDER_TYPES = {
    "running": "Run",
    "strength": "WeightTraining",
    "cycling": "Ride",
    "swimming": "Swim",
    "hiking": "Hike",
    "rowing": "Rowing",
    "mobility": "Yoga",
    "recovery": "Workout",
}

STALE_PUBLISH_FLAG_REASON = (
    "session {session_id} can be delivered, but the plan stored it before its sport could "
    "be and still records it as unsupported; it is not delivered until that record is "
    "refreshed"
)

_REST_IS_NEVER_DELIVERED = (
    "a {sport} session is never delivered: an empty day on the calendar is the rest day"
)


def _calendar_entry_from_session(session: dict[str, Any]) -> dict[str, Any]:
    """Deliver any session but a run as a titled calendar entry, not as a workout.

    The plan owns the sets, reps and load of a lift, the steps of a ride or a swim; the
    watch is given no structured target to execute from any of them, and inventing one
    would be the structured delivery this product deliberately defers per sport.
    Publishing the title puts the day on the calendar so planned and actual line up on one
    surface, while the prescription rides along as text the athlete reads rather than the
    device follows -- including a time_axis ride's steps, which reach the calendar as
    prose and never as workout syntax.

    The athlete effectively sees only this title on the watch, so it is composed
    (`prescription.session_title`) and the model writes none of it: for strength, the
    label's word, or the sport's for a session with none, then the primary lift and its
    measured load from the plan's first movement; for every other sport, the sport's own
    word, the first repeat and the planned minutes. A strength plan with nothing to render
    (`unstructured`) has no lift to name, so its title is the coach's `purpose`
    ("背日：反向划船與蹲姿單槓"), which is where that day's movements are written down.

    The title is written in whichever language the session's own prescription was, which
    is read off that sentence rather than passed in: the description below it *is* that
    sentence, and one calendar entry carrying a title and a description in two languages
    would be this product's own doing.
    """
    prescription = session.get("prescription")
    return {
        "sport": session["sport"],
        "name": _session_title(session, _language_of(session.get("plan"), prescription)),
        "scheduled_date": session["scheduled_date"],
        # The coach's sentence rides at the end of the prose the athlete already reads
        # here. Nothing parses a calendar entry's description, so there is no grammar to
        # collide with and no guard to run -- the note is simply the last paragraph of it.
        "description": _with_coach_note(
            prescription.strip() if isinstance(prescription, str) else "",
            _session_coach_note(session),
        ),
    }


def _workout_from_session(
    session: dict[str, Any], run_threshold_hr: int | None = None
) -> dict[str, Any]:
    sport = session.get("sport")
    if sport not in _PROVIDER_TYPES:
        # The guard prepare_delivery_proposal already applies, repeated here so this
        # function cannot label a rest day's payload as some other sport if that outer
        # gate ever loosens.
        raise DeliveryError(_REST_IS_NEVER_DELIVERED.format(sport=sport))
    if sport != "running":
        return _calendar_entry_from_session(session)
    plan = session.get("plan")
    if not isinstance(plan, dict) or plan.get("kind") != "time_axis":
        raise DeliveryError(
            "selected session carries no time_axis plan in current PlanState"
        )
    steps = plan.get("steps")
    if not isinstance(steps, list) or not steps:
        raise DeliveryError("selected current PlanState workout has no executable steps")
    # Checked here rather than only at prepare time, so a plan edited between the preview
    # and the write cannot carry an ambiguous name -- or an ambiguous note -- past the
    # confirmation either.
    _reject_ambiguous_step_names(steps)
    _reject_ambiguous_coach_note(session)
    # `kind` is how the plan says which model it is, and a stored `name` is never the
    # title: the calendar name is composed from the session's label (or its sport) and
    # the plan's own numbers (`prescription.session_title`), in the language its
    # prescription was rendered in.
    canonical = {
        key: copy.deepcopy(value) for key, value in plan.items() if key not in {"kind", "name"}
    }
    canonical["name"] = _session_title(session, _language_of(plan, session.get("prescription")))
    canonical["sport"] = "running"
    canonical["scheduled_date"] = session["scheduled_date"]
    canonical["description"] = _with_coach_note(
        intervals_description(canonical["steps"], run_threshold_hr),
        _session_coach_note(session),
    )
    return canonical


def owned_external_id_for(plan: dict[str, Any], session_id: str) -> str:
    """The deterministic marker identifying one product-owned provider event.

    Derived from the plan, the week and the session -- deliberately not from the date, so
    the same event is found again after the session moves, and a replacement written under
    this marker updates the event in place rather than leaving the old date populated.
    """
    return "gcl:" + canonical_hash(
        {
            "plan_id": plan["plan_id"],
            "week_start": (plan.get("week") or {}).get("start"),
            "session_id": session_id,
        }
    )[:32]


def _proposal_hash(proposal: dict[str, Any]) -> str:
    material = {key: value for key, value in proposal.items() if key != "proposal_hash"}
    return canonical_hash(material)


def _plan_ceiling_bpm(workout: dict[str, Any]) -> int | None:
    """The tightest heart-rate ceiling this workout binds, or ``None`` if it binds none."""
    ceilings = [
        step["target"]["ceiling_bpm"]
        for step in _iter_work_steps(workout.get("steps") or [])
        if step["target"]["kind"] == "hr_ceiling"
    ]
    return min(ceilings) if ceilings else None


def _hr_ceiling_resolution(
    plan_ceiling: int, run_threshold_hr: int | None
) -> dict[str, Any]:
    """What a delivered ceiling will actually resolve to, recorded for the athlete to confirm.

    Kept out of ``workout`` on purpose: PlanState owns the ceiling in bpm, and the percent
    band is one provider's way of expressing it. Kept inside the proposal because the
    approval binds the proposal hash, so the athlete confirms the resolved number and not
    only the sentence that carries it.
    """
    if run_threshold_hr is None:
        raise DeliveryError(_MISSING_RUN_THRESHOLD_HR)
    low, high = hr_ceiling_percent_lthr(plan_ceiling, run_threshold_hr)
    resolved = _resolved_ceiling_bpm(high, run_threshold_hr)
    if resolved > plan_ceiling:
        raise DeliveryError(
            f"resolved ceiling {resolved}bpm exceeds the plan ceiling {plan_ceiling}bpm"
        )
    return {
        "run_threshold_hr": run_threshold_hr,
        "percent_lthr_low": low,
        "percent_lthr_high": high,
        "resolved_ceiling_bpm": resolved,
        "plan_ceiling_bpm": plan_ceiling,
    }


def _iter_work_steps(steps: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    for step in steps:
        if step["kind"] == "work":
            yield step
        else:
            yield from _iter_work_steps(step["steps"])


def prepare_delivery_proposal(
    current_plan: dict[str, Any],
    session_id: str,
    *,
    now: dt.datetime | None = None,
    run_threshold_hr: int | None = None,
    read_run_threshold_hr: Callable[[], int | None] | None = None,
    allow_delivered: bool = False,
) -> dict[str, Any]:
    """Derive one session into an exact, confirmable preview. Never writes to the provider.

    ``allow_delivered`` is only for finishing a reservation this store already holds. A
    partly delivered set has sessions the plan now records as published, and re-deriving
    those is how the *whole* approved set is reproduced -- which is what the open
    reservation is keyed on. It changes nothing about what may be written: an operation
    the journal already recorded is skipped at publication, and the workout derived here
    is checked against the plan again before any provider call.

    ``read_run_threshold_hr`` is called at most once, and only when the selected session
    actually binds a heart-rate ceiling: that is the one target whose delivered numbers
    are not derivable from PlanState alone, because Intervals resolves them against the
    account's own threshold. Every other workout previews without touching the provider.
    """
    _current_plan_is_valid(current_plan)
    if current_plan.get("status") != "active":
        raise DeliveryError("only an active current plan may publish workouts")
    session = _plan_session(current_plan, session_id)
    if session.get("sport") not in _PROVIDER_TYPES:
        # Said as what it is -- an empty day is the rest day -- rather than as a session
        # that failed to publish, so nobody goes looking for a missing calendar entry.
        raise DeliveryError(_REST_IS_NEVER_DELIVERED.format(sport=session.get("sport")))
    if session.get("match_status") not in {"planned", "moved", "replaced"}:
        raise DeliveryError(
            "delivery session must still be planned, moved or replaced, not "
            f"{session.get('match_status')}"
        )
    execution = session.get("execution") if isinstance(session.get("execution"), dict) else {}
    if execution.get("publish_supported") is not True:
        # A plan stored before a sport could be delivered still records that sport's
        # sessions as unsupported although the session itself now has something to send.
        # The state store refuses to record a delivery from a session whose stored record
        # says so, after the provider write, so the refusal has to come here -- and say
        # which of the two it is.
        if publish_supported(session):
            raise DeliveryError(STALE_PUBLISH_FLAG_REASON.format(session_id=session_id))
        raise DeliveryError("selected session does not support structured publishing")
    if not allow_delivered and (
        execution.get("delivery_state") != "not_published"
        or execution.get("external_id") is not None
    ):
        # Named, because this is what a retry after a partly delivered set runs into: the
        # sessions that did land are recorded, and the retry has to select only the rest.
        raise DeliveryError(
            f"session {session['session_id']} is already "
            f"{execution.get('delivery_state')} as Intervals event "
            f"{execution.get('external_id')}; select only the sessions still to deliver"
        )

    # Only a run's ceiling reaches the provider as a target. A ride or a swim planned under
    # one is a calendar entry whose ceiling is a sentence in its description, so there is
    # nothing to resolve against the Run threshold -- which is not that sport's anyway.
    plan_ceiling = (
        _plan_ceiling_bpm(session.get("plan") or {})
        if session.get("sport") == "running"
        else None
    )
    if plan_ceiling is not None and run_threshold_hr is None and read_run_threshold_hr is not None:
        run_threshold_hr = read_run_threshold_hr()
    workout = _workout_from_session(session, run_threshold_hr)
    hr_ceiling_resolution = (
        _hr_ceiling_resolution(plan_ceiling, run_threshold_hr)
        if plan_ceiling is not None
        else None
    )
    threshold_pace = (current_plan.get("athlete_baseline") or {}).get(
        "threshold_pace_sec_per_km"
    )
    if _contains_pace_target(workout.get("steps") or []) and (
        isinstance(threshold_pace, bool)
        or not isinstance(threshold_pace, int)
        or threshold_pace < 1
    ):
        raise DeliveryError(
            "absolute pace delivery requires measured "
            "athlete_baseline.threshold_pace_sec_per_km"
        )

    selected_session_hash = session_content_hash(session)
    owned_external_id = owned_external_id_for(current_plan, session["session_id"])
    proposal: dict[str, Any] = {
        "schema_version": PROPOSAL_SCHEMA_VERSION,
        "proposal_id": f"delivery-{canonical_hash({'session': selected_session_hash, 'workout': workout})[:20]}",
        "plan_id": current_plan["plan_id"],
        "plan_version": current_plan["version"],
        "session_id": session["session_id"],
        "session_content_hash": selected_session_hash,
        "owned_external_id": owned_external_id,
        "workout": workout,
        "preview": {
            "plan_prescription": session.get("prescription"),
            "delivered_description": workout["description"],
            "normalizations": [],
            "hr_ceiling_resolution": hr_ceiling_resolution,
        },
        "created_at": _utc_iso(now),
        "state": "AWAITING_CONFIRMATION",
    }
    proposal["proposal_hash"] = _proposal_hash(proposal)
    return proposal


def _validate_proposal(proposal: dict[str, Any]) -> None:
    _exact_keys(
        proposal,
        {
            "schema_version",
            "proposal_id",
            "proposal_hash",
            "plan_id",
            "plan_version",
            "session_id",
            "session_content_hash",
            "owned_external_id",
            "workout",
            "preview",
            "created_at",
            "state",
        },
        set(),
        "proposal",
    )
    if proposal.get("schema_version") != PROPOSAL_SCHEMA_VERSION:
        raise DeliveryError("proposal schema_version is unsupported")
    if proposal.get("state") != "AWAITING_CONFIRMATION":
        raise DeliveryError("proposal is not awaiting confirmation")
    if proposal.get("proposal_hash") != _proposal_hash(proposal):
        raise DeliveryError("proposal content changed after hashing")


def approve_delivery_proposal(
    proposal: dict[str, Any],
    *,
    approved_by: str,
    approved_at: dt.datetime | None = None,
) -> dict[str, Any]:
    _validate_proposal(proposal)
    if not isinstance(approved_by, str) or not approved_by.strip():
        raise DeliveryError("approved_by must be non-empty")
    return {
        "schema_version": APPROVAL_SCHEMA_VERSION,
        "approval_id": f"approval-{proposal['proposal_hash'][:20]}",
        "proposal_id": proposal["proposal_id"],
        "proposal_hash": proposal["proposal_hash"],
        "plan_id": proposal["plan_id"],
        "plan_version": proposal["plan_version"],
        "session_id": proposal["session_id"],
        "session_content_hash": proposal["session_content_hash"],
        "status": "APPROVED",
        "approved_by": approved_by.strip(),
        "approved_at": _utc_iso(approved_at),
    }


def _validate_approval(proposal: dict[str, Any], approval: dict[str, Any]) -> None:
    _validate_proposal(proposal)
    expected = {
        "proposal_id": proposal.get("proposal_id"),
        "proposal_hash": proposal.get("proposal_hash"),
        "plan_id": proposal.get("plan_id"),
        "plan_version": proposal.get("plan_version"),
        "session_id": proposal.get("session_id"),
        "session_content_hash": proposal.get("session_content_hash"),
    }
    if approval.get("schema_version") != APPROVAL_SCHEMA_VERSION or approval.get("status") != "APPROVED":
        raise DeliveryError("approval is not an APPROVED delivery receipt")
    for field, value in expected.items():
        if approval.get(field) != value:
            raise DeliveryError(f"approval {field} does not match the proposal")


def _read_once(reader: Callable[[], int | None]) -> Callable[[], int | None]:
    """The same reader, answering from one call however many times it is asked."""
    cache: list[int | None] = []

    def read() -> int | None:
        if not cache:
            cache.append(reader())
        return cache[0]

    return read


def _set_hash(value: dict[str, Any]) -> str:
    return canonical_hash({key: item for key, item in value.items() if key != "proposal_hash"})


def _account_binding(value: Any, name: str) -> dict[str, str]:
    """The account a set is bound to: a provider and an opaque handle for it, both present.

    Two keys and nothing else, so that "which account" stays one comparable value. The
    handle itself is meaningless here on purpose -- whoever computed it is the only party
    that can recompute it, and this layer never learns which athlete it stands for.
    """
    binding = _mapping(value, f"{name} target_account")
    _exact_keys(binding, {"provider", "account_ref"}, set(), f"{name} target_account")
    for field in ("provider", "account_ref"):
        if not isinstance(binding[field], str) or not binding[field].strip():
            raise DeliveryError(f"{name} target_account {field} must be non-empty")
    return {"provider": binding["provider"], "account_ref": binding["account_ref"]}


def prepare_delivery_set(
    current_plan: dict[str, Any],
    selected_session_ids: list[str],
    *,
    now: dt.datetime | None = None,
    run_threshold_hr: int | None = None,
    read_run_threshold_hr: Callable[[], int | None] | None = None,
    read_run_sport_settings: Callable[[], dict[str, Any] | None] | None = None,
    resumes_attempt_id: str | None = None,
    resumes_opened_at: str | None = None,
    allow_delivered: Sequence[str] = (),
    target_account: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Derive selected current-plan workouts into one athlete-confirmation boundary.

    ``resumes_attempt_id`` says this set exists to finish a reservation the store is
    already holding. It is part of the set, so it is part of what the athlete confirms
    and part of what ``proposal_hash`` covers: a set relabelled afterwards as finishing
    something else fails its own approval binding.

    ``resumes_opened_at`` is what makes that binding name one *reservation* rather than
    one *shape* of reservation. An ``attempt_id`` is a content hash of the plan, the
    version, the proposal and the sessions -- so an athlete who abandons a reservation
    and then confirms the same delivery again gets a second reservation carrying the
    same id, and an approval minted for the first would otherwise be spendable on the
    second. The two differ in when they were opened, and this is that.

    ``allow_delivered`` names the sessions of that reservation the plan already records,
    which are re-derived so the set is the whole approved one rather than a narrower new
    one.

    ``target_account`` names which provider account the confirmed set may be written to.
    It is optional here and required by the hosted entry, which is the split it describes:
    the single-user CLI writes the one account its own credentials name, while a gateway
    serving several athletes has to be able to refuse a set at apply time that was
    prepared while a different account was connected (issue #396). Whatever is passed is
    covered by ``proposal_hash`` like every other field, so the account cannot be swapped
    after confirmation without breaking the approval itself -- and a resumed set carries
    it for the same reason the reservation itself does not settle it: the bearer may have
    changed between the reservation opening and the resume being confirmed.
    """
    if not isinstance(selected_session_ids, list) or not selected_session_ids:
        raise DeliveryError("delivery set must contain at least one session_id")
    already_delivered = set(allow_delivered)
    created_at = now or dt.datetime.now(dt.timezone.utc)
    # Read once for the whole set, however many of its sessions carry a ceiling: two
    # sessions confirmed together must be resolved against one threshold, or the set
    # would bind two different accounts of the same account.
    read_once = _read_once(read_run_threshold_hr) if read_run_threshold_hr else None
    proposals = [
        prepare_delivery_proposal(
            current_plan,
            session_id,
            now=created_at,
            run_threshold_hr=run_threshold_hr,
            read_run_threshold_hr=read_once,
            allow_delivered=session_id in already_delivered,
        )
        for session_id in selected_session_ids
    ]
    proposals.sort(key=lambda item: (item["workout"]["scheduled_date"], item["session_id"]))
    session_ids = [item["session_id"] for item in proposals]
    if len(session_ids) != len(set(session_ids)):
        raise DeliveryError("delivery set contains the same session_id more than once")
    settings_changes: list[dict[str, Any]] = []
    if read_run_sport_settings is not None and any(
        _contains_pace_target(item["workout"].get("steps") or []) for item in proposals
    ):
        run_settings = read_run_sport_settings()
        current_threshold = run_settings.get("threshold_pace") if run_settings else None
        if not _is_positive_number(current_threshold):
            seconds_per_km = (current_plan.get("athlete_baseline") or {}).get(
                "threshold_pace_sec_per_km"
            )
            # Each pace proposal has already checked this invariant. Keep the guard here
            # because this value becomes an exact provider mutation in the set hash.
            if (
                isinstance(seconds_per_km, bool)
                or not isinstance(seconds_per_km, int)
                or seconds_per_km < 1
            ):
                raise DeliveryError(
                    "a missing Intervals Run threshold pace cannot be corrected without "
                    "measured athlete_baseline.threshold_pace_sec_per_km"
                )
            settings_changes.append(
                {
                    "sport": "Run",
                    "field": "threshold_pace",
                    "current": current_threshold,
                    "proposed": round(1000 / seconds_per_km, 6),
                    "proposed_seconds_per_km": seconds_per_km,
                    "source": "athlete_baseline.threshold_pace_sec_per_km",
                    "reason": (
                        "Intervals requires Run threshold pace to preserve absolute pace "
                        "targets when exporting a workout to Garmin."
                    ),
                }
            )
    proposal_set: dict[str, Any] = {
        "schema_version": DELIVERY_SET_SCHEMA_VERSION,
        "direction": DELIVER_DIRECTION,
        "proposal_id": "delivery-set-" + canonical_hash(
            [item["proposal_hash"] for item in proposals]
        )[:20],
        "plan_id": current_plan["plan_id"],
        "plan_version": current_plan["version"],
        "items": proposals,
        "settings_changes": settings_changes,
        "created_at": _utc_iso(created_at),
        "state": "AWAITING_CONFIRMATION",
    }
    if resumes_attempt_id is not None:
        proposal_set["resumes_attempt_id"] = resumes_attempt_id
        proposal_set["resumes_opened_at"] = resumes_opened_at
    if target_account is not None:
        proposal_set["target_account"] = _account_binding(target_account, "delivery set")
    proposal_set["proposal_hash"] = _set_hash(proposal_set)
    return proposal_set


def _validate_delivery_set(proposal_set: dict[str, Any]) -> None:
    _exact_keys(
        proposal_set,
        {
            "schema_version", "direction", "proposal_id", "proposal_hash", "plan_id",
            "plan_version", "items", "created_at", "state",
        },
        {"settings_changes", "resumes_attempt_id", "resumes_opened_at", "target_account"},
        "delivery set",
    )
    if "target_account" in proposal_set:
        _account_binding(proposal_set["target_account"], "delivery set")
    if proposal_set.get("schema_version") != DELIVERY_SET_SCHEMA_VERSION:
        raise DeliveryError("delivery set schema_version is unsupported")
    if proposal_set.get("direction") != DELIVER_DIRECTION:
        raise DeliveryError("delivery set direction is not a delivery")
    if proposal_set.get("state") != "AWAITING_CONFIRMATION":
        raise DeliveryError("delivery set is not awaiting confirmation")
    items = proposal_set.get("items")
    if not isinstance(items, list) or not items:
        raise DeliveryError("delivery set must contain at least one proposal")
    for item in items:
        _validate_proposal(_mapping(item, "delivery set item"))
        if item.get("plan_id") != proposal_set.get("plan_id"):
            raise DeliveryError("delivery set item plan_id mismatch")
        if item.get("plan_version") != proposal_set.get("plan_version"):
            raise DeliveryError("delivery set item plan_version mismatch")
    if len({item["session_id"] for item in items}) != len(items):
        raise DeliveryError("delivery set contains duplicate sessions")
    settings_changes = proposal_set.get("settings_changes", [])
    if not isinstance(settings_changes, list) or len(settings_changes) > 1:
        raise DeliveryError("delivery set settings_changes must contain at most one change")
    if settings_changes and not any(
        _contains_pace_target(item["workout"].get("steps") or []) for item in items
    ):
        raise DeliveryError("a Run threshold pace change requires a selected pace workout")
    for change in settings_changes:
        change = _mapping(change, "delivery set settings change")
        _exact_keys(
            change,
            {
                "sport", "field", "current", "proposed", "proposed_seconds_per_km",
                "source", "reason",
            },
            set(),
            "delivery set settings change",
        )
        if change.get("sport") != "Run" or change.get("field") != "threshold_pace":
            raise DeliveryError("delivery set contains an unsupported settings change")
        if _is_positive_number(change.get("current")):
            raise DeliveryError("delivery set must not replace an existing Run threshold pace")
        proposed = change.get("proposed")
        seconds_per_km = change.get("proposed_seconds_per_km")
        if not _is_positive_number(proposed):
            raise DeliveryError("delivery set proposed threshold_pace must be positive")
        if (
            isinstance(seconds_per_km, bool)
            or not isinstance(seconds_per_km, int)
            or seconds_per_km < 1
            or abs(float(proposed) - 1000 / seconds_per_km) > 0.000001
        ):
            raise DeliveryError("delivery set threshold pace conversion is inconsistent")
        if change.get("source") != "athlete_baseline.threshold_pace_sec_per_km":
            raise DeliveryError("delivery set threshold pace source is unsupported")
        if not isinstance(change.get("reason"), str) or not change["reason"].strip():
            raise DeliveryError("delivery set settings change reason must be non-empty")
    if proposal_set.get("proposal_hash") != _set_hash(proposal_set):
        raise DeliveryError("delivery set content changed after hashing")


def approve_delivery_set(
    proposal_set: dict[str, Any],
    *,
    approved_by: str,
    approved_at: dt.datetime | None = None,
) -> dict[str, Any]:
    _validate_delivery_set(proposal_set)
    if not isinstance(approved_by, str) or not approved_by.strip():
        raise DeliveryError("approved_by must be non-empty")
    return {
        "schema_version": DELIVERY_SET_SCHEMA_VERSION,
        "direction": DELIVER_DIRECTION,
        "approval_id": f"approval-{proposal_set['proposal_hash'][:20]}",
        "proposal_id": proposal_set["proposal_id"],
        "proposal_hash": proposal_set["proposal_hash"],
        "plan_id": proposal_set["plan_id"],
        "plan_version": proposal_set["plan_version"],
        "status": "APPROVED",
        "approved_by": approved_by.strip(),
        "approved_at": _utc_iso(approved_at),
    }


def _validate_set_approval(proposal_set: dict[str, Any], approval: dict[str, Any]) -> None:
    _validate_delivery_set(proposal_set)
    expected = {
        "direction": DELIVER_DIRECTION,
        "proposal_id": proposal_set["proposal_id"],
        "proposal_hash": proposal_set["proposal_hash"],
        "plan_id": proposal_set["plan_id"],
        "plan_version": proposal_set["plan_version"],
    }
    if approval.get("schema_version") != DELIVERY_SET_SCHEMA_VERSION:
        raise DeliveryError("delivery set approval schema_version is unsupported")
    if approval.get("status") != "APPROVED":
        raise DeliveryError("delivery set approval is not APPROVED")
    for field, value in expected.items():
        if approval.get(field) != value:
            raise DeliveryError(f"delivery set approval {field} mismatch")


class WorkoutTransport(Protocol):
    """Provider operations used by the approved delivery and read-back path."""

    def list_events(self, day: str) -> list[dict[str, Any]]: ...
    def list_events_range(self, oldest: str, newest: str) -> list[dict[str, Any]]: ...
    def bulk_upsert(self, event: dict[str, Any]) -> list[dict[str, Any]]: ...
    def get_event(self, event_id: str) -> dict[str, Any]: ...
    def find_event(self, event_id: str) -> dict[str, Any] | None: ...
    def delete_event(self, event_id: str) -> None: ...
    def require_run_sport_settings(self) -> dict[str, Any] | None: ...
    def update_run_sport_settings(self, patch: dict[str, Any]) -> dict[str, Any] | None: ...
    def run_threshold_pace(self) -> tuple[bool, Any]: ...
    def run_threshold_hr(self) -> tuple[bool, Any]: ...


@dataclass
class IntervalsTransport:
    credentials: IntervalsCredentials
    fetch: Fetcher | None = None

    def _call(self, method: str, path: str, payload: Any | None = None) -> Any:
        url = BASE_URL.format(athlete_id=self.credentials.athlete_id) + path
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Authorization", authorization_header(self.credentials))
        request.add_header("User-Agent", USER_AGENT)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        count_provider_call()
        try:
            if self.fetch is None:
                with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                    body = response.read()
                    note_provider_quota(response.headers)
            else:
                fetched = self.fetch(request)
                body = fetched.body
                note_provider_quota_values(fetched.rate_limit, fetched.rate_remaining)
        except urllib.error.HTTPError as exc:
            # Intervals consent is independently ticked per permission. Name the exact
            # missing box instead of treating a working token as globally authorized --
            # that ambiguity is what made the calendar incident in issue #162 costly.
            note_provider_quota(exc.headers)
            classified = classify_provider_http_error(exc, action=f"Intervals {method}")
            raise self._delivery_http_error(classified, method=method, path=path) from exc
        except urllib.error.URLError as exc:
            raise DeliveryUnavailableError(
                f"Intervals {method} failed: {exc.reason}",
            ) from exc
        if not body:
            # A delete answers with no body. Every other call checks the shape it needs,
            # so an unexpected empty body still fails at the caller rather than here.
            return None
        try:
            return json.loads(body)
        except (json.JSONDecodeError, TypeError) as exc:
            raise DeliveryError(f"Intervals {method} returned invalid JSON") from exc

    @staticmethod
    def _delivery_http_error(
        classified: ProviderError, *, method: str, path: str
    ) -> BaseException:
        """Keep 401 typed as auth; wrap the rest so reservation catching still works."""
        if isinstance(classified, ProviderAuthError):
            return classified
        if isinstance(classified, ProviderBudgetExhaustedError):
            return DeliveryBudgetExhaustedError(
                f"Intervals {method} was rate-limited (HTTP 429): the request "
                "budget is shared by every connected athlete, so this is not a "
                "permission problem and reconnecting will not fix it. Retry the "
                "same approved delivery set once the provider's quota window "
                "rolls.",
                upstream_status=429,
                retry_after_seconds=classified.retry_after_seconds,
                retry_after_raw=classified.retry_after_raw,
            )
        if isinstance(classified, ProviderPermissionError):
            return DeliveryPermissionError(
                f"{classified}{_delivery_permission_detail(method, path)}",
                upstream_status=403,
            )
        if isinstance(classified, ProviderUnavailableError):
            return DeliveryUnavailableError(
                str(classified),
                upstream_status=classified.upstream_status,
            )
        return DeliveryError(str(classified))

    def list_events(self, day: str) -> list[dict[str, Any]]:
        query = urllib.parse.urlencode(
            {"oldest": day, "newest": day, "category": "WORKOUT", "resolve": "false"}
        )
        result = self._call("GET", f"/events?{query}")
        if not isinstance(result, list):
            raise DeliveryError("Intervals event list is not an array")
        return [item for item in result if isinstance(item, dict)]

    def bulk_upsert(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        result = self._call("POST", "/events/bulk?upsert=true", [event])
        if not isinstance(result, list):
            raise DeliveryError("Intervals bulk write response is not an array")
        return [item for item in result if isinstance(item, dict)]

    def list_events_range(self, oldest: str, newest: str) -> list[dict[str, Any]]:
        query = urllib.parse.urlencode(
            {"oldest": oldest, "newest": newest, "category": "WORKOUT", "resolve": "false"}
        )
        result = self._call("GET", f"/events?{query}")
        if not isinstance(result, list):
            raise DeliveryError("Intervals event list is not an array")
        return [item for item in result if isinstance(item, dict)]

    def get_event(self, event_id: str) -> dict[str, Any]:
        result = self._call("GET", f"/events/{urllib.parse.quote(event_id, safe='')}?resolve=false")
        if not isinstance(result, dict):
            raise DeliveryError("Intervals event read-back is not an object")
        return result

    def find_event(self, event_id: str) -> dict[str, Any] | None:
        """The event with this id, or ``None`` only when the provider says it is not there.

        A 404 is the one answer that means absence. Every other failure -- a timeout, a
        403, a 500 -- stays an error, because "I could not look" must never be recorded as
        "it is gone" (AGENTS.md 3).
        """
        try:
            return self.get_event(event_id)
        except ProviderAuthError:
            raise
        except DeliveryError as exc:
            if isinstance(exc.__cause__, urllib.error.HTTPError) and exc.__cause__.code == 404:
                return None
            raise
        except ProviderError as exc:
            if exc.upstream_status == 404:
                return None
            raise

    def delete_event(self, event_id: str) -> None:
        self._call("DELETE", f"/events/{urllib.parse.quote(event_id, safe='')}")

    def run_sport_settings(self) -> tuple[bool, dict[str, Any] | None]:
        """The athlete's Intervals Run sport settings, and whether they could be read.

        Two different answers, kept apart on purpose: ``(True, value)`` means the provider
        told us, ``(False, None)`` means it would not. Not being allowed to look is not
        evidence about what is there (AGENTS.md 3).

        Both entry points read this. The hosted OAuth token requests ``SETTINGS:WRITE``,
        which Intervals defines as including Settings read access (issue #179).

        Every failure answers "could not read", including a timeout or a 500. Optional
        evidence readers can preserve that as unknown; delivery blocks either dependent
        target rather than guessing. Preparation uses the strict method below so the
        provider's actionable failure survives intact.
        """
        try:
            return (True, self.require_run_sport_settings())
        except ProviderAuthError:
            raise
        except (DeliveryError, ProviderResponseShapeError):
            return (False, None)

    def require_run_sport_settings(self) -> dict[str, Any] | None:
        """Read Run settings or preserve the provider failure as an actionable refusal."""
        settings = self._call("GET", "/sport-settings")
        if not isinstance(settings, list):
            raise ProviderResponseShapeError(
                "Intervals sport settings response is not an array"
            )
        for entry in settings:
            if isinstance(entry, dict) and "Run" in (entry.get("types") or []):
                return entry
        # Read successfully, and the athlete has no Run sport settings at all -- which is
        # exactly the state that strips a target, so it is an answer, not a silence.
        return None

    def update_run_sport_settings(self, patch: dict[str, Any]) -> dict[str, Any] | None:
        """Apply one confirmed partial Run-settings patch, then return a fresh read-back."""
        self._call("PUT", "/sport-settings/Run", patch)
        return self.require_run_sport_settings()

    def run_threshold_pace(self) -> tuple[bool, Any]:
        """The Run threshold pace in metres per second, and whether it could be read.

        This is the one field that decides whether Intervals keeps a pace target when it
        exports the workout onward.
        """
        observed, entry = self.run_sport_settings()
        return (observed, entry.get("threshold_pace") if entry else None)

    def run_threshold_hr(self) -> tuple[bool, Any]:
        """The Run threshold heart rate in bpm, and whether it could be read.

        Intervals calls it ``lthr`` on the Run sport-settings entry, and it is the
        denominator it resolves every ``% LTHR`` workout target against. Deliberately not
        ``max_hr``: resolving a ceiling against the wrong denominator is the 2026-08-12
        failure that put a 139-149 bpm floor on a recovery run meant to stay under 140.
        """
        observed, entry = self.run_sport_settings()
        return (observed, entry.get("lthr") if entry else None)


def _provider_payload(proposal: dict[str, Any]) -> dict[str, Any]:
    """The Intervals event this approved proposal writes.

    Workout text only. A supplied ``workout_doc`` is not a documented provider input, and
    the one path that used it -- an absolute-bpm ceiling -- was device-verified on
    2026-08-14 to arrive as 1-252 bpm, a target that displays and constrains nothing
    (issue #22). Nothing this product sends carries a supplied ``workout_doc`` any more;
    the field survives only as read-back, which is the provider's own parse of this text.
    """
    workout = proposal["workout"]
    return {
        "external_id": proposal["owned_external_id"],
        "category": "WORKOUT",
        "type": _provider_type(workout),
        "name": workout["name"],
        "start_date_local": workout["scheduled_date"] + "T00:00:00",
        "description": workout["description"],
    }


def _provider_type(workout: dict[str, Any]) -> str:
    return _PROVIDER_TYPES[workout["sport"]]


def _actual_number(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DeliveryError(f"read-back {field} is not numeric")
    return _whole(float(value), f"read-back {field}")


def _verify_step(
    expected: dict[str, Any],
    actual: Any,
    field: str,
    resolution: dict[str, Any] | None = None,
) -> None:
    observed = _mapping(actual, f"read-back {field}")
    if expected["kind"] == "repeat":
        if _actual_number(observed.get("reps"), f"{field}.reps") != expected["repetitions"]:
            raise DeliveryError(f"read-back {field} repeat count mismatch")
        children = observed.get("steps")
        if not isinstance(children, list) or len(children) != len(expected["steps"]):
            raise DeliveryError(f"read-back {field} repeat steps mismatch")
        for index, child in enumerate(expected["steps"]):
            _verify_step(child, children[index], f"{field}.steps[{index}]", resolution)
        return

    duration = expected["duration"]
    key = "duration" if duration["kind"] == "time" else "distance"
    wanted = duration["seconds"] if key == "duration" else duration["meters"]
    if _actual_number(observed.get(key), f"{field}.{key}") != wanted:
        raise DeliveryError(f"read-back {field} {key} mismatch")
    target = expected["target"]

    if target["kind"] == "hr_ceiling":
        # Two failures are being held off here at once. 2026-08-12 (#38): `77-83% HR` was
        # resolved against max HR rather than threshold HR, putting a 139-149 bpm floor on
        # a recovery run meant to stay under 140 -- so the unit is checked to be `%lthr`
        # exactly, not merely a percentage. 2026-08-14 (#22): an absolute-bpm ceiling was
        # stored verbatim and reached the watch as 1-252 bpm -- so `bpm` is now a failure
        # here rather than the expected unit.
        #
        # The last check is the one that makes the claim: whatever percentage the provider
        # says it parsed is resolved back into bpm against the same threshold the athlete
        # confirmed, and must land at or under the plan's ceiling. Verifying the percent we
        # sent came back would only prove the provider echoes; this proves the number the
        # athlete was shown is the number that was delivered.
        if resolution is None:
            raise DeliveryError(f"read-back {field} carries an hr_ceiling with no resolved preview")
        forbidden = {name for name in ("pace", "power") if observed.get(name) is not None}
        if forbidden:
            raise DeliveryError(f"read-back {field} contains unsupported target {sorted(forbidden)}")
        hr = _mapping(observed.get("hr"), f"read-back {field}.hr")
        if hr.get("units") != "%lthr":
            raise DeliveryError(
                f"read-back {field}.hr must be resolved against threshold HR (%lthr), "
                f"not {hr.get('units')!r}"
            )
        if _actual_number(hr.get("start"), f"{field}.hr.start") != resolution["percent_lthr_low"]:
            raise DeliveryError(f"read-back {field}.hr.start is not the confirmed floor")
        end = _actual_number(hr.get("end"), f"{field}.hr.end")
        if end != resolution["percent_lthr_high"]:
            raise DeliveryError(f"read-back {field}.hr.end is not the confirmed ceiling")
        resolved = _resolved_ceiling_bpm(end, resolution["run_threshold_hr"])
        if resolved > target["ceiling_bpm"]:
            raise DeliveryError(
                f"read-back {field}.hr resolves to {resolved}bpm, above the plan ceiling "
                f"{target['ceiling_bpm']}bpm"
            )
        return

    forbidden = {name for name in ("hr", "power") if observed.get(name) is not None}
    if forbidden:
        raise DeliveryError(f"read-back {field} contains unsupported target {sorted(forbidden)}")
    if target["kind"] == "open":
        if observed.get("pace") is not None:
            raise DeliveryError(f"read-back {field} unexpectedly contains a pace target")
        return
    pace = _mapping(observed.get("pace"), f"read-back {field}.pace")
    if pace.get("units") != "secs/km":
        raise DeliveryError(f"read-back {field}.pace must remain absolute secs/km")
    observed_bounds = sorted(
        (_actual_number(pace.get("start"), f"{field}.pace.start"),
         _actual_number(pace.get("end"), f"{field}.pace.end"))
    )
    expected_bounds = [target["low_seconds_per_km"], target["high_seconds_per_km"]]
    if observed_bounds != expected_bounds:
        raise DeliveryError(f"read-back {field}.pace target mismatch")


def verify_readback(proposal: dict[str, Any], event: dict[str, Any], event_id: str) -> None:
    workout = proposal["workout"]
    if str(event.get("id")) != event_id:
        raise DeliveryError("read-back event id mismatch")
    if event.get("external_id") != proposal["owned_external_id"]:
        raise DeliveryError("read-back owned external_id mismatch")
    if event.get("category") != "WORKOUT" or event.get("type") != _provider_type(workout):
        raise DeliveryError("read-back is not the delivered workout type")
    if str(event.get("start_date_local", ""))[:10] != workout["scheduled_date"]:
        raise DeliveryError("read-back scheduled date mismatch")
    if event.get("name") != workout["name"]:
        raise DeliveryError("read-back workout name mismatch")
    if str(event.get("description", "")).strip() != workout["description"].strip():
        raise DeliveryError("read-back workout description mismatch")
    if workout.get("sport") != "running":
        # Intervals echoes a workout_doc container for every calendar entry, carrying
        # the description and no steps. The container is not the claim; steps are.
        # Steps coming back would mean the provider parsed the description into a
        # structure this path never delivered, which is the structured delivery of that
        # sport it must not imply.
        document = event.get("workout_doc")
        steps = document.get("steps") if isinstance(document, dict) else None
        if steps:
            raise DeliveryError(
                f"read-back {workout.get('sport')} entry unexpectedly carries workout steps"
            )
        return
    document = _mapping(event.get("workout_doc"), "read-back workout_doc")
    steps = document.get("steps")
    if not isinstance(steps, list) or len(steps) != len(workout["steps"]):
        raise DeliveryError("read-back workout step count mismatch")
    resolution = (proposal.get("preview") or {}).get("hr_ceiling_resolution")
    for index, expected in enumerate(workout["steps"]):
        _verify_step(expected, steps[index], f"workout_doc.steps[{index}]", resolution)


class _NullJournal:
    """What a delivery writes down when it has no store to write down to.

    ``publish_delivery`` is callable without a state directory (its own tests do it), and
    a caller with no store has nothing to lose or recover. Every caller that *can* reach a
    store passes ``_AttemptJournal`` instead, and that is the only path the product uses.
    """

    def record(self, session_id: str, state: str, **fields: Any) -> None:
        return None


class _AttemptJournal:
    """The durable record of what one attempt has already told Intervals.

    Written on both sides of every mutating call rather than after verification: the
    external effect happens at the write, so a journal that only knows about verified
    effects cannot describe the failure it exists for (archived issue #121).
    """

    def __init__(self, state_dir: Any, attempt_id: str):
        self.state_dir = state_dir
        self.attempt_id = attempt_id

    def record(self, session_id: str, state: str, **fields: Any) -> None:
        record_delivery_attempt_operation(
            self.state_dir,
            attempt_id=self.attempt_id,
            session_id=session_id,
            state=state,
            **fields,
        )


def _refuse_pace_the_provider_would_strip(
    proposal: dict[str, Any], transport: WorkoutTransport
) -> None:
    """Refuse a pace write Intervals would accept and then export without its target.

    Blocking validator, per AGENTS.md 6:
      invariant/harm -- a pace workout is the pace. Intervals parses an absolute pace
        range correctly and stores it, but drops it when it forwards the workout onward
        if the athlete's Run threshold pace is unset: the watch receives the right
        distances with `No Target`, and the athlete finds out mid-session. Reported live
        2026-07 (forum thread 130706). Read-back cannot see it -- the provider's own copy
        is correct -- so the export prerequisite is the only place it is visible.
      why a warning is insufficient -- the product would report `intervals_accepted`,
        which would be true, next to a plan whose whole point did not arrive. The fix is
        one narrow setting correction, after which every future delivery is right;
        a warning attached to a success is the shape of claim this product refuses.
      valid workflows kept -- open-target runs, heart-rate-ceiling runs and strength
        entries never reach this check. A pace run reaches it once, and only while the
        setting is missing.
      false-positive cost -- one live settings read immediately before the calendar
        mutation. A missing or unreadable prerequisite blocks; the confirmed settings
        reconciliation normally made it true before this final guard is reached.

    This provider setting is not a second PlanState truth. The plan's measured baseline
    remains the evidence; a missing provider prerequisite is narrowly corrected from it
    in the same confirmed delivery set, then this guard proves the prerequisite is live.
    """
    if not _contains_pace_target(proposal["workout"].get("steps") or []):
        return
    observed, threshold_pace = transport.run_threshold_pace()
    if not observed:
        raise DeliveryError(
            "Intervals Run settings could not be read immediately before publishing a "
            "pace workout; reconnect Intervals with Settings access and retry the same "
            "confirmed delivery"
        )
    if _is_positive_number(threshold_pace):
        return
    raise DeliveryError(
        f"session {proposal['session_id']} prescribes a pace target, and this Intervals "
        "account has no Run threshold pace set. Intervals would accept the workout and "
        "then export it without its pace target, so the watch would show the distances "
        "with no target at all. Preview again so the missing provider prerequisite can "
        "be included in the same confirmed delivery."
    )


def _same_threshold_pace(left: Any, right: Any) -> bool:
    return _is_positive_number(left) and _is_positive_number(right) and abs(
        float(left) - float(right)
    ) <= 0.000001


def _apply_confirmed_settings_changes(
    proposal_set: dict[str, Any], transport: WorkoutTransport
) -> list[dict[str, Any]]:
    """Converge the set's confirmed provider prerequisite before any calendar write.

    Each mutation is narrow, idempotent and followed by a live read-back. A value that
    became populated with something else after preview is never overwritten: the athlete
    must see and confirm a fresh set. The only retry shortcut is the provider already
    holding the exact confirmed value.
    """
    results: list[dict[str, Any]] = []
    for change in proposal_set.get("settings_changes", []):
        current_settings = transport.require_run_sport_settings()
        current = current_settings.get("threshold_pace") if current_settings else None
        proposed = change["proposed"]
        if _same_threshold_pace(current, proposed):
            operation = "already_current"
        elif _is_positive_number(current):
            raise DeliveryError(
                "Intervals Run threshold pace changed after the delivery preview; preview "
                "again so the current setting is shown before anything is written"
            )
        else:
            readback = transport.update_run_sport_settings({"threshold_pace": proposed})
            readback_value = readback.get("threshold_pace") if readback else None
            if not _same_threshold_pace(readback_value, proposed):
                raise DeliveryError(
                    "Intervals did not retain the confirmed Run threshold pace after the "
                    "settings update; no workout was published"
                )
            current = readback_value
            operation = "updated"
        results.append(
            {
                "sport": "Run",
                "field": "threshold_pace",
                "value": current,
                "seconds_per_km": change["proposed_seconds_per_km"],
                "operation": operation,
                "verified": True,
            }
        )
    return results


def _confirmed_run_threshold_hr(
    proposal: dict[str, Any], transport: WorkoutTransport
) -> int | None:
    """Re-read the threshold HR the confirmed preview resolved against, and require it.

    The athlete confirmed a bpm ceiling, not a percentage. That number is only true while
    the account's Run threshold HR is the one the preview read: change it between preview
    and confirmation and the same `86% LTHR` resolves somewhere else. Rather than deliver
    a percentage whose meaning moved, this fails and asks for a fresh preview -- the same
    stance the plan-version and session-content checks above it take.

    Returns ``None`` when the proposal carries no ceiling, which is every other workout.
    """
    resolution = (proposal.get("preview") or {}).get("hr_ceiling_resolution")
    if not resolution:
        return None
    confirmed = resolution["run_threshold_hr"]
    observed, current = transport.run_threshold_hr()
    if not observed:
        raise DeliveryError(_MISSING_RUN_THRESHOLD_HR)
    if isinstance(current, bool) or not isinstance(current, int) or current < 1:
        raise DeliveryError(_MISSING_RUN_THRESHOLD_HR)
    if current != confirmed:
        raise DeliveryError(
            f"this Intervals account's Run threshold HR changed from {confirmed} to "
            f"{current} after the preview was confirmed, so the confirmed ceiling of "
            f"{resolution['resolved_ceiling_bpm']}bpm is no longer what would be "
            "delivered; preview and confirm this workout again"
        )
    return current


def _write_and_verify(
    proposal: dict[str, Any],
    *,
    transport: WorkoutTransport,
    journal: Any,
    event_id: str | None,
) -> tuple[str, dict[str, Any]]:
    """Write the approved payload to Intervals and read it back exactly.

    Every state this can stop in is journalled before the call that could stop there, so
    the store never has to infer from "no receipt" that nothing happened:
    ``mutation_started`` before the request (a process that dies inside it leaves that),
    ``mutated_unverified`` the moment Intervals answers with an id, and only then the
    read-back that may fail.
    """
    session_id = proposal["session_id"]
    journal.record(
        session_id,
        "mutation_started",
        external_id=event_id,
        detail="writing the approved workout to Intervals",
    )
    result = transport.bulk_upsert(_provider_payload(proposal))
    if len(result) != 1 or result[0].get("id") is None:
        # The provider answered something this code cannot read as one written event, so
        # whether it wrote one is unknown -- which is exactly what stays journalled.
        journal.record(
            session_id,
            "mutated_unverified",
            detail="Intervals did not return exactly one written event id",
        )
        raise DeliveryError("Intervals did not return exactly one written event id")
    written_id = str(result[0]["id"])
    journal.record(
        session_id,
        "mutated_unverified",
        external_id=written_id,
        detail="Intervals accepted the write; the read-back has not been verified",
    )
    if event_id is not None and written_id != event_id:
        raise DeliveryError("Intervals upsert changed the owned event id")
    readback = transport.get_event(written_id)
    try:
        verify_readback(proposal, readback, written_id)
    except DeliveryError as exc:
        # The write already happened. Failing closed keeps the state honest, but the
        # event stays on the athlete's calendar until something removes or corrects it
        # (archived issue #75), so the failure has to say which event that is -- and the journal
        # keeps saying it after this process is gone.
        journal.record(session_id, "mutated_unverified", external_id=written_id, detail=str(exc))
        raise DeliveryError(
            f"{exc}; Intervals event {written_id} was written on "
            f"{proposal['workout']['scheduled_date']} and does not match the approved "
            "workout -- retry this same approved delivery, which rewrites this same "
            "event, or withdraw it"
        ) from exc
    return written_id, readback


def publish_delivery(
    proposal: dict[str, Any],
    approval: dict[str, Any],
    *,
    load_current_plan: Callable[[], dict[str, Any]],
    transport: WorkoutTransport,
    now: dt.datetime | None = None,
    journal: Any | None = None,
    known_event_id: str | None = None,
    accept_plan_versions: set[int] | None = None,
) -> dict[str, Any]:
    """Write or reuse one owned event and return a receipt only after exact read-back.

    This is also the retry path. Nothing here assumes it runs first: it asks Intervals what
    it holds under this product's marker before writing anything, so an operation the
    journal left ``mutation_started`` or ``mutated_unverified`` converges here -- verified
    if the provider already holds the approved content, overwritten in place if it holds
    something else, written fresh if the earlier mutation never landed. The upsert is keyed
    on the owned marker, so no branch can produce a second event.

    ``known_event_id`` is what the journal recorded for an unresolved mutation. It is only
    consulted when the day's list shows no owned event -- the one case where "the write did
    not land" and "the event moved" look identical from the list alone.

    ``accept_plan_versions`` widens the stale-preview refusal to the versions this attempt
    itself committed. Nothing else can move the plan while the reservation is open, and the
    session's own content hash is still checked exactly.
    """
    journal = journal if journal is not None else _NullJournal()
    _validate_approval(proposal, approval)
    current = load_current_plan()
    _current_plan_is_valid(current)
    if current.get("plan_id") != proposal.get("plan_id"):
        raise DeliveryError("current plan_id changed after preview")
    accepted = accept_plan_versions or {proposal["plan_version"]}
    if current.get("version") not in accepted:
        raise DeliveryError("current PlanState version changed after preview")
    session = _plan_session(current, proposal["session_id"])
    if session_content_hash(session) != proposal.get("session_content_hash"):
        raise DeliveryError("selected current session changed after preview")
    execution = session.get("execution") if isinstance(session.get("execution"), dict) else {}
    if execution.get("publish_supported") is not True:
        raise DeliveryError("selected session no longer supports publishing")
    if owned_external_id_for(current, proposal["session_id"]) != proposal.get(
        "owned_external_id"
    ):
        # The marker is the only field of an approved item that reaches Intervals
        # without being re-derived from the plan first, and it is the field the whole
        # of this boundary's deduplication rests on: an event written under a marker
        # `owned_external_id_for` will never produce again is an event this product can
        # neither find, update, nor withdraw. Its content is checked twice above and
        # would still land, correctly, at an address nothing can reach.
        #
        # Re-derived here rather than trusted, for the same reason `session_content_hash`
        # and the workout itself are: what a confirmation binds is what the athlete saw,
        # and what reaches the provider has to be what the current plan says.
        raise DeliveryError(
            "approved product-owned external_id is not the one this plan derives for "
            f"{proposal['session_id']}"
        )
    run_threshold_hr = _confirmed_run_threshold_hr(proposal, transport)
    if _workout_from_session(session, run_threshold_hr) != proposal.get("workout"):
        raise DeliveryError("approved workout is not the selected current PlanState workout")

    listed = transport.list_events(proposal["workout"]["scheduled_date"])
    owned = [event for event in listed if event.get("external_id") == proposal["owned_external_id"]]
    if len(owned) > 1:
        raise DeliveryError("multiple Intervals events carry this product-owned external_id")

    operation = "upserted"
    event_id: str | None = None
    existing: dict[str, Any] | None = None
    if owned:
        event_id = str(owned[0].get("id") or "") or None
        if event_id is None:
            raise DeliveryError("owned Intervals event has no id")
        if known_event_id is not None and known_event_id != event_id:
            # Two events carry this marker and the day's list shows only one of them: the
            # journal remembers an id this list does not. Overwriting the one in front of
            # us would leave the other on the calendar, which is the duplicate this whole
            # boundary exists to prevent -- so it refuses and names both.
            raise DeliveryError(
                f"this delivery already wrote Intervals event {known_event_id} for "
                f"{proposal['session_id']}, but {proposal['workout']['scheduled_date']} "
                f"now carries event {event_id} under the same product-owned marker; read "
                "the Intervals calendar and remove the one that should not be there"
            )
        existing = transport.get_event(event_id)
    elif known_event_id is not None:
        # The journal says a mutation may have landed under this id and the day's list does
        # not show it. Only a 404 for that exact id means it is gone (AGENTS.md 3); anything
        # else is still this product's event and is corrected in place, never duplicated.
        found = transport.find_event(known_event_id)
        if found is not None:
            if found.get("external_id") != proposal["owned_external_id"]:
                raise DeliveryError(
                    f"Intervals event {known_event_id} is no longer the product-owned event "
                    f"for {proposal['session_id']}; read the calendar before retrying"
                )
            event_id, existing = known_event_id, found
        else:
            journal.record(
                proposal["session_id"],
                "not_started",
                detail="Intervals does not hold the event this attempt may have written",
            )

    if existing is not None:
        assert event_id is not None
        try:
            verify_readback(proposal, existing, event_id)
        except DeliveryError:
            operation = "updated"
        else:
            operation = "deduplicated_existing"
            readback = existing

    if operation in {"upserted", "updated"}:
        # Checked here rather than at the top, so that it gates a mutation and only a
        # mutation. An event the provider already holds correctly still verifies and still
        # converges an unresolved attempt while the setting is missing; what is refused is
        # putting a new pace target somewhere it would arrive stripped.
        _refuse_pace_the_provider_would_strip(proposal, transport)
        event_id, readback = _write_and_verify(
            proposal, transport=transport, journal=journal, event_id=event_id
        )

    assert event_id is not None
    readback_hash = canonical_hash(readback)
    verified_at = _utc_iso(now)
    observation = {
        "plan_id": proposal["plan_id"],
        # The version this observation may be committed against is the one that is current
        # now, not the one the preview was taken under: a resumed attempt may have already
        # committed an earlier item of the same set. Every other binding -- plan, session,
        # exact content -- is unchanged and still checked above.
        "plan_version": current["version"],
        "session_id": proposal["session_id"],
        "session_content_hash": proposal["session_content_hash"],
        "external_id": event_id,
        "proposal_hash": proposal["proposal_hash"],
        "readback_hash": readback_hash,
        "verified_at": verified_at,
    }
    receipt_material = {
        "proposal_hash": proposal["proposal_hash"],
        "external_id": event_id,
        "readback_hash": readback_hash,
    }
    receipt = {
        "status": "passed",
        "delivery_state": "intervals_accepted",
        "operation": operation,
        "owned_external_id": proposal["owned_external_id"],
        "observation": observation,
        "receipt_id": f"delivery-receipt-{canonical_hash(receipt_material)[:24]}",
    }
    journal.record(
        proposal["session_id"],
        "verified",
        external_id=event_id,
        detail=None,
        result=receipt,
    )
    return receipt


def publish_delivery_set(
    proposal_set: dict[str, Any],
    approval: dict[str, Any],
    *,
    load_current_plan: Callable[[], dict[str, Any]],
    transport: WorkoutTransport,
    now: dt.datetime | None = None,
    journal: Any | None = None,
    resolved: set[str] | None = None,
    known_event_ids: dict[str, str] | None = None,
    accept_plan_versions: set[int] | None = None,
) -> dict[str, Any]:
    """Deliver one approved publish set, preserving whatever Intervals already accepted.

    Every item re-reads current state immediately before its own provider write, rather
    than trusting one read taken before the set began: a plan revision committed mid-set
    must fail before the provider is touched, not merely before state advances (#110).

    Intervals offers no transaction across two events, so this does not pretend to one.
    When a later item fails after an earlier one was already written and read back, the
    verified items are returned with ``status: partial`` and the unresolved item is named.
    Collapsing that into an exception would leave the athlete with an event the product
    reports as unpublished. Each item journals its own provider boundary as it crosses it,
    so the record survives this function returning at all.

    ``resolved`` names the sessions a resumed attempt has already recorded in PlanState;
    they are neither re-written nor reported as unresolved.
    """
    _validate_set_approval(proposal_set, approval)
    current = load_current_plan()
    if current.get("plan_id") != proposal_set.get("plan_id"):
        raise DeliveryError("current plan_id changed after publish-set preview")
    accepted_versions = accept_plan_versions or {proposal_set["plan_version"]}
    if current.get("version") not in accepted_versions:
        raise DeliveryError("current PlanState version changed after publish-set preview")

    approved_at = str(approval.get("approved_at", "")).replace("Z", "+00:00")
    try:
        approval_time = dt.datetime.fromisoformat(approved_at)
    except ValueError as exc:
        raise DeliveryError("delivery set approval approved_at is invalid") from exc

    for change in proposal_set.get("settings_changes", []):
        baseline = (current.get("athlete_baseline") or {}).get(
            "threshold_pace_sec_per_km"
        )
        if baseline != change["proposed_seconds_per_km"]:
            raise DeliveryError(
                "the confirmed Run threshold pace is not the current PlanState baseline; "
                "preview again before writing any setting"
            )

    # The same fully validated approval covers both the narrow provider prerequisite and
    # the workouts. Reconcile it before the first calendar write, and read it back before
    # continuing.
    settings_changes = _apply_confirmed_settings_changes(proposal_set, transport)
    receipts: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    already = resolved or set()
    items = [item for item in proposal_set["items"] if item["session_id"] not in already]
    for index, proposal in enumerate(items):
        derived_approval = approve_delivery_proposal(
            proposal,
            approved_by=approval.get("approved_by", ""),
            approved_at=approval_time,
        )
        try:
            receipt = publish_delivery(
                proposal,
                derived_approval,
                load_current_plan=load_current_plan,
                transport=transport,
                now=now,
                journal=journal,
                known_event_id=(known_event_ids or {}).get(proposal["session_id"]),
                accept_plan_versions=accepted_versions,
            )
        except DeliveryError as exc:
            if not receipts and not already:
                # Nothing has been accepted for this set at all -- not in this call, not in
                # an earlier one. There is nothing to preserve and nothing to report, so
                # this stays the all-or-nothing failure it has always been. Whatever the
                # provider may already hold is in the journal, not in this return value.
                raise
            unresolved = [
                {
                    "session_id": item["session_id"],
                    "scheduled_date": item["workout"]["scheduled_date"],
                    "error": str(exc) if position == index else "not attempted",
                }
                for position, item in enumerate(items)
                if position >= index
            ]
            break
        receipts.append(receipt)
    receipt_material = {
        "proposal_hash": proposal_set["proposal_hash"],
        "item_receipts": [receipt["receipt_id"] for receipt in receipts],
    }
    return {
        "status": "partial" if unresolved else "passed",
        "delivery_state": "intervals_accepted",
        "proposal_hash": proposal_set["proposal_hash"],
        "settings_changes": settings_changes,
        "item_receipts": receipts,
        "observations": [receipt["observation"] for receipt in receipts],
        "unresolved": unresolved,
        "receipt_id": f"delivery-set-receipt-{canonical_hash(receipt_material)[:24]}",
    }


def _sessions_by_id(plan: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        session["session_id"]: session
        for session in (plan.get("week") or {}).get("sessions", [])
        if isinstance(session, dict) and isinstance(session.get("session_id"), str)
    }


def _operation_is_recorded(
    sessions: dict[str, dict[str, Any]], operation: dict[str, Any]
) -> bool:
    """Does current PlanState already say what this journalled provider effect says?

    Both shapes an attempt journals: a delivery, whose session now carries the event id
    Intervals accepted, and a withdrawal, whose session no longer carries the superseded
    event at all.
    """
    execution = (sessions.get(operation["session_id"]) or {}).get("execution") or {}
    if operation["operation"] == "delete":
        return execution.get("superseded_external_id") != operation.get("external_id")
    return (
        execution.get("delivery_state") == "intervals_accepted"
        and execution.get("external_id") == operation.get("external_id")
    )


def _reconcile_attempt(state_dir: Any, attempt: dict[str, Any]) -> dict[str, Any]:
    """Re-derive each journalled operation's state from what PlanState actually records.

    Two directions, and both are real. An operation the journal calls ``verified`` may
    already be recorded, because a process can die between the commit and the mark -- that
    retry has nothing left to do and must not be told the plan moved (archived issue #121). An
    operation the journal calls ``recorded`` may not be, if the store it was recorded
    against is no longer the store in front of us -- so it goes back to being an
    unverified provider effect and is converged against Intervals again.

    Only the plan is consulted here. Nothing in this function talks to the provider.
    """
    operations = attempt["operations"]
    if all(operation["state"] in {"not_started"} for operation in operations):
        return attempt
    sessions = _sessions_by_id(read_current_plan(state_dir)["current_plan"])
    for operation in operations:
        if operation["state"] == "verified" and _operation_is_recorded(sessions, operation):
            attempt = record_delivery_attempt_operation(
                state_dir,
                attempt_id=attempt["attempt_id"],
                session_id=operation["session_id"],
                state="recorded",
                detail="the plan already records this delivery",
            )
        elif operation["state"] == "recorded" and not _operation_is_recorded(sessions, operation):
            attempt = record_delivery_attempt_operation(
                state_dir,
                attempt_id=attempt["attempt_id"],
                session_id=operation["session_id"],
                state="mutated_unverified",
                detail="the plan no longer records this delivery; verifying it again",
            )
    return attempt


def _accept_plan_versions(attempt: dict[str, Any]) -> set[int]:
    """Which current plan versions this attempt may still publish against.

    The version it was bound to, plus whatever version its own recording produced. Nothing
    else can move the plan while the reservation is open, so this stays exact rather than
    becoming "any version at least as new as the preview".
    """
    versions = {attempt["plan_version"]}
    if attempt["recorded_plan_version"] is not None:
        versions.add(attempt["recorded_plan_version"])
    return versions


def _open_attempt(
    state_dir: Any,
    *,
    kind: str,
    proposal_set: dict[str, Any],
    operations: list[dict[str, Any]],
) -> dict[str, Any]:
    """Reserve the store for this set, or rejoin the reservation it exists to finish.

    A set carrying ``resumes_attempt_id`` was derived to complete a reservation this
    store is already holding, and it is opened under *that* reservation's identity
    rather than its own. The two cannot be the same value -- a set hashes its own
    creation instant, so re-deriving one an hour later is a different set of the same
    content -- and using the new hash would refuse the reservation instead of rejoining
    it, which is the whole failure a conversation that lost its proposal runs into
    (issue #272).

    **What that costs, stated rather than glossed.** Three of the five values
    ``open_delivery_attempt`` matches on -- the hash, the plan and the version -- come
    from the reservation itself on this path, so they compare a value with itself. The
    checks that still bite are the two that do not: the direction and the exact session
    list. Everything else that would have been caught there is caught elsewhere and has
    to be, because it is no longer caught here: the plan, its version and every field of
    every workout are re-derived and compared inside ``publish_owned_workout``, the
    product-owned marker included.

    What may not be resumed this way is anything else: an id naming no open reservation,
    one whose sessions differ, or one whose reservation is a *different* reservation
    that happens to carry the same id. That last is why ``resumes_opened_at`` exists --
    an ``attempt_id`` is a content hash, so abandoning a reservation and confirming the
    same delivery again produces a second one with the same id.
    """
    proposal_hash = proposal_set["proposal_hash"]
    resumes = proposal_set.get("resumes_attempt_id")
    if isinstance(resumes, str) and resumes:
        open_attempt = pending_delivery_attempt(state_dir)
        if open_attempt is None or open_attempt["attempt_id"] != resumes:
            raise DeliveryError(
                f"this set says it finishes delivery reservation {resumes}, which this "
                "account is not holding; read the session again for the reservation it "
                "does hold"
            )
        if proposal_set.get("resumes_opened_at") != open_attempt["opened_at"]:
            raise DeliveryError(
                f"this set finishes a delivery reservation opened at "
                f"{proposal_set.get('resumes_opened_at')}, and the one this account "
                f"holds under {resumes} was opened at {open_attempt['opened_at']}; the "
                "earlier one was abandoned, so this approval does not carry to the "
                "current delivery -- preview it again"
            )
        # The reservation's own binding, not the re-derived set's. They differ by
        # exactly what this reservation itself committed: recording the session that
        # landed moved the plan one version, and a fence permits no other move.
        plan_id = open_attempt["plan_id"]
        plan_version = open_attempt["plan_version"]
        proposal_hash = open_attempt["proposal_hash"]
    else:
        plan_id = proposal_set["plan_id"]
        plan_version = proposal_set["plan_version"]
    try:
        return open_delivery_attempt(
            state_dir,
            kind=kind,
            plan_id=plan_id,
            plan_version=plan_version,
            proposal_hash=proposal_hash,
            operations=operations,
        )
    except StateStoreError as exc:
        details = exc.details if isinstance(exc.details, dict) else {}
        if details.get("kind") != "stale_plan_binding":
            raise
        # The plan moved between the preview and this confirmation. That is a delivery
        # boundary refusal -- re-preview against the current plan -- not a broken store.
        raise DeliveryError(str(exc)) from exc


def _release_if_untouched(state_dir: Any, attempt_id: str) -> None:
    """Release a reservation an interrupted run left protecting nothing.

    Reached only from an exception that is not a delivery refusal -- a crash, a killed
    transport, a bug. The journal decides, not the exception: an operation that reached
    the provider keeps the reservation, and one that never did must not fence the
    athlete's next plan change behind a delivery that did not happen.
    """
    try:
        attempt = pending_delivery_attempt(state_dir)
    except StateStoreError:
        # Never mask the exception that brought us here with one about the journal.
        return
    if (
        attempt is not None
        and attempt["attempt_id"] == attempt_id
        and not unresolved_delivery_operations(attempt)
    ):
        close_delivery_attempt(state_dir, attempt_id=attempt_id)


def _clone_provider_failure(failure: BaseException, message: str) -> BaseException:
    """Re-raise the same class so a 401 stays a 401 after the reservation is named."""
    if isinstance(failure, ProviderError):
        return type(failure)(
            message,
            details=failure.details,
            upstream_status=failure.upstream_status,
            retry_after_seconds=failure.retry_after_seconds,
            retry_after_raw=failure.retry_after_raw,
        )
    return DeliveryError(message)


def _settle_attempt(
    state_dir: Any,
    attempt: dict[str, Any],
    *,
    failure: BaseException | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Close the reservation only when nothing about it is outstanding, and say why not.

    This is the fix archived issue #121 asks for, in one place: the reservation is released on the
    journal's own account of what Intervals may hold, never on "this run produced no
    verified receipt". A run that wrote an event and failed its read-back produces no
    receipt and must keep the reservation; a run that never reached the provider produces
    no receipt and must release it.
    """
    outstanding = unresolved_delivery_operations(attempt)
    if not outstanding:
        close_delivery_attempt(state_dir, attempt_id=attempt["attempt_id"])
    if failure is not None and outstanding:
        suffix = (
            f"delivery attempt {attempt['attempt_id']} stays open and holds "
            "unreconciled Intervals effects -- retry this same approved set to converge "
            "them, or read the Intervals calendar and run clear-delivery-attempt"
        )
        if isinstance(failure, ProviderAuthError):
            suffix = (
                f"delivery attempt {attempt['attempt_id']} stays open and holds "
                "unreconciled Intervals effects -- reconnect Intervals, then retry this "
                "same approved set; do not prepare a new delivery set"
            )
        raise _clone_provider_failure(failure, f"{failure}; {suffix}") from failure
    if failure is not None:
        raise failure
    return attempt, outstanding


def _recorded_results(
    attempt: dict[str, Any], session_ids: list[str]
) -> list[dict[str, Any]]:
    """The journalled result of every recorded operation, in the set's own order.

    The journal is keyed by session, so it has no opinion about order. The receipt does:
    the athlete reads it as the set they confirmed, which is ordered by day.
    """
    operations = {operation["session_id"]: operation for operation in attempt["operations"]}
    return [
        operations[session_id]["result"]
        for session_id in session_ids
        if operations[session_id]["state"] == "recorded" and operations[session_id]["result"]
    ]


def _committable(
    state_dir: Any, attempt: dict[str, Any], *, field: str
) -> list[dict[str, Any]]:
    """The verified results this store may commit right now.

    A result verified against a plan version that is no longer current cannot be committed
    -- the store refuses it, correctly. Rather than letting that refusal fail the whole
    call, such an operation stays unresolved, keeps the reservation open, and is verified
    again against the current version on the next retry.
    """
    current_version = read_current_plan(state_dir)["current_version"]
    return [
        operation["result"][field]
        for operation in attempt["operations"]
        if operation["state"] == "verified"
        and operation["result"]
        and operation["result"][field]["plan_version"] == current_version
    ]


def _derived_state_update(
    state_dir: Any, attempt: dict[str, Any], *, policy: str, key: str
) -> dict[str, Any]:
    """What the store would have said, for an attempt whose commit already happened.

    The interruption this answers is narrow and real: `apply_delivery_observations`
    committed, the process died before the reservation was released, and the retry arrives
    with everything already true. Re-running the provider write would be wrong and
    re-committing is impossible, so the retry reports the success that exists instead of a
    stale-version failure it would have to invent.
    """
    current = read_current_plan(state_dir)
    recorded = [
        operation for operation in attempt["operations"] if operation["state"] == "recorded"
    ]
    return {
        "status": "passed",
        "idempotent_replay": True,
        "plan_id": current["plan_id"],
        "current_version": current["current_version"],
        "event_count": current["event_count"],
        "session_ids": [operation["session_id"] for operation in recorded],
        key: [operation["external_id"] for operation in recorded],
        "policy": policy,
    }


def deliver_approved_set(
    state_dir: Any,
    proposal_set: dict[str, Any],
    approval: dict[str, Any],
    *,
    transport: WorkoutTransport,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Reserve, publish, record: the one delivery boundary the CLI and the gateway share.

    The reservation is taken before the first provider write and released only once every
    operation it journalled is settled, so a plan change cannot land in the middle of a
    set, an older checkout meeting a newer writer contract writes nothing to Intervals at
    all, and an interruption anywhere leaves the operation, the product-owned marker and
    the provider event id on disk.

    Retrying is the same call with the same approved set. It converges rather than
    repeats: operations the plan already records are skipped, operations Intervals may
    hold are re-read and either verified or overwritten in place, and operations that
    never reached the provider are written for the first time.
    """
    items = proposal_set.get("items")
    if not isinstance(items, list) or not items:
        raise DeliveryError("delivery set must contain at least one proposal")
    attempt = _open_attempt(
        state_dir,
        kind="delivery",
        proposal_set=proposal_set,
        operations=[
            {
                "session_id": str(item["session_id"]),
                "operation": "upsert",
                "owned_external_id": item["owned_external_id"],
                "scheduled_date": item["workout"]["scheduled_date"],
            }
            for item in items
        ],
    )
    attempt_id = attempt["attempt_id"]
    attempt = _reconcile_attempt(state_dir, attempt)
    journal = _AttemptJournal(state_dir, attempt_id)

    failure: BaseException | None = None
    result: dict[str, Any] | None = None
    try:
        result = publish_delivery_set(
            proposal_set,
            approval,
            load_current_plan=lambda: read_current_plan(state_dir)["current_plan"],
            transport=transport,
            now=now,
            journal=journal,
            resolved={
                operation["session_id"]
                for operation in attempt["operations"]
                if operation["state"] == "recorded"
            },
            known_event_ids={
                operation["session_id"]: operation["external_id"]
                for operation in attempt["operations"]
                if operation["state"] in {"mutation_started", "mutated_unverified"}
                and operation["external_id"]
            },
            accept_plan_versions=_accept_plan_versions(attempt),
        )
    except (DeliveryError, ProviderError) as exc:
        failure = exc
    except Exception:
        _release_if_untouched(state_dir, attempt_id)
        raise
    attempt = pending_delivery_attempt(state_dir) or attempt

    observations = _committable(state_dir, attempt, field="observation")
    state_update: dict[str, Any] | None = None
    if observations:
        state_update = apply_delivery_observations(
            state_dir, observations=observations, attempt_id=attempt_id
        )
        attempt = mark_delivery_attempt_recorded(
            state_dir,
            attempt_id=attempt_id,
            session_ids=[observation["session_id"] for observation in observations],
            plan_version=state_update["current_version"],
        )

    attempt, outstanding = _settle_attempt(state_dir, attempt, failure=failure)
    # What this delivery has achieved is what the journal says it recorded -- across every
    # run of this attempt, not only this one. A retry that finished the set reports the
    # whole set, and a retry that had nothing left to do reports the same success the
    # interrupted run would have reported.
    receipts = _recorded_results(attempt, [item["session_id"] for item in items])
    unresolved = (result or {}).get("unresolved") or []
    if state_update is None:
        state_update = _derived_state_update(
            state_dir, attempt, policy="verified_intervals_delivery", key="external_ids"
        )
    return {
        "status": "partial" if unresolved else "passed",
        "delivery_state": "intervals_accepted",
        "proposal_hash": proposal_set["proposal_hash"],
        "settings_changes": (result or {}).get("settings_changes", []),
        "item_receipts": receipts,
        "observations": [receipt["observation"] for receipt in receipts],
        "unresolved": unresolved,
        "receipt_id": "delivery-set-receipt-"
        + canonical_hash(
            {
                "proposal_hash": proposal_set["proposal_hash"],
                "item_receipts": [receipt["receipt_id"] for receipt in receipts],
            }
        )[:24],
        "attempt_id": attempt_id,
        "attempt_open": bool(outstanding),
        "state_update": state_update,
    }


# --------------------------------------------------------------------------------------
# Withdrawing a superseded event (archived issue #113)
# --------------------------------------------------------------------------------------


WITHDRAWAL_SET_SCHEMA_VERSION = "1.0"

# How far either side of the plan's own week to look for a product-owned event. The
# marker does not encode a date, so a session that moved is still found; the window is
# bounded rather than open-ended, and only events carrying this product's marker are ever
# touched inside it.
_WITHDRAWAL_SEARCH_MARGIN_DAYS = 7


def _week_search_range(plan: dict[str, Any]) -> tuple[str, str]:
    start = (plan.get("week") or {}).get("start")
    try:
        first = dt.date.fromisoformat(str(start))
    except ValueError as exc:
        raise DeliveryError("current plan has no usable week start") from exc
    return (
        (first - dt.timedelta(days=_WITHDRAWAL_SEARCH_MARGIN_DAYS)).isoformat(),
        (first + dt.timedelta(days=6 + _WITHDRAWAL_SEARCH_MARGIN_DAYS)).isoformat(),
    )


def event_identity(event: dict[str, Any]) -> str:
    """Hash the fields that decide whether this is still the same calendar entry.

    Its date, its name, and the text it carries -- the three an athlete reads off the
    calendar. Hashed rather than kept, because the preview only has to prove the event
    did not change between being shown and being deleted; what it shows for recognition
    is the date and the name themselves.
    """
    return canonical_hash(
        {
            "start_date_local": str(event.get("start_date_local", ""))[:10],
            "name": event.get("name"),
            "description": str(event.get("description", "")).strip(),
        }
    )


def _observe_superseded_event(
    read_event: Callable[[str], dict[str, Any] | None],
    *,
    session_id: str,
    event_id: str,
    owned_external_id: str,
) -> dict[str, Any]:
    """Read the event this withdrawal would delete, as the athlete would see it.

    Absence is a legitimate answer and stays one: an event already gone is still
    confirmed and recorded, which is what makes a retried withdrawal converge. It comes
    from the exact-id lookup alone -- ``find_event`` returns ``None`` only for a 404, so
    "I could not look" never arrives here as "it is gone".

    An event at that id which this product does not own is refused here rather than
    previewed, because there is no version of this confirmation the athlete could safely
    give: the id is recorded in their own PlanState, so an id now naming somebody else's
    entry means the record and the calendar disagree about what it points at.
    """
    event = read_event(event_id)
    if event is None:
        return {"present": False, "event_id": event_id}
    if event.get("external_id") != owned_external_id:
        raise DeliveryError(
            f"Intervals event {event_id} is not the product-owned event for "
            f"{session_id}; nothing about it is previewed or removed"
        )
    return {
        "present": True,
        "event_id": event_id,
        "scheduled_date": str(event.get("start_date_local", ""))[:10],
        "name": event.get("name"),
        "identity": event_identity(event),
    }


def prepare_withdrawal_set(
    current_plan: dict[str, Any],
    selected_session_ids: list[str],
    *,
    read_event: Callable[[str], dict[str, Any] | None],
    now: dt.datetime | None = None,
    target_account: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Bind the exact provider events a confirmed change left contradicting the plan.

    There is deliberately no ``resumes_attempt_id`` here, unlike a delivery set.
    Recording a withdrawal removes ``superseded_external_id`` from the session it
    withdrew, so a partly completed one cannot be re-derived: the plan no longer says
    which event the finished half was pointing at. Withdrawing what is left is an
    ordinary preview of the sessions that still carry one, and it is its own set.

    Withdrawal is only ever offered for an event PlanState already records as superseded.
    A session whose current content is still the delivered content is not withdrawn; it is
    changed first, which is what makes the event superseded in the first place.

    ``read_event`` is why this is not a pure function of PlanState: the plan knows which
    event id was superseded, and nothing else about it. It does not know what date that
    event sits on -- after a move, the session's own date is the *new* one, while the
    event still sits on the old one -- nor what it is called. An athlete confirming a
    deletion has to be shown the thing being deleted, so the event itself is read here,
    and what is read is bound into the set: ``proposal_hash`` covers these fields like
    every other, and the withdrawal refuses if the event has changed since.

    ``target_account`` binds which provider account the deletion is confirmed against, on
    the same terms as ``prepare_delivery_set``: deleting from the wrong calendar is the
    same mistake as writing to it.
    """
    _current_plan_is_valid(current_plan)
    if not isinstance(selected_session_ids, list) or not selected_session_ids:
        raise DeliveryError("withdrawal set must contain at least one session_id")
    created_at = now or dt.datetime.now(dt.timezone.utc)
    items: list[dict[str, Any]] = []
    for session_id in selected_session_ids:
        session = _plan_session(current_plan, session_id)
        execution = session.get("execution") if isinstance(session.get("execution"), dict) else {}
        superseded = execution.get("superseded_external_id")
        if not isinstance(superseded, str) or not superseded.strip():
            raise DeliveryError(
                f"session {session_id} holds no superseded Intervals event to withdraw"
            )
        owned = owned_external_id_for(current_plan, session["session_id"])
        items.append(
            {
                "session_id": session["session_id"],
                "scheduled_date": session["scheduled_date"],
                "superseded_external_id": superseded,
                "owned_external_id": owned,
                # What the calendar actually holds at that id right now, which is the
                # only description of the thing being deleted that is not a guess made
                # from the plan.
                "observed_event": _observe_superseded_event(
                    read_event,
                    session_id=session["session_id"],
                    event_id=superseded,
                    owned_external_id=owned,
                ),
            }
        )
    items.sort(key=lambda item: (item["scheduled_date"], item["session_id"]))
    if len({item["session_id"] for item in items}) != len(items):
        raise DeliveryError("withdrawal set contains the same session_id more than once")
    proposal_set: dict[str, Any] = {
        "schema_version": WITHDRAWAL_SET_SCHEMA_VERSION,
        "direction": WITHDRAW_DIRECTION,
        "proposal_id": "withdrawal-set-"
        + canonical_hash([item["superseded_external_id"] for item in items])[:20],
        "plan_id": current_plan["plan_id"],
        "plan_version": current_plan["version"],
        "items": items,
        "created_at": _utc_iso(created_at),
        "state": "AWAITING_CONFIRMATION",
    }
    if target_account is not None:
        proposal_set["target_account"] = _account_binding(target_account, "withdrawal set")
    proposal_set["proposal_hash"] = _set_hash(proposal_set)
    return proposal_set


def _validate_withdrawal_set(proposal_set: dict[str, Any]) -> None:
    _exact_keys(
        proposal_set,
        {
            "schema_version", "direction", "proposal_id", "proposal_hash", "plan_id",
            "plan_version", "items", "created_at", "state",
        },
        {"target_account"},
        "withdrawal set",
    )
    if "target_account" in proposal_set:
        _account_binding(proposal_set["target_account"], "withdrawal set")
    if proposal_set.get("schema_version") != WITHDRAWAL_SET_SCHEMA_VERSION:
        raise DeliveryError("withdrawal set schema_version is unsupported")
    if proposal_set.get("direction") != WITHDRAW_DIRECTION:
        raise DeliveryError("withdrawal set direction is not a withdrawal")
    if proposal_set.get("state") != "AWAITING_CONFIRMATION":
        raise DeliveryError("withdrawal set is not awaiting confirmation")
    items = proposal_set.get("items")
    if not isinstance(items, list) or not items:
        raise DeliveryError("withdrawal set must contain at least one item")
    for item in items:
        _exact_keys(
            _mapping(item, "withdrawal set item"),
            {
                "session_id", "scheduled_date", "superseded_external_id",
                "owned_external_id", "observed_event",
            },
            set(),
            "withdrawal set item",
        )
        observed = _mapping(item["observed_event"], "withdrawal set item observed_event")
        if not isinstance(observed.get("present"), bool):
            raise DeliveryError("withdrawal set item must say whether the event was there")
        if observed["present"] and not str(observed.get("identity", "")).strip():
            raise DeliveryError(
                "withdrawal set item observed an event without binding what it looked like"
            )
    if len({item["session_id"] for item in items}) != len(items):
        raise DeliveryError("withdrawal set contains duplicate sessions")
    if proposal_set.get("proposal_hash") != _set_hash(proposal_set):
        raise DeliveryError("withdrawal set content changed after hashing")


def approve_withdrawal_set(
    proposal_set: dict[str, Any],
    *,
    approved_by: str,
    approved_at: dt.datetime | None = None,
) -> dict[str, Any]:
    _validate_withdrawal_set(proposal_set)
    if not isinstance(approved_by, str) or not approved_by.strip():
        raise DeliveryError("approved_by must be non-empty")
    return {
        "schema_version": WITHDRAWAL_SET_SCHEMA_VERSION,
        "direction": WITHDRAW_DIRECTION,
        "approval_id": f"approval-{proposal_set['proposal_hash'][:20]}",
        "proposal_id": proposal_set["proposal_id"],
        "proposal_hash": proposal_set["proposal_hash"],
        "plan_id": proposal_set["plan_id"],
        "plan_version": proposal_set["plan_version"],
        "status": "APPROVED",
        "approved_by": approved_by.strip(),
        "approved_at": _utc_iso(approved_at),
    }


def _validate_withdrawal_approval(proposal_set: dict[str, Any], approval: dict[str, Any]) -> None:
    _validate_withdrawal_set(proposal_set)
    expected = {
        "direction": WITHDRAW_DIRECTION,
        "proposal_id": proposal_set["proposal_id"],
        "proposal_hash": proposal_set["proposal_hash"],
        "plan_id": proposal_set["plan_id"],
        "plan_version": proposal_set["plan_version"],
    }
    if approval.get("schema_version") != WITHDRAWAL_SET_SCHEMA_VERSION:
        raise DeliveryError("withdrawal approval schema_version is unsupported")
    if approval.get("status") != "APPROVED":
        raise DeliveryError("withdrawal approval is not APPROVED")
    for field, value in expected.items():
        if approval.get(field) != value:
            raise DeliveryError(f"withdrawal approval {field} mismatch")


def _owned_matches(
    transport: WorkoutTransport,
    plan: dict[str, Any],
    owned_external_id: str,
) -> list[dict[str, Any]]:
    oldest, newest = _week_search_range(plan)
    listed = transport.list_events_range(oldest, newest)
    return [event for event in listed if event.get("external_id") == owned_external_id]


def withdraw_approved_set(
    state_dir: Any,
    proposal_set: dict[str, Any],
    approval: dict[str, Any],
    *,
    transport: WorkoutTransport,
    now: dt.datetime | None = None,
    today: str | None = None,
) -> dict[str, Any]:
    """Remove the superseded events the athlete confirmed, and verify they are gone.

    Ownership is decided by the product's own marker, never by the recorded numeric id
    alone: an event this product did not write is never deleted, and two events carrying
    the same marker are refused rather than guessed between. A session whose date has
    already passed is not touched at all -- editing a future plan must not delete the
    record of what was actually done.
    """
    _validate_withdrawal_approval(proposal_set, approval)
    items = proposal_set["items"]
    as_of = today or dt.datetime.now(dt.timezone.utc).date().isoformat()
    attempt = _open_attempt(
        state_dir,
        kind="withdrawal",
        proposal_set=proposal_set,
        operations=[
            {
                "session_id": str(item["session_id"]),
                "operation": "delete",
                "owned_external_id": item["owned_external_id"],
                "scheduled_date": item["scheduled_date"],
                "external_id": item["superseded_external_id"],
            }
            for item in items
        ],
    )
    attempt_id = attempt["attempt_id"]
    attempt = _reconcile_attempt(state_dir, attempt)
    journal = _AttemptJournal(state_dir, attempt_id)
    accepted_versions = _accept_plan_versions(attempt)
    already = {
        operation["session_id"]
        for operation in attempt["operations"]
        if operation["state"] == "recorded"
    }

    failure: DeliveryError | None = None
    unresolved: list[dict[str, Any]] = []
    pending = [item for item in items if item["session_id"] not in already]
    for index, item in enumerate(pending):
        try:
            withdrawal = _withdraw_one(
                state_dir,
                item,
                proposal_set=proposal_set,
                transport=transport,
                journal=journal,
                accepted_versions=accepted_versions,
                as_of=as_of,
                now=now,
            )
        except Exception as exc:
            if not isinstance(exc, DeliveryError):
                _release_if_untouched(state_dir, attempt_id)
                raise
            if not already and index == 0:
                # Nothing has been withdrawn for this set at all; the same all-or-nothing
                # failure as before. What the provider may already hold is in the journal.
                failure = exc
                break
            unresolved = [
                {
                    "session_id": remaining["session_id"],
                    "error": str(exc) if position == index else "not attempted",
                }
                for position, remaining in enumerate(pending)
                if position >= index
            ]
            break
        journal.record(
            item["session_id"],
            "verified",
            external_id=withdrawal["withdrawn_external_id"],
            detail=None,
            result={"withdrawal": withdrawal},
        )

    attempt = pending_delivery_attempt(state_dir) or attempt
    withdrawals = _committable(state_dir, attempt, field="withdrawal")
    state_update: dict[str, Any] | None = None
    if withdrawals:
        state_update = apply_delivery_withdrawals(
            state_dir, withdrawals=withdrawals, attempt_id=attempt_id
        )
        attempt = mark_delivery_attempt_recorded(
            state_dir,
            attempt_id=attempt_id,
            session_ids=[withdrawal["session_id"] for withdrawal in withdrawals],
            plan_version=state_update["current_version"],
        )

    attempt, outstanding = _settle_attempt(state_dir, attempt, failure=failure)
    recorded = [
        result["withdrawal"]
        for result in _recorded_results(attempt, [item["session_id"] for item in items])
    ]
    if state_update is None:
        state_update = _derived_state_update(
            state_dir,
            attempt,
            policy="verified_intervals_withdrawal",
            key="withdrawn_external_ids",
        )
    return {
        "status": "partial" if unresolved else "passed",
        "proposal_hash": proposal_set["proposal_hash"],
        "withdrawn": recorded,
        "unresolved": unresolved,
        "attempt_id": attempt_id,
        "attempt_open": bool(outstanding),
        "state_update": state_update,
        "receipt_id": "withdrawal-receipt-"
        + canonical_hash(
            {
                "proposal_hash": proposal_set["proposal_hash"],
                "withdrawn": [item["withdrawn_external_id"] for item in recorded],
            }
        )[:24],
    }


def _confirmation_still_describes_the_event(
    item: dict[str, Any], existing: dict[str, Any] | None
) -> None:
    """Refuse a deletion the athlete confirmed against a calendar entry that has moved on.

    The preview showed a date, a name and the text on the entry. If any of those changed
    between then and now, the entry standing at that id is no longer the one they said
    yes to -- most plainly when they confirmed an *absent* event and something now sits
    there, which is a delete nobody agreed to.

    An event that has since disappeared is the one difference that is not a refusal: it
    is the outcome being asked for, already true, and converging on it is what makes a
    retried withdrawal safe rather than a second delete.
    """
    observed = item["observed_event"]
    if existing is None:
        return
    if not observed.get("present"):
        raise DeliveryError(
            f"Intervals event {item['superseded_external_id']} was absent when this "
            "withdrawal was previewed and is present now; preview it again"
        )
    if event_identity(existing) != observed.get("identity"):
        raise DeliveryError(
            f"Intervals event {item['superseded_external_id']} has changed since this "
            "withdrawal was previewed; preview it again"
        )


def _withdraw_one(
    state_dir: Any,
    item: dict[str, Any],
    *,
    proposal_set: dict[str, Any],
    transport: WorkoutTransport,
    journal: Any,
    accepted_versions: set[int],
    as_of: str,
    now: dt.datetime | None,
) -> dict[str, Any]:
    """Remove one superseded event and prove it is gone, journalling the delete boundary.

    Idempotent by construction, which is what makes the retry safe: an event Intervals no
    longer holds is already withdrawn, so a delete this attempt performed but could not
    confirm converges on the next run without a second delete.
    """
    plan = read_current_plan(state_dir)["current_plan"]
    if plan.get("plan_id") != proposal_set["plan_id"]:
        raise DeliveryError("current plan_id changed after withdrawal preview")
    if plan.get("version") not in accepted_versions:
        raise DeliveryError("current PlanState version changed after withdrawal preview")
    session = _plan_session(plan, item["session_id"])
    execution = session.get("execution") if isinstance(session.get("execution"), dict) else {}
    if execution.get("superseded_external_id") != item["superseded_external_id"]:
        raise DeliveryError(
            f"session {item['session_id']} no longer holds "
            f"{item['superseded_external_id']} as a superseded event"
        )

    if len(_owned_matches(transport, plan, item["owned_external_id"])) > 1:
        raise DeliveryError("multiple Intervals events carry this product-owned external_id")
    # Keyed on the exact event id, not on whether a list happened to mention it: an empty
    # list is also what a provider returns when it cannot answer, and recording that as
    # "the event is gone" is the one thing a withdrawal must never do. Only a 404 for this
    # id is absence.
    event_id = item["superseded_external_id"]
    existing = transport.find_event(event_id)
    _confirmation_still_describes_the_event(item, existing)
    if existing is not None:
        if existing.get("external_id") != item["owned_external_id"]:
            raise DeliveryError(
                f"Intervals event {event_id} is not the product-owned event "
                f"for {item['session_id']}; preview the withdrawal again"
            )
        event_day = str(existing.get("start_date_local", ""))[:10]
        if event_day and event_day < as_of:
            # The event, not the session, is what gets deleted -- and after a move the
            # session's own date is the new one. Checking the session would let a
            # future-dated plan edit remove a past day's record.
            raise DeliveryError(
                f"Intervals event {event_id} is dated {event_day}, which has passed; a "
                "past day's record is never removed by editing a future plan"
            )
        journal.record(
            item["session_id"],
            "mutation_started",
            detail="deleting the superseded Intervals event",
        )
        transport.delete_event(event_id)
        journal.record(
            item["session_id"],
            "mutated_unverified",
            detail="Intervals acknowledged the delete; its absence is not yet verified",
        )
        if transport.find_event(event_id) is not None:
            raise DeliveryError(f"Intervals still holds event {event_id} after the delete")
    return {
        "plan_id": proposal_set["plan_id"],
        "plan_version": plan["version"],
        "session_id": item["session_id"],
        "withdrawn_external_id": item["superseded_external_id"],
        "owned_external_id": item["owned_external_id"],
        "verified_at": _utc_iso(now),
    }
