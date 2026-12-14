"""A ceiling per CoachContext field, and a stated reason for each one.

AGENTS.md 13 already holds the tool descriptions, the input schemas and the two served
prompts to one finite budget. The context fields are the larger half of what the model
reads and were never held to it: between 2026-08-15 and 2026-08-22, thirteen separate
"let the coach also see X" changes landed, each defensible on its own, none of which
counted the total. On 2026-08-23 one ``startCoachSession`` against the owner's account
returned 77,166 characters -- past the per-result limit of the client it was called
from, which is a size no coaching turn can pay before it says anything (issue #233).

The fixture below is a deliberately heavy athlete, not an average one: a full six-week
provider window at nine sessions a week, a year of imported history, an interval session
with twenty segments, every optional evidence group present. The ceilings are measured
against that. They are tests rather than notes for the same reason the prompt budgets
are: raising one has to be a decision, and a field that wants more space has to say what
it buys and what it replaces.

The ceilings are set with headroom over what the heavy fixture actually produces -- they
bound the shape of a field, not the athlete's training. A field that crosses one has
changed shape, which is the change worth stopping.
"""

from __future__ import annotations

import copy
import dataclasses
import datetime as dt
import json
import unittest
from typing import Any

from garmin_coach_loop import context_core, validation
from garmin_coach_loop.context_core import (
    ALL_DAYS,
    DEFAULT_SESSION_MINUTES,
    DEFAULT_TIMEZONE,
    RED_FLAG_FIELDS,
    ContextRequest,
    assemble_context,
    coverage_entry,
)
from garmin_coach_loop.mcp_transport import MAX_CLIENT_RESULT_CHARACTERS
from garmin_coach_loop.orchestration import training_judgment
from tests.test_orchestration_prompt import MAX_TRAINING_CHARACTERS


NOW = dt.datetime(2026, 1, 8, 12, 0, 0, tzinfo=dt.timezone.utc)
AS_OF_RAW = "2026-01-08T20:00:00+08:00"
AS_OF_DATE = dt.date(2026, 1, 8)


# Per-field ceilings, in characters of compact JSON, each set just above what the heavy
# fixture below actually produces. The number is not the point -- the reason beside it is,
# and a change to either is visible in one diff.
#
# Three of them are windows rather than shapes, and the windows differ because the
# questions differ. Reconciling them into one span was tried and is wrong: they are not
# the same question asked over different lengths.
#
#   recent_actuals      per session, from review_frame.detail_horizon_start. The provider
#                       is still read over six weeks -- matching, the cycle record and
#                       baseline_evidence all run against that -- but the rows reported
#                       start where a review starts reading them. It is the only place an
#                       activity the plan never prescribed appears at all, which is why
#                       it is per session and not a rollup.
#   reported_activities the same shape for sessions no device recorded, over the same
#                       horizon. An import of a year of training drops a row on every
#                       training day; past the horizon that is training_history's
#                       question, at training_history's grain.
#   segment_execution   per rep for two weeks and per row for the two behind them,
#                       and only for runs with repetitions in them -- prescribed by the
#                       plan, or grouped as repetitions by the provider itself. A run
#                       that is neither is completely reported by the average pace and
#                       average heart rate recent_actuals already carries, and reading
#                       its auto-laps costs a provider request per activity for an
#                       answer to nothing.
#
# The rest are shapes, and each is one row per thing that happened: a session of the
# cycle, a movement, a baseline claim, a stated weight, a day's recovery reading.
#
# The one-copy rule for a lift's sets, and where the copy used to be: raw sets and the
# athlete's notes live in strength_execution (grouped by session) only. movement_history
# (grouped by movement) carries each occurrence's per-load arithmetic and provenance
# beside what was prescribed; its date plus its stored spelling names the
# strength_execution session holding the sets. The verbatim copy that used to ride every
# occurrence was measured at ~4,450 characters on this fixture (issue #240 §1) and was
# cut once #238 gave the two groupings one name to join on -- the A/B in
# evals/ab/suites/strength-detail-location.json is the answers-based case for the cut.
FIELD_BUDGETS: dict[str, int] = {
    # Lowered from 17,000 by issue #240 §1: a row whose settled attachment put its
    # reading on a cycle_sessions record carries only its reconciliation identity
    # (roughly half the characters of a full row). The ceiling is set by the shape
    # that reduces least, not the fixture's current mix: a fresh cycle attaches
    # nothing yet, so every row is full -- measured at this fixture's volume with
    # cycle_sessions empty, that is ~12,700 after §3's inapplicable-null cut -- and
    # the ceiling must not turn that legitimate shape into a red build.
    "recent_actuals": 15_000,
    # Set from the shape that grows most, not from this fixture's mix -- the same rule
    # the recent_actuals line above states, and the one the 8,500 it replaces broke.
    # Every row carries what its session prescribed again (the A/B eval in `evals/ab`
    # measured what dropping it cost the coach), and a row's other half is its attached
    # activity: this fixture attaches 14 of 24 rows and measures 8,211, while an athlete
    # who trained every session attaches all 24 and measures 10,087. The second number
    # is the legitimate one to bound, so 8,500 would have turned a fully-trained cycle
    # red -- and so would 9,700, which is what this line said before somebody rebuilt
    # that shape by hand and got a smaller answer than the builder gives. It is a test
    # now (`test_a_fully_attached_cycle_still_fits_its_ceiling`) rather than a number in
    # a comment, because a number in a comment is exactly what was wrong.
    #
    # What holds "prose did not creep back" is not this line -- a total cannot tell more
    # rows from fatter rows -- but MAX_CYCLE_SESSION_CHARACTERS below.
    "cycle_sessions": 10_500,
    # Lowered from 9,000 with the cut above: the fixture's rollup-and-provenance shape
    # measures 3,732, and the margin covers a heavier week of lifting, not a second
    # copy of anything.
    "movement_history": 4_200,
    "reported_activities": 8_000,
    # One row per activity of a type the plan does not hold, about 100 characters each,
    # from the review horizon on. Set from the shape that grows most: an athlete who
    # records a walk every day measures 2,551 on this fixture's 25-day horizon. What it
    # buys is issue #558 -- without it a week holding a 105-minute workout read as a week
    # with no activity at all.
    "other_activities": 3_000,
    # Three positional rows at most -- 1, 5 and 10 km -- measured at 336 with every
    # distance reached. It grows with nothing; the line is here because the fixed-size
    # allowance below had 300 characters left and this field is what spent them. What it
    # buys is issue #563: the threshold claim beside efforts the athlete actually ran.
    "best_efforts": 400,
    "strength_execution": 7_000,
    "training_history": 6_000,
    # What this line is, after issue #441: the shape of this fixture's field, and not a
    # claim about a client result. `segment_execution` reaches the model only through the
    # `session_detail` evidence group, which is in neither `today` nor `week`, so the
    # read a coaching turn makes when it declares nothing does not carry it at all --
    # measured, and held in `test_context_view.py`. A client-facing ceiling for it lives
    # where a client-facing payload does: `FOCUSED_SESSION_DETAIL_CEILING` in
    # `tests/test_gateway.py`, on the real `readCoachEvidence` response.
    #
    # So this number must not be read as "an athlete may not train more". An ordinary
    # hybrid week at two quality sessions inside the full-detail fortnight measures
    # 17,265 here (`_quality_cadence_context`) with no client result growing at all, and
    # truncating the evidence to hold this line would cost the coach sessions it could
    # have read. What does police the shape -- one activity growing a field, a segment
    # gaining a key -- is MAX_SEGMENT_ACTIVITY_CHARACTERS below, which is indifferent to
    # how many sessions there are.
    "segment_execution": 6_500,
    # Both of these are a fixed row per session read, and both are capped in the builder
    # at three sessions each (_MAX_DRIFT_ACTIVITIES, _MAX_SET_STRUCTURE_ACTIVITIES), so
    # neither grows with how much the athlete trains beyond that cap. The ceilings are
    # set from a full cap of rows, which is the shape an athlete training daily produces
    # -- not from a fixture that happens to read fewer.
    "run_drift": 1_200,
    "set_structure": 1_100,
    # At most three sessions, the most recent structured runs, so it does not grow with
    # how much the athlete trains -- only with how many steps those sessions held. Set
    # from three twenty-segment sessions, each a warm-up, nine passes of a repetition and
    # its recovery, and a cool-down: twenty rows a session, and one for the laps run
    # after the workout ended, measured at 3,812 (issues #562, #575).
    "step_execution": 3_900,
    # The weekly running rows are the half of this field that grows, and issue #101's
    # merge widened them twice over: every week now names the sources it rests on (413
    # characters across the eight this fixture holds), and the weeks reach back as far as
    # the athlete's own record does rather than stopping at the provider's read (two more
    # weeks, ~141). Measured at 3,088 against 2,534 before, inside the ceiling that was
    # already here. What the 554 buys is a weekly volume that is not silently the
    # provider's alone: before it, an athlete whose account starts after their training
    # read five weeks of zero kilometres beside a training_history month of 118.
    "baseline_evidence": 3_500,
    # Eight natural weeks of sessions and minutes per sport, and per provider type no
    # sport maps (issue #575), as positional rows under one row_fields list: what a habit
    # on record -- days, weekly time, sports -- is read against. Measured at 1,079 on this
    # fixture, which trains two sports and logs two unmapped types; set from a wider
    # week, six rows in each of eight weeks (~1,750), because the field grows with how
    # many kinds of training a week holds.
    # 2,676 including all tied run dates and strength titles on this fixture.
    # The MCP planning read pays for them by sharing repeated column names.
    "weekly_training": 2_800,
    # The three days before the athlete's week and the two after it, each beside what it
    # held (issue #602): what a week planned Monday to Sunday is read against at its seams.
    # Measured at 1,478 on this fixture, whose edge days carry two to three sessions and
    # activities each. Five days is fixed; what grows is sessions per day, so the line is
    # set from three per day on every edge day.
    "week_edges": 2_000,
    # The three habit slots (issue #575): a fixed shape, at most seven weekdays and every
    # reportable sport. Measured at 397 with all three slots recorded; the widest shape,
    # seven days and eight sports, is ~480. In the core, so every read pays it.
    "training_habits": 500,
    # Notes for a period, one row each (~180 characters), newest first. Grows with how
    # many standing notes an athlete keeps rather than with how much they train, and a
    # note whose period is over is retracted at its review. Set for eight at once.
    "training_notes": 1_500,
    # Null on this fixture -- a year of continuous training has no stop in it -- so the
    # ceiling is set from the shape rather than the mix, the same rule run_drift and
    # set_structure above follow. TRAINING_BREAKS_MAX_ROWS caps the list at six, and the
    # widest row measured (one break carrying both bracketing observations and both
    # adjacent monthly volumes) is 348 characters.
    "training_breaks": 2_400,
    # Set from the shape that grows most, which changed hands with issue #358: the
    # provider read now fills this group over the 42-day cycle window, and 42 rows of
    # four readings measure ~5,010 -- larger than the widest client upload, which is
    # 14 readings but only ever seven days (the gateway pins an upload to the trend
    # window) and measures ~2,550. What buys the rows is the multi-week reading itself:
    # a three-night sleep collapse outside the trend window was evidence intervals held
    # and the coach never saw. The fixture below carries the provider shape for the
    # same reason this number does.
    "recovery_signals": 5_400,
    # A cycle of stated readings, four numbers and a provenance a day. Set from the
    # combination that measures widest rather than this fixture's mix: a seven-day client
    # upload beside three weeks of stated readings for the days it does not cover, which
    # is what the exclusion in `athlete_evidence.reported_recovery` leaves. Six weeks was
    # measured first and put the whole context at 66,190 against the ceiling below, which
    # is why the read is one cycle (issue #358).
    "reported_recovery": 4_300,
    "subjective_states": 2_000,
    "current_calendar": 2_000,
    "body_measurements": 1_500,
    # The one field here that does not grow with the athlete at all: it is one row per
    # stream this product can read, and the stream vocabulary is a fixed four. What moves
    # it is a fifth stream, which has to arrive in the diff that adds it -- so this is a
    # ceiling on the shape in the strictest sense, and the measured group is 675.
    "evidence_expectations": 1_000,
    # Everything else is a fixed number of rows -- the goal, the frame, the constraints,
    # the baseline, the coverage and freshness tables, the two standing-statement groups.
    # None of them grow with how much the athlete trains, and the test below fails if a
    # field that does arrives without a line here.
}

# There is no ceiling on the whole build. No client receives it whole except through a
# read of every group, and a client result over ``MAX_CLIENT_RESULT_CHARACTERS`` is
# refused at runtime with the pointer to a narrower read -- one more call, never a turn
# that does not happen. What a client is handed on an ordinary turn is one or two
# groups, and those are held in ``test_context_view.READ_CEILINGS``; what a whole
# conversation costs is held in ``test_journey_cost``. A new field is paid for there,
# in the reads it lands in, and with its own line in FIELD_BUDGETS above.

# What one row of `cycle_sessions` costs in *keys*: every key the builder can emit
# present at once, with the one provider-supplied free-text field held at a fixed
# representative width. Measured at 495.
#
# The two halves of that sentence are both deliberate. It is the check the per-field
# ceiling cannot be: a field total rises when a cycle holds more sessions, which is not
# growth in what a session costs, and it falls when the athlete trains less, which is
# not a saving. And it bounds the shape rather than the bytes, because `session_label`
# is the athlete's own title for a session and has no width this repository gets to
# choose -- a longer title is not a change anybody made, so measuring it would make this
# number drift for a reason no diff explains. Anything *added* to a row -- a second
# rendering, a fallback description, a cue -- moves it, and has to be argued for in the
# diff that adds it (AGENTS.md 13).
#
# Raised from 520 for issue #575: every row names the cycle that prescribed it
# (`cycle_start`), and an earlier cycle's row with an activity says where that activity
# came from (`activity_source`). The first is what lets a cycle's first weeks carry the
# previous cycle's sessions as a record a statement cannot act on; the second keeps a
# match made now from passing for the one settled at the time. Measured at 546.
MAX_CYCLE_SESSION_CHARACTERS = 580

# What one activity costs inside `segment_execution`, in each of the two shapes it has.
# This is the per-row half of that field's discipline and the half that survives issue
# #441: a field total moves when the athlete trains more, and these move only when the
# product changes what it carries about one session. Measured at 3,701 for a
# twenty-segment session in full and 581 for the same session as compact rows.
MAX_SEGMENT_ACTIVITY_CHARACTERS = 3_800
MAX_SEGMENT_ROW_ACTIVITY_CHARACTERS = 650


# Every key `assemble_context` can put on `cycle_sessions[].activity` at once: the three
# it always writes, `subjective_feel`, the id a row inside the activity-id window keeps,
# the three that appear by sport applicability, and the provider's own label. No real row
# is required to carry all nine -- a strength row has no distance -- but the ceiling is
# set by the shape that carries the most, not by whichever mix a fixture happens to hold.
WIDEST_CYCLE_SESSION_ACTIVITY = {
    "match_confidence": "matched",
    "duration_minutes": 55,
    "average_hr": 150.0,
    # An integer 1-5, which is what the validator accepts; a string here would measure a
    # shape the product cannot emit.
    "subjective_feel": 5,
    "activity_id": "intervals:i00000000000",
    "distance_km": 10.0,
    "average_pace_sec_per_km": 330,
    "elevation_gain_m": 40.0,
    # Provider text, at a plausible width for one. Fixed on purpose -- see above.
    "session_label": "Chest and Triceps Day",
    # Where the run was recorded, which is what says whether the pace above is a
    # measurement or a treadmill's reading.
    "recorded_indoors": True,
}


def _request() -> ContextRequest:
    return ContextRequest(
        as_of_raw=AS_OF_RAW,
        timezone_name=DEFAULT_TIMEZONE,
        available_days=list(ALL_DAYS),
        session_minutes=DEFAULT_SESSION_MINUTES,
        red_flags={field: False for field in RED_FLAG_FIELDS},
        leg_fatigue="unknown",
        soreness="unknown",
        schedule_changed=None,
        equipment_changed=None,
        extra_unknowns=[],
    )


def _window() -> context_core.BuildWindow:
    return context_core.build_window(_request(), NOW)


def _plan() -> dict[str, Any]:
    """A four-week cycle whose current week prescribes nine sessions."""
    sessions: list[dict[str, Any]] = []
    for offset in range(7):
        day = (dt.date(2026, 1, 5) + dt.timedelta(days=offset)).isoformat()
        sessions.append({
            "session_id": f"strength-{day}",
            "sport": "strength",
            "scheduled_date": day,
            "time_window": None,
            "purpose": "維持上肢肌力，週期內不加量",
            "adaptation": "strength",
            "body_stress": "upper",
            "cost": "moderate",
            "priority": "anchor",
            "planned_minutes": 60,
            "hard": False,
            "fallback": {"action": "reduce", "description": "第五組撐不住就做四下收，不降重量"},
            "execution": {
                "publish_supported": True,
                "external_id": f"event-strength-{offset}",
                "delivery_state": "intervals_accepted",
            },
            "match_status": "planned",
            "prescription": "臥推 5x5 65公斤",
            "plan": {
                "kind": "movement_list",
                "movements": [{
                    "exercise": "bench_press", "display_name": "臥推",
                    "sets": 5, "reps": 5, "load_kg": 65.0, "assist_kg": None,
                    "load_basis": "measured_baseline",
                }],
            },
        })
    for offset, structured in ((3, True), (6, False)):
        day = (dt.date(2026, 1, 5) + dt.timedelta(days=offset)).isoformat()
        steps: list[dict[str, Any]] = [{
            "kind": "work", "name": "輕鬆跑",
            "duration": {"kind": "time", "seconds": 2400},
            "target": {"kind": "hr_ceiling", "unit": "bpm", "ceiling_bpm": 140},
        }]
        if structured:
            steps = [
                {"kind": "work", "name": "熱身",
                 "duration": {"kind": "time", "seconds": 900},
                 "target": {"kind": "open"}},
                {"kind": "repeat", "repetitions": 6, "steps": [
                    {"kind": "work", "name": "快跑",
                     "duration": {"kind": "time", "seconds": 180},
                     "target": {"kind": "pace", "unit": "sec_per_km",
                                "low_seconds_per_km": 310, "high_seconds_per_km": 325}},
                    {"kind": "work", "name": "慢跑恢復",
                     "duration": {"kind": "time", "seconds": 180},
                     "target": {"kind": "open"}},
                ]},
                {"kind": "work", "name": "緩和",
                 "duration": {"kind": "time", "seconds": 600},
                 "target": {"kind": "open"}},
            ]
        sessions.append({
            "session_id": f"running-{day}",
            "sport": "running",
            "scheduled_date": day,
            "time_window": "morning",
            "purpose": "累積可控的閾值刺激",
            "adaptation": "threshold" if structured else "aerobic_base",
            "body_stress": "lower",
            "cost": "hard" if structured else "easy",
            "priority": "anchor" if structured else "flexible",
            "planned_minutes": 55 if structured else 40,
            "hard": structured,
            "fallback": {"action": "replace", "description": "改成 30 分鐘輕鬆跑"},
            "execution": {
                "publish_supported": True,
                "external_id": f"event-running-{offset}",
                "delivery_state": "intervals_accepted",
            },
            "match_status": "planned",
            "prescription": "熱身 15分\n6趟：快跑 3分 配速 5:10-5:25/km、慢跑恢復 3分",
            "plan": {"kind": "time_axis", "name": "VO2max 6×3 分鐘", "steps": steps},
        })
    return {
        "schema_version": "1.0",
        "plan_id": "budget-fixture-plan",
        "version": 4,
        "status": "active",
        "goal": {
            "outcome": "改善可重複的 5K 表現，同時維持下肢肌力",
            "measurement_protocol": "在第 0 天與第 28 天於同一條路線、可比條件下重跑 5K",
        },
        "cycle": {
            "start": "2025-12-15",
            "end": "2026-01-11",
            "primary_adaptation": "threshold",
            "maintenance_adaptation": "strength",
            "planned_evidence": ["每個計畫週完成一次可控的閾值錨點"],
            "adjust_conditions": ["連續兩週未達主要刺激"],
            "stop_conditions": ["疼痛、生病、胸痛、暈眩或異常症狀需要人的判斷"],
            "outlook": [],
        },
        "week": {"start": "2026-01-05", "intent": "保住週四的質量課，維持兩次肌力", "sessions": sessions},
        "athlete_baseline": {
            "threshold_pace_sec_per_km": 370,
            "max_hr": 190,
            "easy_hr_ceiling": 140,
            "longest_recent_run_km": 16.5,
            "weekly_volume_km_4wk_avg": 34.2,
            "max_session_minutes": 90,
            "strength_loads": [
                {"exercise": "bench_press", "display_name": "臥推", "load_kg": 65.0,
                 "assist_kg": None, "scheme": "5x5"},
                {"exercise": "split_squat", "display_name": "分腿蹲", "load_kg": 27.2,
                 "assist_kg": None, "scheme": "5x5"},
                {"exercise": "pull_up", "display_name": "引體向上", "load_kg": None,
                 "assist_kg": 33.0, "scheme": "5x5"},
            ],
        },
    }


def _domain() -> context_core.SourceDomain:
    """Six weeks of provider evidence at nine sessions a week, plus one interval
    session's twenty segments -- the only session the plan prescribed reps on."""
    actuals: list[dict[str, Any]] = []
    for offset in range(41, -1, -1):
        day = (AS_OF_DATE - dt.timedelta(days=offset)).isoformat()
        actuals.append({
            "activity_id": f"intervals:i{200000 + offset}",
            "date": day,
            "sport": "strength",
            "paired_event_id": None,
            "planned_session_id": None,
            "match_confidence": "unmatched",
            "adaptation": "strength",
            "body_stress": "full",
            "cost": "moderate",
            "duration_minutes": 62,
            "distance_km": None,
            "average_pace_sec_per_km": None,
            "average_hr": 91,
            "session_label": "肌力訓練",
            "completion": "completed",
            "elevation_gain_m": None,
            "subjective_feel": None,
        })
        if offset % 7 in (0, 3, 5):
            actuals.append({
                "activity_id": f"intervals:i{300000 + offset}",
                "date": day,
                "sport": "running",
                "paired_event_id": None,
                "planned_session_id": None,
                "match_confidence": "unmatched",
                "adaptation": "aerobic_base",
                "body_stress": "lower",
                "cost": "easy",
                "duration_minutes": 42,
                "distance_km": 7.412,
                "average_pace_sec_per_km": 486,
                "average_hr": 138,
                "session_label": "輕鬆跑",
                "completion": "completed",
                "elevation_gain_m": 24.0,
                "subjective_feel": None,
            })
    coverage = coverage_entry(7)
    trend = {"status": "within_baseline", "observed_days": 7, "expected_days": 7}
    return context_core.SourceDomain(
        sources=[{
            "source": "intervals-icu-api",
            "mode": "direct_rest_readonly",
            "doctor_status": "passed",
            "observed_at": "2026-01-08T12:00:00+00:00",
            "data_through": AS_OF_DATE.isoformat(),
            "sanitized": True,
        }],
        freshness_activities="fresh",
        freshness_recovery="fresh",
        actuals_window_start=AS_OF_DATE - dt.timedelta(days=41),
        activity_days=frozenset(
            AS_OF_DATE - dt.timedelta(days=offset) for offset in range(42)
        ),
        coverage_sleep=coverage,
        coverage_hrv=coverage,
        coverage_resting_hr=coverage,
        recovery_trends={"sleep": trend, "hrv": trend, "resting_hr": trend},
        recent_actuals=actuals,
        # Two activities a week of a type the plan does not hold -- a long cardio class
        # and a walk -- beside the nine planned sessions (issue #558). The shape that
        # grows most, a walk every day, is measured in FIELD_BUDGETS rather than carried
        # here, for the reason `_quality_cadence_context` gives.
        other_activities=[
            {
                "date": (AS_OF_DATE - dt.timedelta(days=offset)).isoformat(),
                "provider_type": "Workout" if offset % 7 == 2 else "Walk",
                "name": "Cardio class" if offset % 7 == 2 else "Walking",
                "duration_minutes": 105 if offset % 7 == 2 else 45,
                "average_hr": 133.0 if offset % 7 == 2 else 98.0,
            }
            for offset in range(41, -1, -1)
            if offset % 7 in (2, 5)
        ],
        # Every distance reached, which is the most rows the field can hold (issue #563).
        best_efforts={
            "source": "intervals-icu-api",
            "window_start": (AS_OF_DATE - dt.timedelta(days=41)).isoformat(),
            "window_end": AS_OF_DATE.isoformat(),
            "effort_fields": list(validation.BEST_EFFORT_ROW_FIELDS),
            "efforts": [
                [
                    distance,
                    pace,
                    (AS_OF_DATE - dt.timedelta(days=offset)).isoformat(),
                    f"intervals:i3000{offset:02d}",
                    False,
                ]
                for distance, pace, offset in ((1000, 396, 8), (5000, 405, 15), (10000, 429, 22))
            ],
        },
        best_efforts_read=True,
        segment_execution={
            "source": "intervals-icu-api",
            "window_start": (AS_OF_DATE - dt.timedelta(days=27)).isoformat(),
            "window_end": AS_OF_DATE.isoformat(),
            "full_detail_start": (AS_OF_DATE - dt.timedelta(days=13)).isoformat(),
            # The full-detail session and the two after it are read by step in
            # step_execution below; the segments keep the quality sessions behind them
            # (issue #575).
            "activities": [
                # Two quality sessions a week for the fourteen days behind the
                # full-detail window -- the heaviest quality cadence the compact shape
                # has to carry, and the whole of what widening to one cycle added
                # (issue #290). Each is the same twenty segments as the session above,
                # which is what makes the ceiling below a comparison of shapes rather
                # than of athletes.
                *(
                    {
                        "activity_id": f"intervals:i3000{offset}",
                        "date": (AS_OF_DATE - dt.timedelta(days=offset)).isoformat(),
                        "sport": "running",
                        "recorded_indoors": False,
                        "segment_fields": list(validation.SEGMENT_ROW_FIELDS),
                        "segment_rows": [
                            ["WORK", 1001.5, 463] for _ in range(20)
                        ],
                    }
                    for offset in (21, 24)
                ),
            ],
        },
        # The same interval session as the full-detail one above, read by the watch's
        # step index: twenty segments are a warm-up, nine passes of a repetition and its
        # recovery, and a cool-down, so eighteen rows (issue #562).
        step_execution={
            "source": "intervals-icu-api",
            "window_start": (AS_OF_DATE - dt.timedelta(days=41)).isoformat(),
            "window_end": AS_OF_DATE.isoformat(),
            "row_fields": list(validation.STEP_ROW_FIELDS),
            # The three most recent structured runs, each the shape of the full-detail
            # session above read by the watch's step index: twenty segments are a
            # warm-up, nine passes of a repetition and its recovery, and a cool-down, so
            # eighteen rows a session (issues #562, #575).
            "sessions": [
                {
                    "activity_id": "intervals:i300008" if offset == 0 else f"intervals:i3000{offset}",
                    "date": (AS_OF_DATE - dt.timedelta(days=offset)).isoformat(),
                    "planned_session_id": f"run-quality-{offset:02d}",
                    "label": "interval_run",
                    "cycle_start": "2025-12-15",
                    "activity_source": "reconciled",
                    "recorded_indoors": False,
                    "steps": [
                        {
                            "name": "暖身",
                            "duration": {"kind": "time", "seconds": 720},
                            "target": {"kind": "open"},
                            "rows": [[1, 720, 1700, 424, 135, 142]],
                        },
                        {
                            "repetitions": 9,
                            "steps": [
                                {
                                    "name": "1公里",
                                    "duration": {"kind": "distance", "meters": 1000},
                                    "target": {
                                        "kind": "pace", "unit": "sec_per_km",
                                        "low_seconds_per_km": 300, "high_seconds_per_km": 310,
                                    },
                                    "rows": [[n, 305, 1000, 305, 168, 176] for n in range(1, 10)],
                                },
                                {
                                    "name": "慢跑恢復",
                                    "duration": {"kind": "time", "seconds": 120},
                                    "target": {"kind": "open"},
                                    "rows": [[n, 120, 250, 480, 150, 160] for n in range(1, 10)],
                                },
                            ],
                        },
                        {
                            "name": "緩和",
                            "duration": {"kind": "time", "seconds": 480},
                            "target": {"kind": "open"},
                            "rows": [[1, 480, 1050, 457, 140, 146]],
                        },
                    ],
                    # A run carried on after the workout ended: the watch recorded it under
                    # no step (65535).
                    "after_workout": [1, 600, 1400, 429, 142, 150],
                }
                # The three most recent of the quality sessions segment_execution holds:
                # read by step, they are not repeated there (issue #575).
                for offset in (0, 14, 17)
            ],
            "unreadable": [],
        },
        run_drift={
            "source": "intervals-icu-api",
            "window_start": (AS_OF_DATE - dt.timedelta(days=13)).isoformat(),
            "window_end": AS_OF_DATE.isoformat(),
            "activities": [{
                "activity_id": f"intervals:i30001{index}",
                "date": (AS_OF_DATE - dt.timedelta(days=index)).isoformat(),
                "first_third": {
                    "average_hr": 131, "average_pace_sec_per_km": 500, "average_cadence_spm": 73, "stance_time_ms": 334,
                },
                "last_third": {
                    "average_hr": 137, "average_pace_sec_per_km": 513, "average_cadence_spm": 71, "stance_time_ms": 332,
                },
            } for index in range(3)],
        },
        set_structure={
            "source": "intervals-icu-api",
            "window_start": (AS_OF_DATE - dt.timedelta(days=13)).isoformat(),
            "window_end": AS_OF_DATE.isoformat(),
            "activities": [{
                "activity_id": f"intervals:i30002{index}",
                "date": (AS_OF_DATE - dt.timedelta(days=index)).isoformat(),
                "work_sets": 24, "under_load_sec": 1008, "recorded_sec": 4728,
                "rest_first_third_sec": 163, "rest_last_third_sec": 142,
                "set_first_third_sec": 42, "set_last_third_sec": 25,
            } for index in range(3)],
        },
        sport_settings_max_hr=190,
        extra_unknowns=[],
    )


def _evidence_groups() -> dict[str, Any]:
    """Every optional group present, each at the size a year-long athlete produces."""
    horizon = context_core.review_horizon_start(_plan(), AS_OF_DATE)
    reported = [{
        "date": (AS_OF_DATE - dt.timedelta(days=offset)).isoformat(),
        "sport": "running",
        "duration_minutes": 40,
        "distance_km": 5.021,
        "subjective_feel": None,
        "note": "測驗後恢復跑 心率壓低",
        "source": "athlete_imported",
        "imported_from": "Garmin via PersonalOS health.db 2025-01 to 2026-01",
        "provider_actual_same_day": True,
    } for offset in range((AS_OF_DATE - horizon).days + 1)]
    # Mostly an upload, with a spoken session every fifth day. The mix is what makes all
    # four `evidence_expectations` rows present in the measurement below: that group's
    # reported-activity row counts spoken sessions only, so a fixture that imported
    # everything would measure a group one row short of the shape the ceiling has to bound.
    history_activities = [{
        "date": (AS_OF_DATE - dt.timedelta(days=offset)).isoformat(),
        "sport": "running" if offset % 3 else "strength",
        "duration_minutes": 45,
        "distance_km": 6.5 if offset % 3 else None,
        "subjective_feel": None,
        "note": None,
        "source": "athlete_imported" if offset % 5 else "athlete_reported",
        "imported_from": (
            "Garmin via PersonalOS health.db 2025-01 to 2026-01" if offset % 5 else None
        ),
    } for offset in range(365)]
    # A year of weekly weigh-ins, of which the six inside the 42-day window are the group
    # above. Unwindowed on purpose: the first day this stream ever produced anything is
    # exactly what the windowed slice cannot see (issue #28).
    measurement_history = [{
        "date": (AS_OF_DATE - dt.timedelta(days=offset * 7)).isoformat(),
        "weight_kg": 72.5,
        "body_fat_pct": 18.0,
        "source": "athlete_reported",
    } for offset in range(53)]
    sets = [{"set": index, "weight_kg": 65.0, "assist_kg": None, "reps": 5, "rpe": None}
            for index in range(1, 6)]
    strength_sessions = [{
        "date": (AS_OF_DATE - dt.timedelta(days=offset)).isoformat(),
        "exercise": "bench_press",
        "category": "upper",
        "sets": copy.deepcopy(sets),
        "notes": ["第五組最後一下卡了一下"],
        "source": "athlete_reported",
    } for offset in range(12)]
    # One movement no baseline names, beside baselines the window holds nothing for
    # (split_squat and pull_up above are never trained in this fixture). This is what
    # makes the unknowns alias-miss line fire (issue #238's second layer), so its cost
    # is measured by this suite instead of assumed bounded.
    strength_sessions.append({
        "date": AS_OF_DATE.isoformat(),
        "exercise": "側平舉",
        "category": "upper",
        "sets": [{"set": 1, "weight_kg": 8.0, "assist_kg": None, "reps": 12, "rpe": None}],
        "notes": [],
        "source": "athlete_reported",
    })
    return {
        "strength_execution": {
            "source": "athlete_reported",
            "window_start": (AS_OF_DATE - dt.timedelta(days=41)).isoformat(),
            "window_end": AS_OF_DATE.isoformat(),
            "sessions": strength_sessions,
        },
        # The widest shape this group can take, which since issue #364 is both origins at
        # once: the client upload's seven days of fourteen readings, and the provider's
        # rows for the twenty-one days the upload does not name. Measured at 6,663.
        #
        # It is also the widest *total*, which is why `reported_recovery` below is empty
        # here: that group only ever holds the days this one does not answer, so a fixture
        # carrying both at maximum would be a context this code cannot produce. Its own
        # ceiling is held by the measurement in the comment beside it rather than by this
        # fixture -- the same rule every ceiling here follows, that the number comes from
        # the shape that grows most and not from the mix on hand.
        "recovery_signals": {
            "source": "intervals-icu-api+client-uploaded:personal-os",
            "window_start": (AS_OF_DATE - dt.timedelta(days=27)).isoformat(),
            "window_end": AS_OF_DATE.isoformat(),
            "days": [{
                "date": (AS_OF_DATE - dt.timedelta(days=offset)).isoformat(),
                "readiness_score": 71.0, "readiness_level": "moderate",
                "hrv_status": "balanced", "hrv_7d_avg_ms": 60.0,
                "acute_load": 412.0, "recovery_time_sec": 43200,
                "body_battery_high": 88.0, "body_battery_low": 21.0,
                "avg_stress": 32.0, "sleep_score": 78.0,
                "sleep_duration_sec": 25200, "sleep_history_score": 74.0,
                "hrv_last_night_ms": 62.0, "resting_hr_bpm": 48.0,
            } for offset in range(7)] + [{
                "date": (AS_OF_DATE - dt.timedelta(days=offset)).isoformat(),
                "sleep_score": 78.0, "sleep_duration_sec": 25200.0,
                "hrv_last_night_ms": 62.0, "resting_hr_bpm": 48.0,
            } for offset in range(7, 28)],
        },
        # Empty, and that is the reachable pairing: the group above answers every day of
        # the window, so nothing is left for this one to hold. Its ceiling is measured at
        # 3,137 for the three weeks it holds when the upload covers only a week.
        "reported_recovery": None,
        "body_measurements": {
            "source": "athlete_reported",
            "window_start": (AS_OF_DATE - dt.timedelta(days=41)).isoformat(),
            "window_end": AS_OF_DATE.isoformat(),
            "measurements": measurement_history[:6],
        },
        "reported_activities": {
            "source": "athlete_reported",
            "window_start": horizon.isoformat(),
            "window_end": AS_OF_DATE.isoformat(),
            "activities": reported,
        },
        "subjective_states": {
            "source": "athlete_reported",
            "window_start": (AS_OF_DATE - dt.timedelta(days=13)).isoformat(),
            "window_end": AS_OF_DATE.isoformat(),
            "states": [{
                "date": (AS_OF_DATE - dt.timedelta(days=offset)).isoformat(),
                "note": "腿還是很沉，睡得不錯但起床沒什麼精神",
                "recorded_at": "2026-01-08T12:00:00+00:00",
            } for offset in range(14)],
        },
        "long_term_goals": {
            "source": "athlete_reported",
            "goals": [{"metric": "半程馬拉松完賽時間", "target": "1:45",
                       "target_date": "2027-03-01", "note": None,
                       "recorded_at": "2026-01-08T12:00:00+00:00"}],
        },
        "training_habits": {
            "days": {"value": {"available_days": ["mon", "tue", "wed", "thu", "fri", "sat"],
                               "unavailable_days": ["sun"]},
                     "basis": "athlete_stated", "recorded_at": "2026-01-08T12:00:00+00:00"},
            "weekly_hours": {"value": {"low": 7, "high": 9},
                             "basis": "observed_from_training",
                             "recorded_at": "2026-01-08T12:00:00+00:00"},
            "sports": {"value": ["running", "strength"], "basis": "athlete_stated",
                       "recorded_at": "2026-01-08T12:00:00+00:00"},
        },
        "training_notes": {
            "source": "athlete_reported",
            "notes": [{"topic": "跑步時段", "statement": "跑步排在早上",
                       "starts_on": "2026-01-08", "review_on": None,
                       "recorded_at": "2026-01-08T12:00:00+00:00", "review_due": False}],
        },
        "training_history_activities": history_activities,
        "training_history_strength_reports": strength_sessions,
        "body_measurement_history": measurement_history,
    }


def _heavy_context() -> dict[str, Any]:
    plan = _plan()
    # Raw store sessions, the shape store.cycle_sessions returns -- assemble_context
    # projects them. Three earlier weeks of the same nine-session week.
    cycle_sessions: list[dict[str, Any]] = []
    for offset in range(1, 25):
        day = (AS_OF_DATE - dt.timedelta(days=offset)).isoformat()
        template = copy.deepcopy(
            plan["week"]["sessions"][7 if offset % 3 else 0]
        )
        template.update(
            session_id=f"cycle-{offset}",
            scheduled_date=day,
            match_status="completed",
            execution={
                "publish_supported": True,
                "external_id": f"event-cycle-{offset}",
                "delivery_state": "intervals_accepted",
            },
        )
        cycle_sessions.append(template)
    report = assemble_context(
        _request(), plan, _window(), _domain(),
        cycle_sessions=cycle_sessions,
        **_evidence_groups(),
    )
    assert report["status"] == "passed", report
    return report["context"]


# How many quality sessions inside the 14-day full-detail window this fixture's athlete
# runs. The heavy fixture above carries one, which was the prescribed cadence when it was
# written; two a week is an ordinary hybrid week and is what issue #441 measures against.
# The number is here rather than inline because what changes with it is which surface
# grows, and that is the whole finding.
QUALITY_CADENCE_FULL_DETAIL = 4


def _twenty_segments() -> list[dict[str, Any]]:
    """One interval session of twenty segments, as the provider grouped it."""
    return [{
        "index": index,
        "provider_type": "WORK",
        "distance_m": 1001.5,
        "moving_time_sec": 463,
        "average_pace_sec_per_km": 462,
        "average_hr": 156.0,
        "max_hr": 171.0,
        "min_hr": 129.0,
        "elevation_gain_m": 1.4,
    } for index in range(20)]


def _quality_cadence_context() -> dict[str, Any]:
    """The heavy fixture at two quality sessions a week rather than one a fortnight.

    Issue #441's fixture. The one thing it changes is ``segment_execution``: four
    twenty-segment sessions inside the 14-day full-detail window instead of one, with
    the same compact rows behind them. Everything else -- the cycle, the lifts, the year
    of history -- is the heavy fixture untouched, so a difference measured between the
    two belongs to this field and to nothing else.

    Why a second fixture rather than a heavier first one: the ceilings in this file are
    calibrated against ``_heavy_context`` and mean what they mean because of it. What
    this one is for is the question those ceilings cannot answer after 1.4 -- *which
    surface* a bigger field lands on, now that the build is retained server-side and the
    model reads a projection of it (``context_view``).
    """
    context = copy.deepcopy(_heavy_context())
    group = context["segment_execution"]
    # The heavy fixture's own newest session is kept verbatim rather than regenerated,
    # so a focus on its day narrows to the identical rows in both fixtures and a test
    # can compare them directly instead of comparing two sizes that happen to agree.
    # The heavy fixture's newest quality session is read by step, so it is not in its
    # segments (issue #575); the cadence here is of sessions that were not -- runs not
    # recorded against a delivered workout, which the provider's grouping alone holds.
    newest = {
        "activity_id": "intervals:i420000",
        "date": AS_OF_DATE.isoformat(),
        "sport": "running",
        "recorded_indoors": False,
        "segments": _twenty_segments(),
    }
    added = [
        {
            **copy.deepcopy(newest),
            "activity_id": f"intervals:i4200{offset}",
            "date": (AS_OF_DATE - dt.timedelta(days=offset)).isoformat(),
        }
        # Two a week across the window, so the edge of the full-detail window is
        # represented as well as the newest session.
        for offset in (3, 7, 10)[: QUALITY_CADENCE_FULL_DETAIL - 1]
    ]
    compact = [row for row in group["activities"] if "segment_rows" in row]
    context["segment_execution"] = {**group, "activities": [newest] + added + compact}
    return context


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


class ContextBudgetTests(unittest.TestCase):
    """One ceiling per field, and the total they have to fit inside together."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.context = _heavy_context()

    def test_every_budgeted_field_fits_its_ceiling(self):
        over = {
            field: (_size(self.context.get(field)), ceiling)
            for field, ceiling in FIELD_BUDGETS.items()
            if _size(self.context.get(field)) > ceiling
        }
        self.assertEqual(
            {}, over,
            "a context field is over its budget (field: actual, ceiling). Raising a "
            "ceiling is a decision: say what the extra buys and what it replaces "
            "(AGENTS.md 13, issue #233)",
        )

    def test_no_single_segment_activity_grows_past_what_one_session_costs(self):
        """The half of `segment_execution`'s discipline that issue #441 keeps.

        A field total answers "how much did this athlete train"; this answers "what does
        one session cost", which is the only one of the two a change to this product
        moves. Both fixtures are checked -- the quality cadence carries four full-detail
        sessions where the heavy one carries a single session, and one activity has to
        fit the same ceiling in both, or the ceiling is measuring the mix again.
        """
        for label, context in (
            ("heavy", self.context), ("quality cadence", _quality_cadence_context())
        ):
            for activity in context["segment_execution"]["activities"]:
                with self.subTest(fixture=label, activity=activity["activity_id"]):
                    ceiling = (
                        MAX_SEGMENT_ACTIVITY_CHARACTERS
                        if "segments" in activity
                        else MAX_SEGMENT_ROW_ACTIVITY_CHARACTERS
                    )
                    self.assertLessEqual(
                        _size(activity), ceiling,
                        "one segment_execution activity now costs more than the budget "
                        "for one; whatever was added to it is paid for by every quality "
                        "session of every later turn",
                    )

    def test_no_single_cycle_row_grows_past_what_a_row_costs(self):
        """Per row, with every key the builder can emit present at once.

        The fixture's own rows are not that shape -- ten of its twenty-four attach
        nothing, and a strength row has no distance -- so the check builds it, which is
        the same rule the field ceilings above follow: bound the shape that carries the
        most, not the mix a fixture happens to hold.
        """
        widest = max(
            _size(
                {
                    **row,
                    "activity": WIDEST_CYCLE_SESSION_ACTIVITY,
                    "activity_evidence": "attached",
                }
            )
            for row in self.context["cycle_sessions"]
        )
        self.assertLessEqual(
            widest, MAX_CYCLE_SESSION_CHARACTERS,
            "one cycle_sessions row now costs more than the budget for a row; whatever "
            "was added to it is paid for by every session of every later turn",
        )

    def test_the_widest_row_shape_is_wider_than_any_row_the_fixture_holds(self):
        """The check above is only worth running while its synthetic shape is the
        larger one. An earlier version of it omitted `session_label` and measured a
        row narrower than one the same fixture already carried, which made it pass
        while claiming to bound something it did not reach.
        """
        widest = max(
            _size(
                {
                    **row,
                    "activity": WIDEST_CYCLE_SESSION_ACTIVITY,
                    "activity_evidence": "attached",
                }
            )
            for row in self.context["cycle_sessions"]
        )
        emitted = max(_size(row) for row in self.context["cycle_sessions"])
        self.assertGreater(
            widest, emitted,
            "the synthetic widest row is narrower than a row the builder emitted; it is "
            "missing a key the builder can write",
        )

    def test_a_walk_every_day_still_fits_its_ceiling(self):
        """The shape the ``other_activities`` budget is set from, built rather than quoted.

        The heavy fixture carries two such activities a week; the ceiling is for an
        athlete who records a walk on every day of the review horizon, and a number in a
        comment is not what holds it.
        """
        walks = [
            {
                "date": (AS_OF_DATE - dt.timedelta(days=offset)).isoformat(),
                "provider_type": "Walk",
                "name": "Walking",
                "duration_minutes": 45,
                "average_hr": 98.0,
            }
            for offset in range(41, -1, -1)
        ]
        domain = dataclasses.replace(_domain(), other_activities=walks)
        report = assemble_context(_request(), _plan(), _window(), domain, **_evidence_groups())
        self.assertEqual("passed", report["status"], report)
        rows = report["context"]["other_activities"]
        horizon = report["context"]["review_frame"]["detail_horizon_start"]
        # Every day from the horizon to as_of, so the measurement is of the whole shape.
        self.assertEqual(
            (AS_OF_DATE - dt.date.fromisoformat(horizon)).days + 1, len(rows)
        )
        self.assertLessEqual(_size(rows), FIELD_BUDGETS["other_activities"])

    def test_a_fully_attached_cycle_still_fits_its_ceiling(self):
        """The shape the `cycle_sessions` ceiling is set from, built rather than claimed.

        The fixture is an athlete who trained ten of its twenty-four prescribed
        sessions. One who trained all of them attaches an activity to every row, and
        that is the shape the ceiling has to admit -- a build that turns a
        fully-trained cycle red is a build that punishes training.

        Each unattached row is given a real activity from the same fixture, chosen by
        which side of the activity-id window the row sits on, so the reconstruction is
        the builder's own output rather than a hand-written approximation. The last
        attempt at this number was hand-written and came out 639 characters low.
        """
        rows = self.context["cycle_sessions"]
        inside = next(
            row["activity"]
            for row in rows
            if row["activity"] and "activity_id" in row["activity"]
        )
        outside = next(
            row["activity"]
            for row in rows
            if row["activity"] and "activity_id" not in row["activity"]
        )
        monday = max(row["week_start"] for row in rows)
        attached = [
            row
            if row["activity"] is not None
            else {
                **row,
                "activity": inside if row["week_start"] >= monday else outside,
                "activity_evidence": "attached",
            }
            for row in rows
        ]
        self.assertLessEqual(
            _size(attached), FIELD_BUDGETS["cycle_sessions"],
            "a cycle whose every session was trained is over the cycle_sessions "
            "ceiling; the ceiling is set from the fixture's mix instead of from the "
            "shape that grows most",
        )

    def test_the_widest_row_shape_carries_every_key_the_builder_can_emit(self):
        """Named against the builder rather than trusted, so a new activity field
        fails here instead of quietly leaving the row ceiling measuring less."""
        emitted: set[str] = set()
        for row in self.context["cycle_sessions"]:
            if isinstance(row.get("activity"), dict):
                emitted |= set(row["activity"])
        self.assertEqual(
            set(), emitted - set(WIDEST_CYCLE_SESSION_ACTIVITY),
            "the builder emits an activity key the widest-row shape does not carry",
        )

    def test_the_quality_cadence_build_is_not_cut_to_fit_a_client_result(self):
        """Issue #441 residual: the retained build may exceed 66,000; that is not a
        reason to drop sessions. The client-facing ceiling is a refusal, not a trim.
        """
        context = _quality_cadence_context()
        self.assertGreater(_size(context), MAX_CLIENT_RESULT_CHARACTERS)
        full = [
            row for row in context["segment_execution"]["activities"] if "segments" in row
        ]
        self.assertEqual(QUALITY_CADENCE_FULL_DETAIL, len(full))
        self.assertTrue(all(len(row["segments"]) == 20 for row in full))

    def test_the_total_stays_tied_to_the_budgets_that_add_up_to_it(self):
        """What no budget line covers stays small.

        Every field that grows is in FIELD_BUDGETS; the allowance is for the fixed-size
        fields nobody budgets individually. A field that starts growing without a line
        of its own fails here.
        """
        budgeted = sum(_size(self.context.get(field)) for field in FIELD_BUDGETS)
        self.assertLessEqual(
            _size(self.context) - budgeted, 4_000,
            "the fields with no budget line now exceed the allowance for fixed-size "
            "rows; whichever one grew belongs in FIELD_BUDGETS",
        )

    def test_every_growing_field_is_budgeted(self):
        """A field nobody wrote a ceiling for is how the last thirteen got through.

        Anything large enough to matter has to appear in FIELD_BUDGETS with a reason
        beside it. This fails when a new field arrives unbudgeted, which is the moment
        to write down what it buys rather than the moment it is already too late.
        """
        unbudgeted = sorted(
            field for field, value in self.context.items()
            if field not in FIELD_BUDGETS and _size(value) > 1_000
        )
        self.assertEqual(
            [], unbudgeted,
            "these context fields exceed 1 KB with no stated budget; add each to "
            "FIELD_BUDGETS with the reason it is read every turn",
        )

    def test_the_training_judgment_is_budgeted_somewhere_else_and_stays_there(self):
        """Why ``coaching_guidance`` is not in the numbers above.

        It rides on every ``startCoachSession`` response, identical every time, which
        makes moving it to the served ``instructions`` look free. It is not: MCP
        prompts are user-controlled by specification, and the instructions field is a
        MAY that claude.ai does not honour -- which is why the text moved *into* the
        response in the first place. The response body is the one channel a client
        cannot decline, so this stays a placement decision that was already made.

        What holds its size is its own ceiling in test_orchestration_prompt.py, and
        this asserts only that the ceiling is real and that this file does not quietly
        keep a second copy of the number.
        """
        self.assertLessEqual(len(training_judgment()), MAX_TRAINING_CHARACTERS)
        self.assertNotIn("coaching_guidance", self.context)


if __name__ == "__main__":
    unittest.main()
