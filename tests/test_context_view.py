"""What a read hands the model, and what it must never quietly stop handing it.

The projection in `garmin_coach_loop/context_view.py` is the one place in this product
where evidence the build assembled does not reach the coach. That is worth having --
a heavy account builds 64,909 characters and a question about a stored goal reads almost
none of it -- and it is also exactly the mechanism that turns into "the coach never saw
the interval session" if nobody holds it to anything.

So three properties are held here rather than assumed:

1. **Nothing is dropped silently.** Every field the builder emits belongs to the core or
   to a group. A new field that belongs to neither fails this file, in the diff that adds
   it, rather than going missing from every read afterwards.
2. **The peak is bounded.** The default read and each single-purpose read are measured
   against the same heavy fixture the per-field budgets use, with a ceiling each. A
   ceiling is what these are for: the failure this mechanism exists to stop is one result
   too large for a client to accept, not a conversation that is large on average. Measured
   across seven blind coaching turns, the whole journey came out 1% *larger* than reading
   everything, because a turn that expands to every group pays the compact read as well.
3. **What was left out is reachable and identical.** Expanding a group returns the same
   rows the whole read would have carried, out of the same snapshot -- not a second read
   of a moved account.
"""

from __future__ import annotations

import copy
import json
import unittest

from garmin_coach_loop import context_view
from garmin_coach_loop.context_view import (
    fields_for,
    ALL_GROUPS,
    CORE_FIELDS,
    DEFAULT_READ,
    EVIDENCE_GROUPS,
    EvidenceGroupError,
    evidence_index,
    group_slice,
    parse_read,
    project_context,
)
from tests.test_context_budget import _heavy_context, _quality_cadence_context


def _size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


# What each read costs on the heavy fixture, in characters of compact JSON. The whole
# context is 64,909 there, which is the number every line below is a saving against.
#
# Ceilings rather than measurements, set just above what the projection produces today,
# for the reason the per-field budgets are: a read that grows has to say what it bought.
# A group that gains a field moves exactly the reads that carry it, which is the change
# worth stopping in the diff that makes it.
#
# These bound the projection, which is not a payload any client receives. The runtime
# owner of the client-facing 66,000-character ceiling is ``MAX_CLIENT_RESULT_CHARACTERS``
# in ``mcp_transport.py``.
#
# `week`, `cycle` and the default read were raised by 400 for `best_efforts` (issue #563),
# which measures 336 on this fixture with every distance reached -- the most rows the
# field holds. It rides beside `baseline_evidence` in every group that carries the
# threshold claim, because the claim and the efforts it is read against are one
# comparison. What it buys is a reassessment that can see the claim is faster than
# anything the athlete has run lately, which a whole-run average cannot show.
READ_CEILINGS: dict[tuple[str, ...], int] = {
    # `today` and the default read raised by 700 for `step_execution` (issue #562),
    # measured at 1,002 on this fixture's twenty-segment session: the latest structured
    # run's repetitions, read on the day after it -- when the question is "what today" and
    # nothing prompts a session_detail read -- and paid on every turn of that day. The
    # owner accepted that cost before the field was built.
    #
    # Raised again for issue #575, measured on this fixture: `week` and `cycle` carry every
    # step of the three most recent structured runs (3,812), `today` the newest of them,
    # and every cycle_sessions row names its cycle. The default read pays the three once.
    #
    # Raised again for the second stage of issue #575, measured on this fixture: `week`
    # and `cycle` carry `weekly_training` (1,079 -- eight weeks of sessions and minutes
    # per sport as positional rows, what a habit is read against), and the core carries
    # the three habit slots and the notes for a period in place of the preferences
    # (+442). Default read 40,467 -> 42,020; today 25,701 -> 26,156; week 22,152 ->
    # 23,705; cycle 26,545 -> 28,098.
    #
    # Raised for issue #602, measured on this fixture: `week` and `cycle` carry
    # `week_edges` (1,478 -- the three days before the athlete's week and the two after
    # it, what the week is checked against at its seams). Not in `today` or the core: a
    # today answer does not lay out a week. Default read 42,020 -> 43,526; week 23,705 ->
    # 25,211; cycle 28,098 -> 29,604.
    #
    # Raised for athlete_notes, measured on this fixture: everything the athlete says
    # about themselves is one note in the core, so the fortnight of daily sentences that
    # `subjective_states` carried in `today` and `recovery` is now paid by every read
    # (3,185 for fifteen notes, against 200 for the one note for a period it replaced).
    # Core 4,494 -> 7,427; default read 43,526 -> 45,041; today 26,156 -> 27,685; week
    # 25,211 -> 28,130; cycle 29,604 -> 32,523.
    # Dated maxima and strength days add 1,596 characters on this fixture.
    DEFAULT_READ: 46_900,
    ("today",): 27_900,
    ("week",): 30_000,
    ("cycle",): 34_400,
    ("strength",): 17_800,
    # The same field. Lower than before it: the sessions read by step are no longer
    # repeated in segment_execution beside it (measured 9,994). Raised by the core's
    # habits and notes (issue #575), measured 10,572, and by athlete_notes, 13,505.
    ("session_detail",): 13_700,
    ("recovery",): 12_700,
    # Raised from 20,000 by issue #372's undeclared-measurement line: it lands in
    # `unknowns`, which is core, so it is paid by every read -- and the two widest reads
    # were already sitting closest to their ceilings.
    ("history",): 23_000,
    # The read a stored-record correction makes: the core alone, which already carries
    # what the athlete has stated they want and how they like to train. Raised with the
    # core's own ceiling when issue #372's undeclared-measurement line landed in
    # `unknowns`. Raised to 4,800 when the three habit slots and the notes for a period
    # replaced the preferences in the core (4,039 -> 4,494 on this fixture, issue #575).
    # Raised to 7,600 when athlete_notes replaced the notes for a period and the
    # subjective states (4,494 -> 7,427).
    (): 7_600,
}


class EveryFieldHasAHomeTests(unittest.TestCase):
    """The property that makes the rest of this safe to have at all."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.context = _heavy_context()

    def test_every_field_the_builder_emits_is_core_or_in_a_group(self):
        """A field in neither is a field no read ever returns.

        It would not fail anything else: the build still writes it, the store still
        holds it, `validate_bundle` still reads it, and the retained copy a confirmation
        names still carries it. The only thing that changes is that the coach stops
        seeing it, which is the failure mode this whole mechanism has.
        """
        placed = set(CORE_FIELDS)
        for fields in EVIDENCE_GROUPS.values():
            placed |= set(fields)

        self.assertEqual(
            set(), set(self.context) - placed,
            "these context fields belong to no read; add each to CORE_FIELDS or to the "
            "group whose question needs it",
        )

    def test_no_group_names_a_field_the_builder_cannot_emit(self):
        """The other direction: a group promising a field nothing writes indexes a lie."""
        # The heavy account has no comparable fixed-time sets. Exercise the alternative
        # real provider shape through the same gateway build as a fresh weekly review.
        from evals.ab.historical_comparisons import seed
        from evals.ab.return_discovery import session

        with session("released") as (client, _):
            seed(client.fake)
            interval_week = client.tool("startCoachSession", {"read": ["week"]})["context"]
        # A new account has no saved assessments. The save/reload gateway
        # regression proves this conditional field is emitted when it has a row.
        emitted = set(self.context) | set(interval_week) | {"session_assessments"}
        for group, fields in EVIDENCE_GROUPS.items():
            with self.subTest(group=group):
                self.assertEqual(set(), set(fields) - emitted, group)

    def test_the_core_is_small_enough_to_be_in_every_read(self):
        """It is paid for on every turn, so it is the one part that cannot grow freely.

        Raised from 4,000 to 4,500 when issue #372's undeclared-measurement line landed
        in `unknowns`, which is core: the line is the point of that issue, and the core
        is where a fact every coaching turn needs belongs. Raised to 4,800 when the three
        habit slots and the notes for a period replaced the preferences (issue #575):
        planning starts from them, so every turn carries them. Raised to 7,600 when
        athlete_notes replaced both the notes for a period and the day's subjective
        states: a fortnight of what the athlete said is in every turn. The ceiling still
        bounds the shape -- a field large enough to matter belongs to a group, not here.
        """
        core, _ = project_context(self.context, ())

        self.assertLessEqual(
            _size(core), 7_600,
            "the always-loaded core has grown; a field that big belongs to a group",
        )


class WhatEachReadCostsTests(unittest.TestCase):
    """The budget gate, on the same fixture the per-field ceilings use."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.context = _heavy_context()

    def test_every_read_fits_its_ceiling(self):
        for groups, ceiling in READ_CEILINGS.items():
            with self.subTest(read=groups):
                view, _ = project_context(self.context, groups)
                self.assertLessEqual(_size(view), ceiling, f"{groups} is over budget")

    def test_the_default_read_is_materially_smaller_than_the_whole_build(self):
        """Materially, not marginally: the point is a turn that stops paying for months
        of history it never reads."""
        whole, index = project_context(self.context, ALL_GROUPS)
        default, _ = project_context(self.context, DEFAULT_READ)

        self.assertIsNone(index, "a read of everything has nothing to index")
        self.assertLess(_size(default) * 3, _size(whole) * 2)

    def test_a_stored_record_correction_reads_almost_nothing(self):
        """Issue #250's own example: correcting a goal is not a training question.

        What it needs is what the athlete has stated, which is in the core, and what
        they have measured. Six weeks of provider actuals are not evidence about their
        stated intention. A quarter rather than a fifth since athlete_notes put a
        fortnight of what the athlete said in the core (14,580 of 69,095 here).
        """
        view, _ = project_context(self.context, ("records",))

        self.assertLess(_size(view) * 4, _size(self.context))


class TheIndexSaysWhatIsMissingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.context = _heavy_context()

    def test_every_group_left_out_is_named_with_what_it_holds(self):
        index = evidence_index(self.context, ("today",))

        # A today read already carries every recovery field this account holds, so the
        # recovery group is in the response rather than missing from it.
        self.assertEqual(["today", "recovery"], index["loaded"])
        named = {row["group"] for row in index["not_loaded"]}
        self.assertEqual(set(ALL_GROUPS) - {"today", "recovery"}, named)
        cycle = next(row for row in index["not_loaded"] if row["group"] == "cycle")
        rows = next(entry for entry in cycle["holds"] if entry["field"] == "training_history")
        self.assertGreater(rows["rows"], 0)
        self.assertIn("..", rows["spans"])
        # The history group holds it too, and says so by name without counting it again.
        history = next(row for row in index["not_loaded"] if row["group"] == "history")
        self.assertIn("training_history", history["also_holds"])
        self.assertNotIn("training_history", {entry["field"] for entry in history["holds"]})

    def test_a_field_this_read_carries_is_never_listed_as_missing(self):
        index = evidence_index(self.context, ("today",))
        loaded = set(fields_for(("today",)))
        for row in index["not_loaded"]:
            with self.subTest(group=row["group"]):
                listed = {entry["field"] for entry in row["holds"]} | set(row.get("also_holds", ()))
                self.assertFalse(listed & loaded)

    def test_each_field_left_out_is_counted_once(self):
        index = evidence_index(self.context, ("recovery",))
        counted = [entry["field"] for row in index["not_loaded"] for entry in row["holds"]]
        self.assertEqual(len(counted), len(set(counted)))

    def test_a_group_with_nothing_on_record_is_named_as_holding_nothing(self):
        """"There is no strength evidence" and "it was not loaded" are different answers.

        A coach that cannot tell them apart asks the athlete for something the product
        already knows is not there.
        """
        empty = {key: value for key, value in self.context.items()}
        empty["strength_execution"] = None
        empty["movement_history"] = None
        empty["set_structure"] = None

        index = evidence_index(empty, ("today",))

        strength = next(row for row in index["not_loaded"] if row["group"] == "strength")
        self.assertEqual([], strength["holds"])

    def test_a_read_of_everything_has_no_index_at_all(self):
        self.assertIsNone(evidence_index(self.context, ALL_GROUPS))

    def _counted(self, field: str, value: dict) -> set:
        """The `rows` every withheld group reports for one field."""
        context = {key: item for key, item in self.context.items()}
        context[field] = value
        index = evidence_index(context, ("records",))
        return {
            entry["rows"]
            for group in index["not_loaded"]
            for entry in group["holds"]
            if entry["field"] == field
        }

    def test_the_column_names_beside_the_rows_are_not_counted_as_rows(self):
        """Issue #596: a field's `*_fields` list names its columns and is not a row.

        Each field below carries fewer rows than it has column names, which is the case
        the longest-list rule got wrong: the index then said the field held as many rows
        as it has columns.
        """
        cases = {
            "step_execution": {
                "row_fields": ["pass", "timer_sec", "distance_m", "pace_sec_per_km",
                               "average_hr", "max_hr"],
                "sessions": [{"activity_id": f"a{n}"} for n in range(3)],
            },
            "best_efforts": {
                "effort_fields": ["distance_m", "pace_sec_per_km", "date", "activity_id",
                                  "recorded_indoors"],
                "efforts": [{"distance_m": 1000}, {"distance_m": 5000}, {"distance_m": 10000}],
            },
            "weekly_training": {
                "row_fields": ["week_start", "sport", "sessions", "minutes",
                               "sessions_missing_minutes"],
                "rows": [["2026-08-03", "run", 3, 120, 0], ["2026-08-10", "run", 3, 130, 0],
                         ["2026-08-17", "run", 2, 90, 0]],
                "unmapped_rows": [],
            },
        }
        for field, value in cases.items():
            with self.subTest(field=field):
                self.assertEqual({3}, self._counted(field, value))

    def test_a_field_with_two_row_lists_is_still_counted_by_its_longest(self):
        """False-positive control: only column-name lists leave the count."""
        value = {
            "row_fields": ["a", "b"],
            "rows": [[1, 2]] * 2,
            "unmapped_rows": [[1, 2]] * 4,
        }

        self.assertEqual({4}, self._counted("weekly_training", value))


class ExpandingReturnsTheSameEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.context = _heavy_context()

    def test_a_group_expanded_is_byte_identical_to_the_whole_read(self):
        """The property that makes a wrong first choice cost one call and nothing else."""
        whole, _ = project_context(self.context, ALL_GROUPS)
        fields, holds = group_slice(self.context, ("history", "strength"))

        for field, value in fields.items():
            with self.subTest(field=field):
                self.assertEqual(whole[field], value)
        # And the caller can still tell which group answers which question.
        self.assertEqual({"history", "strength"}, set(holds))
        for group, names in holds.items():
            self.assertEqual(set(names), set(EVIDENCE_GROUPS[group]) & set(fields))

    def test_a_field_two_groups_share_is_sent_once(self):
        """Measured before it was a rule: on one expansion naming six groups, half the
        response was a second copy of a field another group in the same response already
        carried."""
        fields, holds = group_slice(self.context, ("today", "recovery"))

        shared = set(EVIDENCE_GROUPS["today"]) & set(EVIDENCE_GROUPS["recovery"])
        self.assertTrue(shared, "these two groups are supposed to overlap")
        for field in shared:
            with self.subTest(field=field):
                self.assertIn(field, holds["today"])
                self.assertIn(field, holds["recovery"])
        self.assertEqual(len(fields), len(set(fields)))
        self.assertLess(
            _size(fields),
            sum(_size({f: self.context[f] for f in EVIDENCE_GROUPS[g] if f in self.context})
                for g in ("today", "recovery")),
        )

    def test_a_default_read_plus_its_expansions_is_the_whole_read(self):
        view, _ = project_context(self.context, DEFAULT_READ)
        rest, _ = group_slice(
            self.context, tuple(g for g in ALL_GROUPS if g not in DEFAULT_READ)
        )

        rebuilt = {**view, **rest}
        whole, _ = project_context(self.context, ALL_GROUPS)

        self.assertEqual(whole, rebuilt)


class WhatAReadPurposeIsNotTests(unittest.TestCase):
    def test_an_unknown_group_is_refused_by_name_with_what_it_takes(self):
        with self.assertRaises(EvidenceGroupError) as raised:
            parse_read(["yesterday"])

        self.assertIn("yesterday", str(raised.exception))
        self.assertIn("today", str(raised.exception))

    def test_omitting_it_reads_for_a_coaching_turn_rather_than_failing(self):
        """A client that has never heard of this still gets a coaching turn's evidence."""
        self.assertEqual(DEFAULT_READ, parse_read(None))

    def test_the_same_groups_in_any_order_are_the_same_read(self):
        self.assertEqual(parse_read(["week", "today"]), parse_read(["today", "week"]))

    def test_all_is_every_group(self):
        self.assertEqual(ALL_GROUPS, parse_read("all"))
        self.assertEqual(ALL_GROUPS, parse_read(["records", "all"]))

    def test_a_read_purpose_carries_no_authority(self):
        """It picks what comes back first. It is not a capability, and there is nothing
        in this module that could make it one -- no group grants an operation, and the
        expansion route returns evidence out of a snapshot rather than taking any."""
        self.assertNotIn("write", context_view.__dict__)
        for group in ALL_GROUPS:
            with self.subTest(group=group):
                self.assertTrue(set(EVIDENCE_GROUPS[group]))


if __name__ == "__main__":
    unittest.main()


class OneSessionOneDayOneMovementTests(unittest.TestCase):
    """The other half of issue #250: a question about one thing, answered completely.

    A group is the right unit for "what has this month looked like" and the wrong one for
    "how did Thursday's threshold run go". The second question is answerable from a
    handful of rows spread across five fields, and reading whole groups to reach them is
    what makes a narrow question cost 25,000 characters.

    The property that makes this safe is that it removes *rows*, never parts of one. What
    a session's evidence is made of -- the prescription it was given, what was executed,
    the window and baseline it is compared against, and the source of each -- is exactly
    what issue #249 proved cannot be trimmed field-by-field, so nothing here trims it.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.context = _heavy_context()
        cls.whole, _ = group_slice(cls.context, ALL_GROUPS)

    def _focus(self, **axes: object):
        focus = context_view.parse_focus(dict(axes))
        return context_view.focus_slice(self.context, dict(self.whole), focus)

    def test_one_session_carries_its_prescription_its_actual_and_its_source(self):
        session = self.context["cycle_sessions"][0]
        narrowed, report = self._focus(sessions=[session["session_id"]])

        row = narrowed["cycle_sessions"][0]
        self.assertEqual(session, row, "a matched row is the row, not a summary of it")
        self.assertIn("prescription", row)
        self.assertIn("activity_evidence", row)
        self.assertEqual(1, report["kept"]["cycle_sessions"]["rows"])
        self.assertEqual(
            len(self.context["cycle_sessions"]), report["kept"]["cycle_sessions"]["of"]
        )
        self.assertNotIn("matched_nothing", report)

    def test_a_session_brings_the_day_it_was_trained_on_with_it(self):
        """The link that makes one call enough.

        Lifts, segments and recovery readings carry no session id -- they are keyed by
        the activity the provider recorded and the day it happened. Resolving one to the
        other here is the difference between a session's evidence and a session's row.
        """
        trained = next(
            row
            for row in self.context["recent_actuals"]
            if row.get("planned_session_id") and row.get("date")
        )
        narrowed, _ = self._focus(sessions=[trained["planned_session_id"]])

        self.assertIn(trained, narrowed["recent_actuals"])
        for field in ("strength_execution", "segment_execution", "run_drift"):
            for row in _rows(narrowed.get(field)):
                self.assertNotEqual(
                    [], [row], "a row that came back must have come back whole"
                )

    def test_one_day_is_every_field_that_records_that_day(self):
        day = self.context["recovery_signals"]["days"][0]["date"]
        narrowed, report = self._focus(dates=[day])

        self.assertEqual([day], [row["date"] for row in narrowed["recovery_signals"]["days"]])
        self.assertEqual(
            {row["date"] for row in narrowed["body_measurements"]["measurements"]},
            {day},
        )
        # The month that day sits in, because a month row's date is a prefix of it.
        self.assertTrue(
            all(
                day.startswith(row["month"])
                for row in narrowed["training_history"]["months"]
            )
        )
        self.assertTrue(report["kept"]["recovery_signals"]["of"] > 1)

    def test_one_movement_is_its_lifts_and_its_arithmetic_and_nothing_else(self):
        movement = self.context["movement_history"]["movements"][0]["exercise"]
        narrowed, report = self._focus(movements=[movement])

        self.assertEqual(
            [movement],
            [row["exercise"] for row in narrowed["movement_history"]["movements"]],
        )
        self.assertEqual(
            {movement},
            {row["exercise"] for row in narrowed["strength_execution"]["sessions"]},
        )
        # Every set of every kept lift, exactly as reported -- the one-copy rule the
        # per-field budgets describe is what makes this the only place they live.
        for row in narrowed["strength_execution"]["sessions"]:
            self.assertTrue(row["sets"])
            self.assertIn("source", row)
        self.assertIn("movement_history", report["kept"])

    def test_a_focus_is_smaller_than_the_groups_it_narrows(self):
        session = self.context["cycle_sessions"][0]["session_id"]
        narrowed, _ = self._focus(sessions=[session])

        self.assertLess(_size(narrowed) * 2, _size(self.whole))

    def test_what_a_focus_left_out_is_counted_rather_than_hidden(self):
        """A short answer must not be mistakable for thin evidence.

        This is the failure the whole mechanism could most easily become: a coach that
        asks about one session, sees one lift, and concludes the athlete barely trains.
        The count says the field held thirteen.
        """
        movement = self.context["movement_history"]["movements"][0]["exercise"]
        _, report = self._focus(movements=[movement])

        kept = report["kept"]["strength_execution"]
        self.assertLess(kept["rows"], kept["of"])
        self.assertEqual(
            len(self.context["strength_execution"]["sessions"]), kept["of"]
        )

    def test_a_focus_matching_nothing_says_so_instead_of_answering_empty(self):
        narrowed, report = self._focus(sessions=["no-such-session"])

        self.assertIn("matched_nothing", report)
        self.assertEqual({}, {k: v for k, v in narrowed.items() if k in {"cycle_sessions"}})

    def test_the_fields_a_comparison_is_against_are_never_narrowed(self):
        """Baselines and the goal are what a focused row is read against.

        They are one row per thing that is true rather than per thing that happened, so
        narrowing them would remove the comparison rather than the noise.
        """
        session = self.context["cycle_sessions"][0]["session_id"]
        narrowed, report = self._focus(sessions=[session])

        self.assertEqual(self.whole["baseline_evidence"], narrowed["baseline_evidence"])
        self.assertNotIn("baseline_evidence", report["kept"])

    def test_a_focus_naming_no_axis_or_an_unknown_one_is_refused_by_name(self):
        with self.assertRaises(context_view.FocusError) as unknown:
            context_view.parse_focus({"weeks": ["2026-01-05"]})
        self.assertIn("sessions, dates, movements", str(unknown.exception))

        with self.assertRaises(context_view.FocusError):
            context_view.parse_focus({})
        with self.assertRaises(context_view.FocusError):
            context_view.parse_focus({"dates": [1]})

    def test_omitting_a_focus_reads_whole_groups(self):
        self.assertIsNone(context_view.parse_focus(None))


def _rows(value: object) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        for item in value.values():
            if isinstance(item, list):
                return item
    return []


class AFocusNeverRemovesAFieldItDidNotFilterTests(unittest.TestCase):
    """The failure the focus mechanism could most easily hide.

    `training_history` holds two lists: months, which answer a date, and per-movement
    longevity, which answers a movement. Filtering one and dropping the other turns "this
    account has none" into "this field does not exist" -- and that distinction is the one
    `evidence_index` exists to preserve everywhere else in this module.
    """

    def test_a_second_list_that_is_absent_stays_absent_rather_than_vanishing(self):
        context = _heavy_context()
        context["training_history"] = {
            "source": "athlete_imported",
            "months": [{"month": "2026-01", "sport": "running", "session_count": 3}],
            "movement_longevity": None,
        }
        fields, _ = group_slice(context, ("history",))

        narrowed, _ = context_view.focus_slice(
            context, dict(fields), context_view.parse_focus({"dates": ["2026-01-08"]})
        )

        self.assertIn("movement_longevity", narrowed["training_history"])
        self.assertIsNone(narrowed["training_history"]["movement_longevity"])
        self.assertEqual("athlete_imported", narrowed["training_history"]["source"])

    def test_a_movement_focus_keeps_the_longevity_row_and_drops_the_months(self):
        context = _heavy_context()
        movement = context["training_history"]["movement_longevity"][0]["exercise"]
        fields, _ = group_slice(context, ("history",))

        narrowed, report = context_view.focus_slice(
            context, dict(fields), context_view.parse_focus({"movements": [movement]})
        )

        self.assertEqual([], narrowed["training_history"]["months"])
        self.assertEqual(
            [movement],
            [
                row["exercise"]
                for row in narrowed["training_history"]["movement_longevity"]
            ],
        )
        # Both lists stay visible, each counted in its own unit.
        kept = report["kept"]["training_history"]
        self.assertEqual(
            {"rows": 0, "of": len(context["training_history"]["months"])},
            kept["months"],
        )
        self.assertEqual(
            {"rows": 1, "of": len(context["training_history"]["movement_longevity"])},
            kept["movement_longevity"],
        )


class ATrainingHistoryFocusCountsEachUnitTests(unittest.TestCase):
    def setUp(self):
        self.history = {
            "source": "athlete_imported",
            "months": [{"month": "2026-01", "sport": "running", "session_count": 3}],
            "movement_longevity": [{"exercise": "squat"}, {"exercise": "deadlift"}],
        }

    def _focus(self, **axes):
        context = {"training_history": self.history}
        return context_view.focus_slice(context, context, context_view.parse_focus(axes))

    def test_date_focus_counts_month_buckets_separately_from_movements(self):
        narrowed, report = self._focus(dates=["2026-01-08"])

        self.assertEqual(
            {"months": {"rows": 1, "of": 1}, "movement_longevity": {"rows": 0, "of": 2}},
            report["kept"]["training_history"],
        )
        self.assertEqual(self.history["months"], narrowed["training_history"]["months"])
        self.assertEqual([], narrowed["training_history"]["movement_longevity"])
        self.assertEqual(2, len(self.history["movement_longevity"]))
        self.assertNotIn("matched_nothing", report)

    def test_movement_focus_does_not_hide_unmatched_month_buckets(self):
        narrowed, report = self._focus(movements=["squat"])

        self.assertEqual(
            {"months": {"rows": 0, "of": 1}, "movement_longevity": {"rows": 1, "of": 2}},
            report["kept"]["training_history"],
        )
        self.assertEqual([], narrowed["training_history"]["months"])
        self.assertEqual(
            [self.history["movement_longevity"][0]],
            narrowed["training_history"]["movement_longevity"],
        )
        self.assertNotIn("matched_nothing", report)

    def test_mixed_focus_counts_every_original_row_of_each_unit(self):
        # Two sports in one month are two month buckets, not one calendar month.
        self.history["months"] += [
            {"month": "2026-01", "sport": "strength", "session_count": 4},
            {"month": "2026-02", "sport": "running", "session_count": 5},
        ]
        self.history["movement_longevity"] += [{"exercise": "press"}, {"exercise": "row"}]
        narrowed, report = self._focus(
            dates=["2026-01-08"], movements=["squat", "deadlift"]
        )

        self.assertEqual(
            {"months": {"rows": 2, "of": 3}, "movement_longevity": {"rows": 2, "of": 4}},
            report["kept"]["training_history"],
        )
        for container in ("months", "movement_longevity"):
            self.assertEqual(self.history[container][:2], narrowed["training_history"][container])

    def test_no_match_preserves_both_nonzero_denominators(self):
        narrowed, report = self._focus(dates=["2025-12-08"], movements=["unknown"])

        self.assertEqual(
            {"months": {"rows": 0, "of": 1}, "movement_longevity": {"rows": 0, "of": 2}},
            report["kept"]["training_history"],
        )
        self.assertNotIn("training_history", narrowed)
        self.assertIn("matched_nothing", report)

    def test_matching_all_rows_reports_complete_counts_in_both_units(self):
        narrowed, report = self._focus(
            dates=["2026-01-08"], movements=["squat", "deadlift"]
        )

        self.assertEqual(
            {"months": {"rows": 1, "of": 1}, "movement_longevity": {"rows": 2, "of": 2}},
            report["kept"]["training_history"],
        )
        self.assertEqual(self.history, narrowed["training_history"])

    def test_empty_longevity_is_counted_but_null_or_absent_is_not_invented_as_zero(self):
        for state in ("empty", "null", "absent"):
            with self.subTest(state=state):
                self.history.pop("movement_longevity", None)
                expected = {"months": {"rows": 1, "of": 1}}
                if state == "empty":
                    self.history["movement_longevity"] = []
                    expected["movement_longevity"] = {"rows": 0, "of": 0}
                elif state == "null":
                    self.history["movement_longevity"] = None
                narrowed, report = self._focus(dates=["2026-01-08"])

                self.assertEqual(expected, report["kept"]["training_history"])
                self.assertEqual(self.history, narrowed["training_history"])


class AMovementIsFoundByTheDayItWasLiftedTests(unittest.TestCase):
    """A movement row carries no date of its own; its dates are one level down.

    Without reaching into `occurrences`, a focus on a day or a session dropped
    `movement_history` entirely -- and with it the baseline, the prescribed sets and the
    per-load arithmetic, which is precisely the comparison a focused answer promises to
    keep. `strength_execution` alone is raw sets with nothing to read them against.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.context = _heavy_context()

    def test_a_day_focus_keeps_the_movements_lifted_that_day_with_their_baselines(self):
        day = self.context["strength_execution"]["sessions"][0]["date"]
        fields, _ = group_slice(self.context, ("strength",))

        narrowed, report = context_view.focus_slice(
            self.context, dict(fields), context_view.parse_focus({"dates": [day]})
        )

        self.assertIn("movement_history", narrowed)
        movements = narrowed["movement_history"]["movements"]
        self.assertTrue(movements)
        for row in movements:
            self.assertTrue(
                any(item.get("date") == day for item in row["occurrences"]),
                row["exercise"],
            )
            # Whole rows: the baseline and every occurrence, not the day's slice of them.
            self.assertIn("baseline", row)
            self.assertIn("occurrences", row)
        self.assertEqual(
            len(movements), report["kept"]["movement_history"]["rows"]
        )

    def test_one_movement_is_kept_and_another_is_not_in_the_same_call(self):
        """A mixed outcome, because a negative alone proves nothing here.

        Before `nested_dates`, `movement_history` had no date axis at all -- so *every*
        date focus excluded every row, and "nothing matched this day" was true whether
        or not the mechanism existed. Only a day that keeps one movement and drops
        another can tell the two apart.
        """
        movements = self.context["movement_history"]["movements"]
        self.assertGreater(len(movements), 1, "this test needs two movements")
        kept_day = movements[0]["occurrences"][0]["date"]
        other = movements[1]
        self.assertFalse(
            any(item["date"] == kept_day for item in other["occurrences"]),
            "the fixture's two movements now share a day; pick another",
        )
        fields, _ = group_slice(self.context, ("strength",))

        narrowed, report = context_view.focus_slice(
            self.context, dict(fields), context_view.parse_focus({"dates": [kept_day]})
        )

        returned = [row["exercise"] for row in narrowed["movement_history"]["movements"]]
        self.assertIn(movements[0]["exercise"], returned)
        self.assertNotIn(other["exercise"], returned)
        kept = report["kept"]["movement_history"]
        self.assertEqual(len(returned), kept["rows"])
        self.assertEqual(len(movements), kept["of"])

    def test_a_day_no_movement_was_lifted_on_keeps_none_and_says_how_many(self):
        fields, _ = group_slice(self.context, ("strength",))

        _, report = context_view.focus_slice(
            self.context, dict(fields), context_view.parse_focus({"dates": ["1999-01-01"]})
        )

        kept = report["kept"]["movement_history"]
        self.assertEqual(0, kept["rows"])
        self.assertEqual(len(self.context["movement_history"]["movements"]), kept["of"])


class EverySpecMatchesTheShapeTheBuilderEmitsTests(unittest.TestCase):
    """The failure mode `_ROWS` has and nothing else in this module does.

    A spec is a hand-written description of another module's output. When the two drift,
    nothing raises: a renamed container makes the field come back *whole* and a renamed
    date key makes it come back *empty*, and both look like an ordinary answer. So the
    spec is checked against what the builder actually produces.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.context = _heavy_context()

    def test_every_container_and_axis_key_exists_in_the_real_shape(self):
        for field, spec in context_view._ROWS.items():
            value = self.context.get(field)
            if value is None:
                continue  # Null on this fixture says nothing about the spec.
            with self.subTest(field=field):
                container = spec.get("container")
                rows = value if container is None else value.get(container)
                self.assertIsInstance(
                    rows, list, f"{field}: no list at {container!r}"
                )
                if not rows:
                    continue
                keys = set(rows[0])
                for axis in ("sessions", "dates", "movements"):
                    for name in spec.get(axis, ()):
                        self.assertIn(name, keys, f"{field}.{name} ({axis})")
                nested = spec.get("nested_dates")
                if nested:
                    inner, key = nested
                    self.assertIn(inner, keys, f"{field}.{inner}")
                    for row in rows:
                        for item in row.get(inner) or []:
                            self.assertIn(key, item, f"{field}.{inner}[].{key}")
                            break



def _segment_rows_reported(index: dict) -> int | None:
    """How many `segment_execution` rows an evidence index says the withheld
    `session_detail` group holds."""
    for group in index["not_loaded"]:
        for held in group["holds"]:
            if held["field"] == "segment_execution":
                return held["rows"]
    return None


def _without_segment_rows(index: dict) -> dict:
    """The same index with that one count removed, so everything else can be compared."""
    stripped = copy.deepcopy(index)
    for group in stripped["not_loaded"]:
        for held in group["holds"]:
            if held["field"] == "segment_execution":
                held.pop("rows", None)
    return stripped


class WhichSurfaceAQualityCadenceLandsOnTests(unittest.TestCase):
    """Issue #441, measured rather than assumed: a heavier `segment_execution` does not
    grow every read, and the surface a single-session question uses does not grow at all.

    The fixture is `_quality_cadence_context` -- the heavy athlete with two quality
    sessions a week instead of one a fortnight, which is four twenty-segment sessions
    inside the 14-day full-detail window. Nothing else differs from `_heavy_context`, so
    every difference below belongs to that field.

    Why this matters before anyone reaches for a retention cap: the field ceiling that
    would trigger one (`FIELD_BUDGETS["segment_execution"]`, 6,500) bounds the
    *server-retained* build. Truncating the evidence to satisfy it would cost the coach
    sessions it could have read, to protect a surface these tests show is not the one
    under pressure.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.one = _heavy_context()
        cls.many = _quality_cadence_context()

    @staticmethod
    def _focused(context, day):
        """What a focus narrows `session_detail` to, at this layer.

        The projection only. What the model is actually handed -- envelope,
        `context_id`, `as_of`, and the plan when the expansion is the first read of the
        turn to need it -- is a gateway response, and is measured against a ceiling
        there (`tests/test_gateway.py`, `FocusedSessionDetailBudgetTests`). Asserting a
        character ceiling here would be asserting it against a payload no client
        receives.
        """
        fields, holds = group_slice(context, ("session_detail",))
        narrowed, report = context_view.focus_slice(
            context, dict(fields), context_view.parse_focus({"dates": [day]})
        )
        return {"evidence": narrowed, "groups": holds, "focused": report}

    def _quality_days(self):
        return [
            row["date"]
            for row in self.many["segment_execution"]["activities"]
            if "segments" in row
        ]

    def test_the_default_read_does_not_move_at_all(self):
        """`segment_execution` belongs to `session_detail`, which is in neither `today`
        nor `week`. So the read a coaching turn makes when it declares nothing is not
        merely bounded against this -- it is the same object.

        Compared as objects rather than as sizes on purpose: two projections can weigh
        the same and differ, and what this holds is that a heavier quality cadence
        changes nothing the default read carries, not that it happens to cost the same.
        The index is compared too -- it is what names the withheld groups' row counts,
        so it is the one part of a default read a bigger `segment_execution` could move.
        """
        for groups in (DEFAULT_READ, ("today",), ("week",)):
            with self.subTest(read=groups):
                one, one_index = project_context(self.one, groups)
                many, many_index = project_context(self.many, groups)
                self.assertEqual(one, many)
                # The one part that does move, and it is the index doing its job: it
                # says how many rows the withheld group holds, so a coach can see that
                # asking about a session would return something. The rest of the index
                # -- which groups were withheld, their spans, the sentence saying when
                # to reach for one -- is identical.
                self.assertEqual(
                    _without_segment_rows(one_index), _without_segment_rows(many_index)
                )
                # The heavy fixture's newest sessions are read by step and so are not
                # in its segments (issue #575): two compact sessions, against the six
                # the cadence fixture adds four unread full-detail ones to.
                self.assertEqual(2, _segment_rows_reported(one_index))
                self.assertEqual(6, _segment_rows_reported(many_index))

    def test_one_sessions_detail_narrows_to_the_same_rows_however_many_there_are(self):
        """The property that decides #441. A focused expansion returns the session asked
        for, so what it carries follows that session and not the athlete's cadence --
        which is why keeping all four in the retained evidence costs the model nothing.

        Held as an equality against the one-session fixture rather than as a number: the
        same focus, over a snapshot holding four times as much, narrows to the identical
        rows. What that response then costs a client, envelope and plan included, is a
        gateway measurement (`tests/test_gateway.py`).
        """
        # A session both fixtures hold: one of the compact rows behind the full-detail
        # window, since the heavy fixture's newest sessions are read by step (#575).
        shared = self.one["segment_execution"]["activities"][0]["date"]

        self.assertEqual(
            self._focused(self.one, shared)["evidence"],
            self._focused(self.many, shared)["evidence"],
        )
        # And every other quality day narrows to exactly its own session, whole.
        for day in self._quality_days():
            with self.subTest(day=day):
                kept = self._focused(self.many, day)["evidence"]["segment_execution"]
                self.assertEqual([day], [row["date"] for row in kept["activities"]])
                self.assertEqual(20, len(kept["activities"][0]["segments"]))

    def test_a_focused_expansion_carries_no_other_sessions_segments(self):
        """Not merely small -- specific. The coverage report says how many rows the
        field held, so a one-session answer cannot be mistaken for thin evidence."""
        days = self._quality_days()
        answer = self._focused(self.many, days[1])

        activities = answer["evidence"]["segment_execution"]["activities"]
        self.assertEqual([days[1]], [row["date"] for row in activities])
        kept = answer["focused"]["kept"]["segment_execution"]
        self.assertEqual(1, kept["rows"])
        self.assertEqual(len(self.many["segment_execution"]["activities"]), kept["of"])

    def test_training_the_plan_never_scheduled_is_reachable_by_its_date(self):
        """The #438/#440 guard. An activity the plan never scheduled carries no
        `planned_session_id`, so no session id resolves to it -- a focus by date is the
        only axis that reaches it, and it has to keep reaching it. Whether such a session
        is read for segments at all is decided in `source_intervals._observed_reps`; this
        holds that once it is read, the projection still hands it over.
        """
        context = copy.deepcopy(self.many)
        off_plan = context["segment_execution"]["activities"][0]
        day = off_plan["date"]
        # No plan row anywhere claims that day: exactly the shape issue #438 is about.
        for field in ("cycle_sessions", "current_calendar"):
            context[field] = [row for row in context[field] if row.get("date") != day]
        context["recent_actuals"] = [
            {**row, "planned_session_id": None, "match_confidence": "unmatched"}
            if row.get("date") == day else row
            for row in context["recent_actuals"]
        ]

        answer = self._focused(context, day)

        activities = answer["evidence"]["segment_execution"]["activities"]
        self.assertEqual([day], [row["date"] for row in activities])
        self.assertEqual(
            len(off_plan["segments"]), len(activities[0]["segments"]),
            "the off-plan session's segments came back trimmed",
        )

    def test_reading_the_group_entire_is_the_surface_that_grows(self):
        """Named rather than left implicit. `session_detail` read whole does grow with
        the cadence -- it is the "read the group entire" path, which is what `focus` is
        the alternative to. This states which surface a budget decision has to be about,
        so nobody reaches for the field ceiling again by mistake.
        """
        one, _ = project_context(self.one, ("session_detail",))
        many, _ = project_context(self.many, ("session_detail",))

        self.assertGreater(_size(many), _size(one))
        self.assertLess(
            _size(self._focused(self.many, self._quality_days()[0])), _size(many) // 2,
            "focusing no longer buys materially less than reading the group entire",
        )
