"""What one read hands the model, out of everything the build assembled (issue #250).

A CoachContext is built whole and stays whole: `validate_bundle` reads all of it, the
proposal binds its bytes, and the retained copy a confirmation names is the same object
it always was. What changed is that the *response* no longer has to be that object.

**What this buys, measured rather than assumed.** A heavy account's whole
CoachContext is 64,521 characters. A day-and-week read is 40,467, a day read 25,701 and
a stored-record correction 11,192. That peak is the thing that has actually broken:
issue #233 recorded a 77,166-character result past a client's own per-result limit, and
#355 a 38.2 KB context the model could not echo back to author against. Neither failure
is visible in an average -- the turn simply does not happen.

**What it does not buy.** Seven blind coaching turns were asked the same questions of the
same evidence, once with everything and once with a declared read plus the freedom to
expand. The whole journey came out **1% larger**, not smaller, because five of the seven
ended up reading every group -- and a journey that reads everything pays the compact read
*plus* the rest, so it can only exceed reading everything once. Two rounds of repair took
that from +16% to +1% and stopped there, because the remainder is arithmetic rather than
wording. The turns that stayed narrow did save: 35% on one, and 17x on a goal correction.

So this is a ceiling, and a cheap narrow turn. It is not a smaller conversation, and
nothing here should be described as one.

## The three parts of a read

**The core** is what orients any coaching turn: which plan and cycle this is, what the
athlete has said they want and how they like to train, what limits this week, what the
provider covered and how fresh it is. It is eighteen small fields, ~3,500 characters on
the heavy fixture, and it is in every read because a coach that cannot see it cannot
safely answer anything.

**The groups** are the evidence that grows with how much the athlete trains. A group is
a set of whole fields -- never a slice of one. Issue #249 is why: when old prescriptions
were dropped from half a field's rows, the coach compared whole-session averages against
threshold anchors that no longer applied and proposed the wrong change. A field is
comparable with itself; half of one is not.

**The index** names what this read did *not* load, with row counts and spans, so an
unexpected interaction is discoverable without downloading everything. It is emitted
only when something was withheld -- a read that loaded everything has nothing to index.

## What this is not

Not an authorization boundary. A read purpose says what to hand back first; it never
limits what the coach may consider, raise, or recommend, and it grants nothing. The
model may name several groups, ask for more mid-conversation, or find its first choice
was wrong and expand -- which is an ordinary second call, not a restart.

Not a checklist either, and that half had to be measured before it was written down.
Expanding every group the index names costs the whole payload *plus* the compact one,
which is worse than never projecting -- so the index says when to reach for a group,
not merely that the group exists.

Not an intent classifier. Nothing here reads the athlete's sentence. The model declares
what it is reading for, because the model is the only party that has the sentence.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any


# Every field a build can put on a CoachContext that is small and orienting rather than
# proportional to how much the athlete trains. Each is one row per thing that is true
# right now -- the goal, the frame, the constraints, the coverage table -- so carrying
# all of them always costs a fixed ~3,500 characters and buys a coach that can tell what
# it is looking at. `test_context_view.py` fails if a field arrives in neither this list
# nor a group, because silently dropping evidence is the failure this whole mechanism
# could most easily become.
CORE_FIELDS: tuple[str, ...] = (
    "schema_version",
    "context_id",
    "as_of",
    "timezone",
    "athlete_profile",
    "goal_context",
    "measurement_evidence",
    "review_frame",
    "constraints",
    "athlete_baseline",
    "coverage",
    "freshness",
    "sources",
    "privacy",
    "unknowns",
    "recovery_trends",
    "long_term_goals",
    "training_habits",
    "athlete_notes",
    "evidence_expectations",
)

# The groups, named for the question that needs them rather than for the field they
# hold: the model maps a sentence to one of these, and a field name would make that a
# question about this repository's vocabulary instead.
#
# A field appears in every group that genuinely needs it. `current_calendar` is in both
# `today` and `week` because both answers depend on what is on the calendar; naming it
# once and making the week question ask for two groups would be a puzzle, not a saving.
EVIDENCE_GROUPS: dict[str, tuple[str, ...]] = {
    # What to do today: what was actually trained lately, what is on the calendar, how
    # the athlete has been sleeping, and whether recent runs held together.
    "today": (
        "recent_actuals",
        "session_assessments",
        # The latest structured run's repetitions. Here rather than only in
        # session_detail because the question that needs them is usually asked the day
        # after -- "what today" -- and nothing in that question prompts a second read
        # (issue #562). A read of today alone carries the newest session only
        # (`_one_read_of`); the planning groups carry all three.
        "step_execution",
        "current_calendar",
        "run_drift",
        "recovery_signals",
        # The athlete-stated half of the same reading. `recovery_signals` is what the
        # provider covered; `reported_recovery` is what they said on the days it did
        # not, and a today answer that loads one without the other is holding half a
        # field -- the #249 failure this module's own rule exists to prevent. It is
        # small: at most 28 days of four numbers.
        "reported_recovery",
        # Activities of a type the product does not plan -- a generic workout, a walk.
        # Beside `recent_actuals` because "what did they actually do lately" is one
        # question; what one meant for the day is the coach's reading.
        "other_activities",
    ),
    # Planning or reviewing a week: the cycle's own sessions against what happened, the
    # calendar, and the weekly volume those weeks sit in.
    # `best_efforts` rides with `baseline_evidence` wherever it goes: the threshold claim
    # beside the fastest efforts actually run is one comparison, and a read holding one
    # half of it is the #249 failure (issue #563).
    "week": (
        "cycle_sessions",
        "session_assessments",
        "current_calendar",
        "baseline_evidence",
        "best_efforts",
        "historical_interval_runs",
        "other_activities",
        # How the last structured sessions went, across the cycle boundary: a week is
        # planned from where the last sessions of a kind left off (issue #575).
        "step_execution",
        # Sessions and minutes per sport per week: what a habit on record is read
        # against when the next week is planned (issue #575).
        "weekly_training",
        # The days this week's Monday follows and its Sunday leads into. A week checked
        # only Monday to Sunday copies a fixed menu across the seam without seeing it
        # (issue #602). Here and in `cycle`, not in the core: a today answer does not
        # place a week, and every read would otherwise pay for it.
        "week_edges",
    ),
    # Reassessing the 28-day direction: the same sessions, plus what the athlete's
    # training looked like before this cycle and where it stopped.
    "cycle": (
        "cycle_sessions",
        "session_assessments",
        "baseline_evidence",
        "best_efforts",
        "historical_interval_runs",
        "training_breaks",
        "training_history",
        # A review of the cycle reads what each week held; a week whose only sessions
        # were of a type the plan does not hold was not a week of nothing (issue #558).
        "other_activities",
        "step_execution",
        "weekly_training",
        # A cycle authored or reassessed lays out its first week too (issue #602).
        "week_edges",
    ),
    # Lifting: the sets as reported, the per-movement arithmetic, and how a session's
    # sets were actually structured.
    "strength": ("strength_execution", "movement_history", "set_structure"),
    # Why comparable sessions went the way they did: per-rep execution against what was
    # prescribed, and whether the run drifted inside itself.
    "session_detail": ("segment_execution", "step_execution", "run_drift"),
    # Sleep, HRV and resting heart rate, from the provider and from the athlete.
    "recovery": ("recovery_signals", "reported_recovery"),
    # Months rather than weeks: the long evidence issue #222 asks for, delivered through
    # this mechanism rather than through a second reader.
    "history": (
        "training_history",
        "training_breaks",
        "reported_activities",
        "baseline_evidence",
        "best_efforts",
        "historical_interval_runs",
    ),
    # What the athlete stated themselves. Their goals, habits and notes are in the core
    # already, so this adds the measurements and sessions they reported that no device
    # recorded.
    "records": ("body_measurements", "reported_activities"),
}

ALL_GROUPS: tuple[str, ...] = tuple(EVIDENCE_GROUPS)

# What a read with no declared purpose gets. Day and week questions are what a coaching
# turn usually is, and both are one call away from anything else through the index.
DEFAULT_READ: tuple[str, ...] = ("today", "week")

# The whole PlanState rides along for a read that is about training. A read that is only
# correcting something the athlete stated does not need every session of the cycle to do
# it, and `plan_state` still names the plan, its version and this week.
PLAN_BEARING_GROUPS: frozenset[str] = frozenset(
    {"today", "week", "cycle", "strength", "session_detail", "recovery"}
)

# The one name that means "everything", so a caller that genuinely wants the whole
# build -- the committed scenario reads, the CLI, a client that would rather pay than
# choose -- says so rather than listing eight groups it would have to keep in step.
ALL = "all"


class EvidenceGroupError(ValueError):
    """A read naming something that is not a group."""


def parse_read(value: Any) -> tuple[str, ...]:
    """The groups one request asks for, or the default when it asks for nothing.

    ``None`` is the default rather than an error: a client that has never heard of this
    still gets a coaching turn's evidence, and the description tells the model to say
    what it is reading for. ``"all"`` (alone or in the list) is every group.
    """
    if value is None:
        return DEFAULT_READ
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise EvidenceGroupError("read must be an array of evidence group names")
    if ALL in value:
        return ALL_GROUPS
    unknown = sorted({item for item in value} - set(ALL_GROUPS))
    if unknown:
        raise EvidenceGroupError(
            f"read names no evidence group: {', '.join(unknown)}; it takes "
            f"{', '.join(ALL_GROUPS)} or {ALL!r}"
        )
    # Order by the canonical list rather than by how the request happened to spell it,
    # so two requests for the same evidence produce the same response bytes.
    return tuple(group for group in ALL_GROUPS if group in set(value))


def fields_for(groups: tuple[str, ...]) -> tuple[str, ...]:
    """Every context field the named groups carry, core included, in build order."""
    wanted = set(CORE_FIELDS)
    for group in groups:
        wanted |= set(EVIDENCE_GROUPS.get(group, ()))
    return tuple(wanted)


_REPEATED_INTERVALS = "longest_format_repeated_on_separate_dates"
_SINGLE_INTERVALS = ("latest_observed", "longest_single_bout_session")


def _interval_session_count(block: dict[str, Any]) -> int:
    rows = [block.get(key) for key in _SINGLE_INTERVALS]
    rows.extend(block[_REPEATED_INTERVALS])
    return len({row["activity_id"] for row in rows if row})


def _row_count(value: Any) -> int | None:
    """How many rows a withheld field holds, without knowing which field it is.

    Two shapes cover every group field: a list of rows, and a dict holding its rows
    beside a window and a source. A dict with more than one list -- ``training_history``
    carries months and movement longevity together -- is counted by its longest, because
    what "this is big" means for that field is how far back it goes. This is a size hint
    for a model deciding whether to expand, never a figure to answer a question with:
    the rows themselves are one call away and are what an answer cites.

    A list under a key ending ``_fields`` (``row_fields``, ``effort_fields``) names the
    columns of the rows beside it, so it is not a row list and is never counted.
    """
    if isinstance(value, list):
        return len(value)
    if isinstance(value, dict):
        if _REPEATED_INTERVALS in value:
            return _interval_session_count(value)
        lists = [
            item
            for key, item in value.items()
            if isinstance(item, list) and not str(key).endswith("_fields")
        ]
        if lists:
            return max(len(item) for item in lists)
    return None


def _span(value: Any) -> str | None:
    """The dates a withheld field covers, read off the field's own window or rows."""
    if isinstance(value, dict):
        start, end = value.get("window_start"), value.get("window_end")
        if isinstance(start, str) and isinstance(end, str):
            if _REPEATED_INTERVALS in value:
                end = max(end, value["latest_observed"]["date"])
            return f"{start}..{end}"
        months = value.get("months")
        if isinstance(months, list) and months:
            named = [
                month.get("month")
                for month in months
                if isinstance(month, dict) and isinstance(month.get("month"), str)
            ]
            if named:
                return f"{min(named)}..{max(named)}"
    if isinstance(value, list):
        dates = sorted(
            row["date"]
            for row in value
            if isinstance(row, dict) and isinstance(row.get("date"), str)
        )
        if dates:
            return f"{dates[0]}..{dates[-1]}"
    return None


def evidence_index(
    context: dict[str, Any], groups: tuple[str, ...]
) -> dict[str, Any] | None:
    """What this read did not load, and what is in it.

    Returned only when something was withheld. A read that loaded every group has
    nothing to index, and emitting an empty one would put a key in every response for
    the sake of symmetry -- which is the cost this file exists to stop.

    A group whose every field is empty or absent on this account is reported as holding
    nothing, not omitted: "there is no strength evidence" and "strength evidence was not
    loaded" are different answers, and a coach that cannot tell them apart will ask the
    athlete for something the product already knows is not there.
    """
    withheld = [group for group in ALL_GROUPS if group not in set(groups)]
    if not withheld:
        return None
    # Groups share fields on purpose, so the same field used to be described once per
    # group that carries it -- including groups whose field this very read had already
    # loaded (issue #654). Now a field is described once: a field in this response is
    # not listed as missing from it, and one described under an earlier group is named
    # under a later one without its counts again.
    in_this_read = set(fields_for(groups))
    described: set[str] = set()
    loaded = list(groups)
    rows = []
    for group in withheld:
        holdings = []
        also: list[str] = []
        covered = False
        for field in EVIDENCE_GROUPS[group]:
            value = context.get(field)
            if value is None:
                continue
            count = _row_count(value)
            if count == 0:
                continue
            if field in in_this_read:
                covered = True
                continue
            if field in described:
                also.append(field)
                continue
            described.add(field)
            entry: dict[str, Any] = {"field": field}
            if count is not None:
                entry["rows"] = count
            span = _span(value)
            if span is not None:
                entry["spans"] = span
            holdings.append(entry)
        if covered and not holdings and not also:
            # Everything this group holds is already in the response. Listing it with no
            # holdings would read as "nothing on record", which is the opposite.
            loaded.append(group)
            continue
        row: dict[str, Any] = {"group": group, "holds": holdings}
        if also:
            row["also_holds"] = also
        rows.append(row)
    return {
        "loaded": [group for group in ALL_GROUPS if group in set(loaded)],
        "not_loaded": rows,
        # What this line is for, measured: without it, six of seven blind coaching turns
        # answered the index by fetching *every* group named in it, which is a compact
        # first page followed by the whole payload and costs more than not projecting at
        # all. The row counts and spans are what make a needed group visible; this
        # sentence is what stops the list reading as a collection to complete.
        "read_more": (
            "readCoachEvidence with this context_id, for a group this answer turns on. "
            "A group listed here and not read is not a gap in the answer -- it is "
            "evidence this question does not rest on."
        ),
    }


# The groups a read must include to carry every recent structured run's repetitions. A
# read of `today` alone is about the session just run, and carries the newest one.
_ALL_REPETITIONS_GROUPS: frozenset[str] = frozenset({"week", "cycle", "session_detail"})


def _one_read_of(field: str, value: Any, groups: tuple[str, ...]) -> Any:
    """What one field is in this read: whole, except the repetitions of a today read.

    The same field and the same rows in every read, so the default read -- today and
    week -- carries each session once. A today read keeps the newest session and says
    how many it left out, which is the evidence index's job for a whole field.
    """
    if field != "step_execution" or not isinstance(value, dict):
        return value
    if _ALL_REPETITIONS_GROUPS & set(groups):
        return value
    sessions = value.get("sessions")
    if not isinstance(sessions, list) or len(sessions) <= 1:
        return value
    # The left-out sessions keep their identity, so a coach can name the one it wants to
    # read; `unreadable` stays whole, so a newest run that could not be read is not
    # hidden behind an older one shown as the latest.
    return {
        **value,
        "sessions": sessions[:1],
        "omitted": [
            {"activity_id": item.get("activity_id"), "date": item.get("date")}
            for item in sessions[1:]
            if isinstance(item, dict)
        ],
    }


def project_context(
    context: dict[str, Any], groups: tuple[str, ...]
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The context this read hands back, and the index of what it did not.

    Field order follows the build's own, so a projected read reads like a shorter
    version of the whole one rather than like a differently-ordered object.
    """
    wanted = set(fields_for(groups))
    view = {
        key: _one_read_of(key, value, groups) for key, value in context.items() if key in wanted
    }
    return view, evidence_index(context, groups)


def group_slice(
    context: dict[str, Any], groups: tuple[str, ...]
) -> tuple[dict[str, Any], dict[str, list[str]]]:
    """The named groups' evidence, one copy of each field, and which group holds what.

    The obvious shape -- one object per group, each carrying its own fields -- was tried
    and measured. Groups share fields on purpose (``current_calendar`` answers both today
    and the week; ``baseline_evidence`` answers the week, the cycle and months), so an
    expansion naming several groups sent some fields twice: on one measured turn, 9,790 of
    19,583 characters were a second copy of something already in the same response.

    So the fields come back once, and the map says which group each answers. Nothing is
    lost -- a model that asked two questions can still see which field answers which -- and
    the second copy is not paid for.
    """
    fields: dict[str, Any] = {}
    holds: dict[str, list[str]] = {}
    for group in groups:
        names = [field for field in EVIDENCE_GROUPS[group] if field in context]
        holds[group] = names
        for field in names:
            fields.setdefault(field, _one_read_of(field, context[field], groups))
    return fields, holds


def plan_is_read(groups: tuple[str, ...]) -> bool:
    """Whether this read is about training, and therefore needs the plan itself."""
    return bool(PLAN_BEARING_GROUPS & set(groups))


# --------------------------------------------------------------------------------------
# Focus: one session, one day, one movement -- whole
# --------------------------------------------------------------------------------------

# Where the rows of a field live, and which of this athlete's three identifiers each row
# carries. A field absent from here has no rows to focus and is returned entire.
#
# `container` is the key holding the list inside a dict-shaped field, or ``None`` when the
# field is the list. `sessions`/`dates`/`movements` name the row keys each axis matches
# on; a field answering an axis with no key of its own is reached through
# `activities`/`session_dates` below instead.
_ROWS: dict[str, dict[str, Any]] = {
    "cycle_sessions": {"container": None, "sessions": ("session_id",), "dates": ("date",)},
    "session_assessments": {"container": None, "sessions": ("session_id",), "dates": ("date",)},
    "current_calendar": {"container": None, "sessions": ("session_id",), "dates": ("date",)},
    "recent_actuals": {
        "container": None,
        "sessions": ("planned_session_id",),
        "dates": ("date",),
        "activity_key": "activity_id",
    },
    "other_activities": {"container": None, "dates": ("date",)},
    "strength_execution": {
        "container": "sessions",
        "dates": ("date",),
        "movements": ("exercise",),
    },
    "historical_interval_runs": {"dates": ("date",), "activities": True},
    "segment_execution": {"container": "activities", "dates": ("date",), "activities": True},
    "run_drift": {"container": "activities", "dates": ("date",), "activities": True},
    "set_structure": {"container": "activities", "dates": ("date",), "activities": True},
    # A movement row carries no date of its own: its dates are one level down, in
    # `occurrences`. Without this, a focus on a day or a session dropped the whole field
    # -- and with it the baseline, the prescribed sets and the per-load arithmetic, which
    # is exactly the comparison a focused answer is supposed to keep. The row comes back
    # whole when one of its occurrences matches; trimming the occurrences would be the
    # half-a-field failure this module exists to prevent.
    "movement_history": {
        "container": "movements",
        "movements": ("exercise", "display_name"),
        "nested_dates": ("occurrences", "date"),
    },
    "recovery_signals": {"container": "days", "dates": ("date",)},
    "reported_recovery": {"container": "days", "dates": ("date",)},
    "body_measurements": {"container": "measurements", "dates": ("date",)},
    "reported_activities": {"container": "activities", "dates": ("date",)},
    "training_history": {"container": "months", "dates": ("month",), "date_is_prefix": True},
}

# `training_history` holds two lists. The months answer a date; the per-movement
# longevity answers a movement, and is filtered on its own axis.
_SECOND_ROWS: dict[str, dict[str, Any]] = {
    "training_history": {
        "container": "movement_longevity",
        "movements": ("exercise", "display_name"),
    },
}

FOCUS_AXES: tuple[str, ...] = ("sessions", "dates", "movements")


class FocusError(ValueError):
    """A focus this read cannot apply."""


def parse_focus(value: Any) -> dict[str, tuple[str, ...]] | None:
    """One focus request, or ``None`` when the read is about whole groups.

    Each axis is a list of the athlete's own identifiers -- the session ids the plan
    uses, ISO dates, the movement names the lift rows carry. Axes combine as *or*: a
    focus naming a session and a date returns everything belonging to either, because a
    coach comparing a session against the day around it wants both and asking twice
    costs two calls to say one thing.
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        raise FocusError("focus must be an object naming sessions, dates or movements")
    unknown = sorted(set(value) - set(FOCUS_AXES))
    if unknown:
        raise FocusError(
            f"focus names no axis: {', '.join(unknown)}; it takes "
            f"{', '.join(FOCUS_AXES)}"
        )
    parsed: dict[str, tuple[str, ...]] = {}
    for axis in FOCUS_AXES:
        raw = value.get(axis)
        if raw is None:
            continue
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
            raise FocusError(f"focus.{axis} must be an array of strings")
        wanted = tuple(dict.fromkeys(item for item in raw if item))
        if wanted:
            parsed[axis] = wanted
    if not parsed:
        raise FocusError(
            "focus names nothing; omit it to read whole groups, or name at least one "
            "session, date or movement"
        )
    return parsed


def _matches(row: Any, spec: dict[str, Any], focus: dict[str, tuple[str, ...]],
             activity_ids: frozenset[str], session_dates: frozenset[str]) -> bool:
    if not isinstance(row, dict):
        return False
    for key in spec.get("sessions", ()):
        value = row.get(key)
        if isinstance(value, str) and value in focus.get("sessions", ()):
            return True
    for key in spec.get("dates", ()):
        value = row.get(key)
        if not isinstance(value, str):
            continue
        if value in focus.get("dates", ()):
            return True
        if spec.get("date_is_prefix") and any(
            day.startswith(value) for day in focus.get("dates", ())
        ):
            return True
        # Include the session's day so lifts, segments and recovery arrive together,
        # including rows without a session id. This also includes other sessions on
        # that day in cycle_sessions and current_calendar; their own ids remain intact.
        if value in session_dates:
            return True
    for key in spec.get("movements", ()):
        value = row.get(key)
        if isinstance(value, str) and value in focus.get("movements", ()):
            return True
    if spec.get("activities") and isinstance(row.get("activity_id"), str):
        if row["activity_id"] in activity_ids:
            return True
    nested = spec.get("nested_dates")
    if nested:
        container, key = nested
        wanted = set(focus.get("dates", ())) | set(session_dates)
        for item in row.get(container) or []:
            if isinstance(item, dict) and item.get(key) in wanted:
                return True
    return False


def _identifiers(context: dict[str, Any], focus: dict[str, tuple[str, ...]]) -> tuple[
    frozenset[str], frozenset[str]
]:
    """The activities and days the focused sessions were actually trained on.

    A session id names a prescription. What answers "how did it go" is spread across
    rows keyed by the *activity* the provider recorded and by the *date* it happened, so
    resolving one to the other is what makes a session's evidence complete rather than
    merely present.
    """
    sessions = set(focus.get("sessions", ()))
    if not sessions:
        return frozenset(), frozenset(focus.get("dates", ()))
    activities: set[str] = set()
    dates: set[str] = set(focus.get("dates", ()))
    for row in context.get("recent_actuals") or []:
        if isinstance(row, dict) and row.get("planned_session_id") in sessions:
            if isinstance(row.get("activity_id"), str):
                activities.add(row["activity_id"])
            if isinstance(row.get("date"), str):
                dates.add(row["date"])
    for row in context.get("cycle_sessions") or []:
        if isinstance(row, dict) and row.get("session_id") in sessions:
            if isinstance(row.get("date"), str):
                dates.add(row["date"])
    for row in context.get("current_calendar") or []:
        if isinstance(row, dict) and row.get("session_id") in sessions:
            if isinstance(row.get("date"), str):
                dates.add(row["date"])
    return frozenset(activities), frozenset(dates)


def _filter_rows(value: Any, spec: dict[str, Any], focus: dict[str, tuple[str, ...]],
                 activity_ids: frozenset[str], session_dates: frozenset[str],
                 second: dict[str, Any] | None) -> tuple[Any, int, dict[str, Any]] | None:
    """One narrowed field, its match count, and coverage in each list's own unit."""
    if isinstance(value, dict) and _REPEATED_INTERVALS in value:
        # A session can occupy two roles. Narrow the roles independently while
        # counting each activity once, just as the evidence index does.
        narrowed = dict(value)
        for key in _SINGLE_INTERVALS:
            if not _matches(value[key], spec, focus, activity_ids, session_dates):
                del narrowed[key]
        narrowed[_REPEATED_INTERVALS] = [
            row for row in value[_REPEATED_INTERVALS]
            if _matches(row, spec, focus, activity_ids, session_dates)
        ]
        kept = _interval_session_count(narrowed)
        return narrowed, kept, {"rows": kept, "of": _interval_session_count(value)}
    container = spec.get("container")
    if container is None:
        if not isinstance(value, list):
            return None
        kept = [
            row for row in value
            if _matches(row, spec, focus, activity_ids, session_dates)
        ]
        return kept, len(kept), {"rows": len(kept), "of": len(value)}
    if not isinstance(value, dict) or not isinstance(value.get(container), list):
        return None
    rows = value[container]
    kept_rows = [
        row for row in rows if _matches(row, spec, focus, activity_ids, session_dates)
    ]
    # A second row-bearing list in the same field is narrowed on its own axis --
    # `training_history` holds months, which answer a date, beside movement longevity,
    # which answers a movement. Only a key this actually re-writes is taken out of the
    # copy: a `movement_longevity` that is null is not a list to filter, and dropping it
    # would turn "this account has none" into "this field does not exist".
    filtered: dict[str, list[Any]] = {container: kept_rows}
    kept = len(kept_rows)
    counts: dict[str, Any] = {"rows": kept, "of": len(rows)}
    # Month buckets and movements are different units (issue #397). Count each list
    # separately, even when it kept no rows, so a complete month match cannot hide
    # withheld movements. An absent or null list has no observed count to report.
    if second is not None:
        counts = {container: counts}
    if second is not None and isinstance(value.get(second["container"]), list):
        others = value[second["container"]]
        filtered[second["container"]] = [
            row for row in others
            if _matches(row, second, focus, activity_ids, session_dates)
        ]
        other_kept = len(filtered[second["container"]])
        counts[second["container"]] = {"rows": other_kept, "of": len(others)}
        kept += other_kept
    narrowed = {
        key: filtered.get(key, item) for key, item in value.items()
    }
    return narrowed, kept, counts


def focus_slice(
    context: dict[str, Any],
    fields: dict[str, Any],
    focus: dict[str, tuple[str, ...]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The named fields narrowed to one session, day or movement -- rows kept whole.

    This is the other half of issue #250, and it is not truncation. A row that matches
    comes back exactly as the build wrote it: the prescription it was given, what was
    actually executed, the window and baseline the comparison is against, and the
    ``source`` saying where each came from. What a focus removes is other sessions, not
    part of this one -- the #249 failure is dropping half a row, and nothing here does.

    The coverage map is why this can be trusted: every field says how many rows it held
    and how many the focus kept, so a coach can see that a session it asked about has
    three lifts and eleven segments rather than having to guess whether a short answer
    means little evidence or a narrow filter.
    """
    activity_ids, session_dates = _identifiers(context, focus)
    narrowed: dict[str, Any] = {}
    coverage: dict[str, Any] = {}
    matched_any = False
    for name, value in fields.items():
        spec = _ROWS.get(name)
        if spec is None:
            # Not a row-bearing field: the goal, the baselines, the coverage table. They
            # are what a focused answer is compared against, so they stay whole.
            narrowed[name] = value
            continue
        result = _filter_rows(
            value, spec, focus, activity_ids, session_dates, _SECOND_ROWS.get(name)
        )
        if result is None:
            narrowed[name] = value
            continue
        kept_value, kept, counts = result
        coverage[name] = counts
        if kept:
            matched_any = True
            narrowed[name] = kept_value
    report: dict[str, Any] = {
        "focus": {axis: list(values) for axis, values in focus.items()},
        "kept": coverage,
    }
    if not matched_any:
        report["matched_nothing"] = (
            "no row in the groups read carries any of these identifiers; read the same "
            "groups without focus to see which ones this context holds"
        )
    return narrowed, report


def _column_rows(records: list[dict[str, Any]]) -> Any:
    """Name repeated fields once. Keep absent keys distinct from explicit nulls."""
    if len(records) < 2:
        return records
    fields = list(dict.fromkeys(key for row in records for key in row))
    missing = "<absent>"
    if any(value == missing for row in records for value in row.values()):
        return records
    table = {
        "row_fields": fields,
        "rows": [[row.get(field, missing) for field in fields] for row in records],
    }
    return table if len(json.dumps(table)) < len(json.dumps(records)) else records


def compact_first_read(payload: dict[str, Any]) -> dict[str, Any]:
    """Compress only after redaction. Before a plan there is no narrower read to retry."""
    observations = payload.get("pre_plan_observations") or {}
    evidence = observations.get("athlete_evidence")
    if not evidence:
        return payload
    compact = dict(evidence)
    for key in ("reported_activities", "strength_reports", "body_measurements"):
        rows = evidence.get(key)
        if isinstance(rows, list) and all(isinstance(row, dict) for row in rows):
            compact[key] = _column_rows(rows)
    return {**payload, "pre_plan_observations": {**observations, "athlete_evidence": compact}}


def _rhythm_facts(context: dict[str, Any], today: dt.date) -> list[str]:
    # Put observed dates ahead of the editable prescription. Same-day
    # matches in that prescription do not establish the intent of a run.
    weekly = context.get("weekly_training") or {}
    rhythm = weekly.get("recorded_rhythm") or {}
    recorded = rhythm.get("weekly_longest_recorded_runs", {}).get("rows", [])
    facts = []
    streak = rhythm.get("consecutive_recorded_run_days_before_today")
    if streak:
        facts.append(f"Consecutive recorded running days ({streak}) immediately before "
                     f"{today}. If today is also a running day, that makes "
                     f"{streak + 1} consecutive running days.")
    completed = []
    partial = []
    for row in recorded:
        day = dt.date.fromisoformat(row[0])
        monday = day - dt.timedelta(days=day.weekday())
        if monday.isoformat() >= rhythm["provider_read_from"] and monday + dt.timedelta(days=7) <= today:
            completed.append(row)
        else:
            partial.append(row[0])
    if partial:
        facts.append(f"Partial weeks' longest timed runs: {', '.join(partial)}.")
    untimed = sorted(set(rhythm.get("run_dates_without_duration", [])))
    missing = f"Runs with unknown duration on {', '.join(untimed)}." if untimed else ""
    if completed:
        weeks = {dt.date.fromisoformat(row[0]).isocalendar()[:2] for row in completed}
        by_day: dict[str, set[str]] = {}
        for day, weekday, *_ in completed:
            by_day.setdefault(weekday, set()).add(day)
        for weekday, dates in by_day.items():
            facts.append(f"{weekday} had a longest timed run in {len(dates)} of "
                         f"{len(weeks)} full calendar weeks with timed runs ({', '.join(sorted(dates))}).")
        latest = completed[-1]
        frame = context["review_frame"]
        end = frame.get("cycle_end")
        last = dt.date.fromisoformat(end) if end else None
        sunday = dt.date.fromisoformat(frame["week_end"])
        gaps = [f"today {today} = {latest[4]} days"]
        if last and today <= last:
            through = min(last, sunday)
            if today < through:
                gaps.append(f"this week through {through} = {latest[4] + (through - today).days} days")
            if sunday < last:
                monday = sunday + dt.timedelta(days=1)
                through = min(last, monday + dt.timedelta(days=6))
                gaps.append(f"next Mon {monday} = {latest[4] + (monday - today).days} days")
                if through > monday:
                    gaps.append(f"through {through} = {latest[4] + (through - today).days} days")
        facts.append(
            f"Latest full week with timed runs, longest by duration: {latest[0]}, {latest[2]} min. "
            + (missing + " " if missing else "") + "Calendar gaps from that timed run: "
            + ", ".join(gaps) + ". These dates alone prove neither intent nor missed training."
        )
    elif missing:
        facts.append(missing)
    return facts


def is_planning_read(payload: dict[str, Any]) -> bool:
    groups = (payload.get("evidence_index") or {}).get("loaded") or []
    return (payload.get("status") == "passed" and isinstance(payload.get("context"), dict)
            and not {"week", "cycle"}.isdisjoint(groups))


def planning_read(payload: dict[str, Any]) -> dict[str, Any]:
    """A compact MCP reading. The retained snapshot, expansions and plan stay whole."""
    if not is_planning_read(payload):
        return payload
    context = dict(payload["context"])
    frame = context["review_frame"]
    today = dt.date.fromisoformat(context["as_of"][:10])
    start, end = frame.get("cycle_start"), frame.get("cycle_end")
    if start and end and start <= today.isoformat() <= end:
        last = dt.date.fromisoformat(end)
        sunday = dt.date.fromisoformat(frame["week_end"])
        context["review_frame"] = {
            **frame,
            "calendar_days_left_including_today": {
                "this_week_in_cycle": (min(sunday, last) - today).days + 1,
                "cycle": (last - today).days + 1,
            },
        }
    facts = _rhythm_facts(context, today)
    if facts:
        context["observed_rhythm"] = facts
    recent = context.get("recent_actuals") or []
    ids = {}
    for row in recent:
        identity = row.get("activity_id")
        if identity:
            ids[identity] = row if identity not in ids else None
    sessions = []
    for row in context.get("cycle_sessions") or []:
        activity = row.get("activity")
        if activity:
            actual = ids.get(activity.get("activity_id"))
            if actual and all(key in actual and actual[key] == val for key, val in activity.items()):
                row = {**row, "activity": {"ref_activity_id": actual["activity_id"]}}
        sessions.append(row)
    if sessions:
        context["cycle_sessions"] = _column_rows(sessions)
    if recent:
        context["recent_actuals"] = _column_rows(recent)
    first = ("as_of", "review_frame", "goal_context", "long_term_goals", "constraints",
             "observed_rhythm", "measurement_evidence", "step_execution", "weekly_training")
    ordered = {key: context[key] for key in first if key in context}
    # Preserve a leading watch-only run or client disclosure. Move the
    # prescription behind the evidence without reordering the other keys.
    result = dict(payload)
    result["context"] = {**ordered, **context}
    if "plan_state" in result:
        result["plan_state"] = result.pop("plan_state")
    return result
