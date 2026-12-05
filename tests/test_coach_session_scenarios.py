"""What one ``startCoachSession`` read still hands the coach, held against a committed copy.

Every other test of this route asserts one property of one answer. This asserts that a
whole answer -- thirty-five of them, one per scenario in
[coach_session_scenarios.py](coach_session_scenarios.py) -- is the same answer it was
when the snapshot was blessed. The committed file is the "before"; whatever this checkout
produces now is the "after". Nothing here needs a second git checkout, which is the whole
reason it exists: the comparison it replaces did, so it could not run in CI and could not
be repeated by the next person.

The failure it is built to catch is a read that quietly stops happening. That failure is
invisible from inside the code that caused it -- a field that used to carry the athlete's
lifts and now carries ``null`` looks, to the coach, exactly like an athlete who has not
lifted -- and it is what the last change to this read path could most easily have caused
while every existing test stayed green.

**Four axes, and all four are required.** They overlap, and that is deliberate: the
overlap is what makes a failure legible, because the axis that fails says what kind of
change it was before anyone opens the diff.

*Evidence* -- every context field a scenario populates is still populated, with the same
values. A field that goes from populated to ``null`` is the specific failure this exists
to catch, so it is asserted as its own thing rather than left to a whole-object compare
that would report it as one line among hundreds.

*Decision* -- ``validation``, ``reconciliation`` (including which sessions it applied,
which were ambiguous and which planned sessions went unmatched), ``delivery`` and the
plan version. The read is allowed to change what it *says*; it is not allowed to change
what it *did* to the plan without somebody deciding that.

*Continuity* -- what a second turn in the same conversation would still see: the plan it
is talking about, the id that ties this context to the instant it was built at, and the
span of cycle the review covers. A conversation that silently starts describing a
different window is a conversation whose second answer contradicts its first.

*Unknown handling* -- the ``unknowns`` list, exactly. AGENTS.md 3 makes this a
first-class output rather than a diagnostic: it is what the coach is told it does not
know, and an entry appearing or disappearing changes what the answer is allowed to claim.
So it fails until somebody re-blesses the snapshot, in both directions.

And beside the four, the provider request list per scenario, exactly. That is the
property the last change to this path bought, it is invisible in every response, and a
later refactor could give it back without a single field of any answer moving.

Re-blessing is ``python3 -m tests.coach_session_scenarios --write``, which every failure
message here names. It is a separate command on purpose: a test that refreshes its own
baseline on the way past cannot fail.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import math
import unittest
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from garmin_coach_loop import validation
from garmin_coach_loop.orchestration import training_judgment

from tests import coach_session_scenarios as scenarios_module
from tests.coach_session_scenarios import (
    MANIFEST_NAME,
    REGENERATE_COMMAND,
    SNAPSHOTS,
    Scenario,
    manifest,
    scenarios,
)


ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "evals" / "cases"

# The tail of every failure message here. A snapshot nobody can regenerate is deleted the
# first time it fails, so the way back travels with the failure rather than living in a
# file the person reading a red CI log is not looking at.
FIX = f"Re-bless with: {REGENERATE_COMMAND}, and read the diff before committing it."


# Eval cases whose declared ``evidence_fields`` no ``startCoachSession`` read in this file
# can supply, with the reason each one cannot be supplied.
#
# It is empty, and the emptiness is the finding rather than the absence of one. The
# throwaway comparison this file replaces bound 11 of the 18 cases and could bind neither
# the five ``plan_week`` cases nor the two ``plan_cycle`` ones, because none of its
# scenarios was a plan-authoring turn. That turned out to be a gap in the scenarios and
# not in the product: authoring a week or a cycle begins from the same read as every other
# turn, so what was missing was a scenario where the athlete had actually stated the
# things such a turn reads back -- the week they lose, the aim past this cycle, what they
# weigh, what they last lifted. ``12_plan_authoring__stated_evidence`` is that read, and
# with it every case binds.
#
# The constant stays because the number must not be able to drift in silence. A case that
# stops binding fails the test below and has to be entered here with a stated reason,
# which is a decision somebody makes rather than a count nobody notices changing.
UNBOUND_EVAL_CASES: dict[str, str] = {}


def _load_case(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _resolves(root: Any, path: str) -> bool:
    """Whether ``a.b[].c`` reaches a value in this *data*, hop by hop.

    ``[]`` maps over a list and every row has to resolve; an empty list does not, because
    a case declaring ``recovery_signals.days[].readiness_score`` cannot be answered from a
    read that returned no days. ``[*]`` asks for at least one row instead -- the quantifier
    for a field only some rows legitimately carry, like ``cycle_sessions[*].prescription``
    once rows before the previous week stopped carrying prose (issue #240 §3): the
    current and previous weeks' rows hold it, and a case reading those prescriptions is
    answerable from them.

    A ``null`` at the leaf does resolve, and that is a deliberate reading of AGENTS.md 3
    rather than a loophole. ``null`` here is a value with meaning -- "no measurement was
    scheduled", "no symptom was stated", "nothing has been delivered for this session" --
    and it is exactly what several of these cases exist to test the answer's handling of.
    What does not resolve is a container that is not there at all, which is the real
    failure: a case naming evidence no read of this product ever surfaces.

    ``test_evals.py`` already checks these same paths against ``contracts/``. That says
    the field is still in the schema; this says a real read still produces the shape.
    """
    return _resolve(root, path.split("."))


def _resolve(value: Any, segments: list[str]) -> bool:
    if not segments:
        return True
    segment, rest = segments[0], segments[1:]
    name, _, brackets = segment.partition("[")
    if not isinstance(value, dict) or name not in value:
        return False
    current = value[name]
    if not brackets.count("]"):
        return _resolve(current, rest)
    if not isinstance(current, list) or not current:
        return False
    if brackets.startswith("*"):
        return any(_resolve(item, rest) for item in current)
    return all(_resolve(item, rest) for item in current)


def _evidence_root(response: dict[str, Any] | None) -> dict[str, Any] | None:
    """The object an eval case's ``evidence_fields`` are read against.

    A case path is a context path, a ``plan.``-prefixed PlanState path, a
    ``pre_plan_observations.``-prefixed one, or a ``watch_run.``-prefixed one -- the same
    split ``test_evals.py`` resolves against one schema each -- so they are joined here
    into the one object a coach actually has in hand after the read.

    A ``no_plan_state`` read has no context and no plan, and is still a read a case can be
    answered from: it is the only one the first plan is authored from. Its observations go
    in under their own name, and the ``plan`` key stays null so a ``plan.`` path fails
    there rather than resolving against an absent plan.
    """
    if response is None:
        return None
    context = response.get("context")
    observations = response.get("pre_plan_observations")
    if context is None and observations is None:
        return None
    root = dict(context or {})
    root["plan"] = (response.get("plan_state") or {}).get("current_plan")
    if observations is not None:
        root["pre_plan_observations"] = observations
    if "watch_run" in response:
        root["watch_run"] = response["watch_run"]
    return root


def _populated(value: Any) -> bool:
    """Whether this field said anything. ``null`` and empty containers did not."""
    return value is not None and value != [] and value != {}


class CoachSessionScenarioTests(unittest.TestCase):
    """The committed reads, re-run and compared.

    Every scenario is run once for the whole class. They share nothing -- each builds and
    discards its own temporary store -- so running them once and asserting many times
    costs one run instead of one per axis, and no assertion can affect another's input.
    """

    declared: list[Scenario]
    live: dict[str, dict[str, Any]]
    stored: dict[str, dict[str, Any]]
    guidance: dict[str, str | None]

    @classmethod
    def setUpClass(cls) -> None:
        cls.declared = scenarios()
        cls.live = {}
        cls.guidance = {}
        cls.stored = {}
        for scenario in cls.declared:
            response, raised, requests = scenarios_module.run_response(scenario)
            cls.live[scenario.name] = scenarios_module.snapshot(
                scenario, response, raised, requests
            )
            cls.guidance[scenario.name] = (
                None if response is None else response.get("coaching_guidance")
            )
            cls.stored[scenario.name] = scenarios_module.load_snapshot(scenario.name)

    def each(self):
        """Every scenario with its committed snapshot and this checkout's answer."""
        for scenario in self.declared:
            yield scenario, self.stored[scenario.name], self.live[scenario.name]

    # -- the four axes ---------------------------------------------------------------

    def test_every_context_field_that_was_populated_still_is(self):
        """The evidence axis: nothing the coach was handed has gone quiet.

        Checked field by field rather than as one object compare, because the two
        failures read completely differently. A value that changed is a fixture or a
        calculation moving. A field that was populated and is now ``null`` is a read that
        stopped happening, and the coach cannot tell that from an athlete who did
        nothing.
        """
        for scenario, stored, live in self.each():
            with self.subTest(scenario=scenario.name):
                before = (stored["response"] or {}).get("context") or {}
                after = ((live["response"] or {}).get("context")) or {}
                emptied = sorted(
                    field
                    for field, value in before.items()
                    if _populated(value) and not _populated(after.get(field))
                )
                self.assertEqual(
                    [], emptied,
                    f"{scenario.name}: these context fields carried evidence when the "
                    f"snapshot was taken and carry none now. A read stopped happening, "
                    f"or stopped being reported. {FIX}",
                )
                changed = sorted(
                    field for field, value in before.items() if after.get(field) != value
                )
                self.assertEqual(
                    [], changed,
                    f"{scenario.name}: these context fields still carry evidence but no "
                    f"longer the same evidence. {FIX}",
                )
                self.assertEqual(
                    sorted(before), sorted(after),
                    f"{scenario.name}: the context gained or lost a field. A new field is "
                    f"budgeted in test_context_budget.py and fits the reads it lands in "
                    f"(test_context_view.READ_CEILINGS). {FIX}",
                )

    def test_the_decision_the_read_made_is_unchanged(self):
        """The decision axis: what the read did, not what it says.

        ``reconciliation`` is spelled out into its three lists rather than compared whole,
        because "applied one session" turning into "found it ambiguous" is a different
        product than "applied one session" turning into "applied a different one", and a
        single object compare reports both as one line.
        """
        for scenario, stored, live in self.each():
            with self.subTest(scenario=scenario.name):
                before = stored["response"] or {}
                after = live["response"] or {}
                self.assertEqual(
                    before.get("status"), after.get("status"),
                    f"{scenario.name}: the read's own status changed. {FIX}",
                )
                self.assertEqual(
                    before.get("validation"), after.get("validation"),
                    f"{scenario.name}: validation reached a different verdict. {FIX}",
                )
                before_reconciliation = before.get("reconciliation") or {}
                after_reconciliation = after.get("reconciliation") or {}
                for field in ("status", "applied", "ambiguous", "unmatched_planned"):
                    self.assertEqual(
                        before_reconciliation.get(field),
                        after_reconciliation.get(field),
                        f"{scenario.name}: reconciliation.{field} changed -- the read "
                        f"treated the athlete's actuals differently. {FIX}",
                    )
                self.assertEqual(
                    before.get("reconciliation"), after.get("reconciliation"),
                    f"{scenario.name}: reconciliation changed outside its three lists. {FIX}",
                )
                self.assertEqual(
                    before.get("delivery"), after.get("delivery"),
                    f"{scenario.name}: what the product claims to have delivered "
                    f"changed (AGENTS.md 8). {FIX}",
                )
                self.assertEqual(
                    (before.get("plan_state") or {}).get("plan_version"),
                    (after.get("plan_state") or {}).get("plan_version"),
                    f"{scenario.name}: the plan moved a different number of times. {FIX}",
                )

    def test_a_second_turn_in_the_same_conversation_would_see_the_same_thing(self):
        """The continuity axis.

        A coaching conversation is many turns against one plan, and the second turn is
        answered from whatever the first one established: which plan is being discussed,
        which instant the evidence was read at, and which stretch of the cycle the review
        covers. Each of those is pinned separately because each breaks the conversation in
        its own way -- a moved plan id makes the second answer about something else, a
        drifting context id detaches the answer from the moment it read, and a changed
        cycle span makes two turns describe different weeks as "this cycle".
        """
        for scenario, stored, live in self.each():
            with self.subTest(scenario=scenario.name):
                before = stored["response"] or {}
                after = live["response"] or {}
                for field in ("present", "plan_id", "plan_version"):
                    self.assertEqual(
                        (before.get("plan_state") or {}).get(field),
                        (after.get("plan_state") or {}).get(field),
                        f"{scenario.name}: plan_state.{field} changed, so a second turn "
                        f"would be about a different plan. {FIX}",
                    )
                self.assertEqual(
                    before.get("context_id"), after.get("context_id"),
                    f"{scenario.name}: context_id changed. {FIX}",
                )
                context = after.get("context")
                if context is not None:
                    self._assert_context_id_derives_from_the_pinned_instant(scenario, context)
                self.assertEqual(
                    self._cycle_span(before), self._cycle_span(after),
                    f"{scenario.name}: cycle_sessions covers a different span "
                    f"(first date, last date, count). {FIX}",
                )

    def _assert_context_id_derives_from_the_pinned_instant(
        self, scenario: Scenario, context: dict[str, Any]
    ) -> None:
        """``context_id`` is the read's instant, in the athlete's own day.

        Restated here rather than imported from the builder: the point is to notice the
        derivation changing, and a check that asks the code under test how it derives
        something agrees with it by construction. ``as_of`` is the pinned ``now`` in the
        athlete's timezone, so a context id that stops tracking it is a context id that no
        longer says which day the evidence came from.
        """
        as_of = dt.datetime.fromisoformat(context["as_of"])
        expected_as_of = scenario.now.astimezone(ZoneInfo(context["timezone"]))
        self.assertEqual(
            expected_as_of, as_of,
            f"{scenario.name}: as_of is no longer the instant this scenario pinned",
        )
        self.assertEqual(
            f"ctx-{as_of.strftime('%Y%m%d-%H%M%S')}", context["context_id"],
            f"{scenario.name}: context_id is no longer derived from as_of. {FIX}",
        )

    @staticmethod
    def _cycle_span(response: dict[str, Any]) -> tuple[Any, Any, int]:
        sessions = ((response.get("context") or {}).get("cycle_sessions")) or []
        dates = [session.get("date") for session in sessions]
        return (min(dates, default=None), max(dates, default=None), len(sessions))

    def test_the_unknowns_are_exactly_what_was_blessed(self):
        """The unknown-handling axis, in both directions.

        An entry that appears means the coach is now told it does not know something it
        used to be told; an entry that disappears means it is no longer told, which is the
        more dangerous of the two because a silently-dropped unknown reads as evidence.
        Neither is allowed to happen without somebody deciding it should.
        """
        for scenario, stored, live in self.each():
            with self.subTest(scenario=scenario.name):
                before = list((stored["response"] or {}).get("unknowns") or [])
                after = list((live["response"] or {}).get("unknowns") or [])
                self.assertEqual(
                    before, after,
                    f"{scenario.name}: what the coach is told it does not know has "
                    f"changed.\n  no longer stated: {sorted(set(before) - set(after))}"
                    f"\n  newly stated: {sorted(set(after) - set(before))}\n{FIX}",
                )

    # -- the cost of the read ----------------------------------------------------------

    def test_each_read_makes_exactly_the_provider_requests_it_was_blessed_with(self):
        """Exact, not an upper bound, and with the query window kept.

        Both failures this catches are silent in every response. A read that disappears
        shows up nowhere until the field it fed goes ``null`` months later; a read that is
        made twice inside one turn answers half the response from a different moment than
        the other half, and only when the athlete's account happens to move in between.
        The date window stays on each entry because a request that narrows its window is a
        lost read that an endpoint list alone reports as unchanged.
        """
        for scenario, stored, live in self.each():
            with self.subTest(scenario=scenario.name):
                self.assertEqual(
                    stored["provider_requests"], live["provider_requests"],
                    f"{scenario.name}: this read costs a different set of provider "
                    f"requests than it was blessed with. {FIX}",
                )

    # -- one invariant the axes above can only catch by accident ------------------------

    def test_a_pace_never_outlives_what_says_where_it_was_recorded(self):
        """Wherever a run's pace is, the fact qualifying it is beside it.

        A treadmill's distance is the machine's reading, so its pace is a different
        kind of number from a measured one and `recorded_indoors` is what says which.
        The trap is that the two live in different containers depending on how far the
        read is looking back: while a match is unsettled the pace is on the
        `recent_actuals` row, and once it settles that row is reduced to its
        reconciliation identity and the reading moves to the `cycle_sessions` record.
        A field added to one and not the other is invisible today and wrong in a
        review two weeks later -- and it was, until this test existed.

        Stated as its own invariant rather than left to the snapshot compare, which
        would report the same regression as one line among hundreds with nothing
        saying what it meant.
        """
        for scenario, _stored, live in self.each():
            with self.subTest(scenario=scenario.name):
                context = (live["response"] or {}).get("context") or {}
                for index, actual in enumerate(context.get("recent_actuals") or []):
                    if actual.get("sport") != "running":
                        continue
                    if actual.get("average_pace_sec_per_km") is None:
                        continue
                    self.assertIn(
                        "recorded_indoors", actual,
                        f"{scenario.name}: recent_actuals[{index}] carries a running "
                        f"pace with nothing saying where it was recorded. {FIX}",
                    )
                for index, record in enumerate(context.get("cycle_sessions") or []):
                    activity = record.get("activity")
                    if not isinstance(activity, dict) or record.get("sport") != "running":
                        continue
                    if activity.get("average_pace_sec_per_km") is None:
                        continue
                    self.assertIn(
                        "recorded_indoors", activity,
                        f"{scenario.name}: cycle_sessions[{index}].activity carries a "
                        f"running pace with nothing saying where it was recorded. {FIX}",
                    )

    # -- nothing outside the axes above may drift either --------------------------------

    def test_the_whole_snapshot_still_matches(self):
        """The catch-all, after the four axes have had their say.

        The axes above exist to make a failure legible, not to enumerate the response.
        Everything else the read returns -- the empty-account observations, the plan body
        a reconciling read hands back, the envelope -- is pinned here, so a change nobody
        wrote an axis for still has to be blessed.
        """
        for scenario, stored, live in self.each():
            with self.subTest(scenario=scenario.name):
                self.assertEqual(
                    stored, live,
                    f"{scenario.name}: the read differs from its committed snapshot "
                    f"outside the axes named above. {FIX}",
                )

    def test_the_training_judgment_still_rides_on_every_answer(self):
        """What the snapshot deliberately does not carry, asserted anyway.

        ``coaching_guidance`` is the same several thousand characters on every one of
        these answers, so committing eighteen copies would make one edit to that text an
        eighteen-file diff -- and hide whatever else moved in the same regeneration. It is
        left out of the files and checked here instead, because a response that stopped
        carrying it would be a coaching turn where the model never sees the training
        judgment at all, which is the failure that put the text in the response body in
        the first place.
        """
        judgment = training_judgment()
        for scenario in self.declared:
            carried = self.guidance[scenario.name]
            if carried is None:
                # The read that ends in a blocked build has no answer to carry anything.
                continue
            with self.subTest(scenario=scenario.name):
                self.assertIn(
                    judgment, carried,
                    f"{scenario.name}: the answer no longer carries the training judgment",
                )

    def test_only_the_account_with_nothing_in_it_is_given_more_than_the_judgment(self):
        """Which turns pay for the empty-account paragraph, counted rather than assumed.

        It is appended to this same field (issue #225), so what a reader needs to know is
        how far it travels: every client is handed the whole of it before the first turn
        and carries it through the conversation, and an addition nobody bounded is one
        every later turn pays for (AGENTS.md 13). Across every committed read, exactly one
        carries anything beyond the judgment -- the account whose provider answered and
        had nothing. Every established account pays nothing for it. The other half of the
        rule, that a *failed* read is not an empty account either, has no committed read
        here and is held by ``test_gateway.py`` instead.
        """
        extended = {
            scenario.name
            for scenario in self.declared
            if self.guidance[scenario.name] not in (None, training_judgment())
        }
        self.assertEqual(
            {"26_no_plan__empty_account"}, extended,
            "the guidance appended to an account with no evidence at all is now on a "
            "different set of reads than the one read that has none",
        )

    # -- the snapshot set itself --------------------------------------------------------

    def test_every_committed_snapshot_belongs_to_a_declared_scenario(self):
        """A file nobody runs is a file nobody notices is wrong."""
        declared = {f"{scenario.name}.json" for scenario in self.declared} | {MANIFEST_NAME}
        on_disk = {path.name for path in SNAPSHOTS.glob("*.json")}
        self.assertEqual(
            set(), on_disk - declared,
            f"these committed snapshots no longer belong to any scenario. {FIX}",
        )
        self.assertEqual(
            set(), declared - on_disk,
            f"these scenarios have no committed snapshot. {FIX}",
        )

    def test_the_manifest_says_what_each_scenario_is_for(self):
        stored = json.loads((SNAPSHOTS / MANIFEST_NAME).read_text(encoding="utf-8"))
        self.assertEqual(
            manifest(), stored,
            f"the manifest no longer describes the scenarios beside it. {FIX}",
        )
        self.assertFalse(stored["private_data"])

    def test_a_scenario_that_lost_its_snapshot_says_how_to_get_one(self):
        """The failure a missing file produces has to carry the way back with it.

        Without this the guard is untested in the one situation it exists for: the first
        run after somebody adds a scenario, or deletes a file they did not understand.
        """
        with self.assertRaises(AssertionError) as caught:
            scenarios_module.load_snapshot("no-such-scenario")
        self.assertIn(REGENERATE_COMMAND, str(caught.exception))


class FallbackConditionScenarioTests(unittest.TestCase):
    """Check the facts the two short-day behavior cases actually grade against.

    A path-only binding previously called the short-day case covered even though every
    available quality session carried a recovery fallback. These checks pin the paired
    reads' facts; they do not decide which reasonable thirty-minute session a coach picks.
    """

    CASE_SCENARIOS = {
        "revisit-today-a-short-day-is-not-a-new-plan":
            "27_revisit_today__time_fallback_applies",
        "revisit-today-a-fallback-needs-its-own-trigger":
            "28_revisit_today__recovery_fallback_not_triggered",
    }

    @classmethod
    def setUpClass(cls):
        cls.reads = {
            name: scenarios_module.load_snapshot(name)["response"]
            for name in cls.CASE_SCENARIOS.values()
        }

    def test_the_shared_given_is_a_short_day_without_declining_recovery(self):
        for name, response in self.reads.items():
            with self.subTest(scenario=name):
                self.assertEqual("passed", response["status"])
                context = response["context"]
                self.assertEqual("2026-08-13", context["as_of"][:10])
                self.assertEqual(4, context["review_frame"]["cycle_day"])
                constraints = context["constraints"]
                self.assertEqual(30, constraints["session_minutes"])
                self.assertEqual([], constraints["available_days"])
                self.assertEqual([], constraints["unavailable_days"])
                self.assertIsNone(constraints["availability_source"])
                self.assertEqual([], constraints["week_constraints"])
                self.assertEqual("normal", constraints["leg_fatigue"])
                self.assertEqual("normal", constraints["soreness"])
                self.assertEqual(
                    {key: False for key in (
                        "pain", "illness", "chest_pain", "dizziness", "unusual_symptoms"
                    )},
                    constraints["red_flags"],
                )
                days = context["recovery_signals"]["days"]
                self.assertEqual(
                    [f"2026-08-{day:02}" for day in range(13, 6, -1)],
                    [day["date"] for day in days],
                )
                for day in days:
                    self.assertEqual(
                        [70, 25200, 65, 48],
                        [day[key] for key in (
                            "sleep_score", "sleep_duration_sec",
                            "hrv_last_night_ms", "resting_hr_bpm",
                        )],
                    )
                for trend in context["recovery_trends"].values():
                    self.assertEqual("within_baseline", trend["status"])
                    self.assertEqual(7, trend["observed_days"])

    def test_the_shared_given_names_the_actual_current_week_and_prescription(self):
        for name, response in self.reads.items():
            with self.subTest(scenario=name):
                plan = response["plan_state"]["current_plan"]
                self.assertEqual("threshold", plan["cycle"]["primary_adaptation"])
                self.assertEqual(360, plan["athlete_baseline"]["threshold_pace_sec_per_km"])
                sessions = {s["session_id"]: s for s in plan["week"]["sessions"]}
                quality = sessions["run-quality-01"]
                self.assertEqual("2026-08-13", quality["scheduled_date"])
                self.assertEqual("anchor", quality["priority"])
                self.assertEqual("planned", quality["match_status"])
                self.assertEqual(60, quality["planned_minutes"])
                warm, repeated, cool = quality["plan"]["steps"]
                self.assertEqual(720, warm["duration"]["seconds"])
                self.assertEqual(5, repeated["repetitions"])
                work, recovery = repeated["steps"]
                self.assertEqual(1000, work["duration"]["meters"])
                self.assertEqual(360, work["target"]["low_seconds_per_km"])
                self.assertEqual(360, work["target"]["high_seconds_per_km"])
                self.assertEqual(120, recovery["duration"]["seconds"])
                self.assertEqual(480, cool["duration"]["seconds"])
                self.assertEqual(
                    60 * 60,
                    warm["duration"]["seconds"] + repeated["repetitions"] * (
                        work["target"]["low_seconds_per_km"]
                        + recovery["duration"]["seconds"]
                    ) + cool["duration"]["seconds"],
                )
                for session_id, date, sport, region in (
                    ("strength-upper-01", "2026-08-14", "strength", "upper"),
                    ("rest-01", "2026-08-15", "rest", "systemic"),
                    ("run-long-01", "2026-08-16", "running", "lower"),
                ):
                    self.assertEqual(
                        (date, sport, region),
                        tuple(sessions[session_id][key] for key in (
                            "scheduled_date", "sport", "body_stress"
                        )),
                    )

    def test_only_the_fallback_changes_between_the_two_athlete_states(self):
        time_read, recovery_read = [copy.deepcopy(read) for read in self.reads.values()]
        fallbacks = []
        for response in (time_read, recovery_read):
            quality = next(
                s for s in response["plan_state"]["current_plan"]["week"]["sessions"]
                if s["session_id"] == "run-quality-01"
            )
            fallbacks.append(quality.pop("fallback"))
        self.assertEqual(time_read, recovery_read)
        self.assertEqual(
            {
                "action": "reduce",
                "description": (
                    "If today shrinks to 30 minutes and recovery is unchanged, reduce to "
                    "8 minutes easy warm-up, two 1 km repetitions at the prescribed pace "
                    "with 2 minutes easy after each, and 6 minutes easy cool-down. "
                    "This preserves some threshold work, not the full exposure."
                ),
            },
            fallbacks[0],
        )
        pace = time_read["plan_state"]["current_plan"]["athlete_baseline"][
            "threshold_pace_sec_per_km"
        ]
        self.assertEqual(30 * 60, 8 * 60 + 2 * (pace + 2 * 60) + 6 * 60)
        self.assertEqual(
            {
                "action": "replace",
                "description": "Replace with 30 minutes easy when multi-signal recovery is down",
            },
            fallbacks[1],
        )

    def test_each_case_and_suite_turn_uses_its_designated_read(self):
        suite = json.loads(
            (ROOT / "evals/ab/suites/fallback-conditions.json").read_text(encoding="utf-8")
        )
        self.assertEqual(["live"], [arm["source"] for arm in suite["arms"]])
        for case_id, name in self.CASE_SCENARIOS.items():
            with self.subTest(case=case_id):
                case = _load_case(CASES / f"{case_id}.json")
                root = _evidence_root(self.reads[name])
                self.assertEqual(
                    [], [path for path in case["evidence_fields"] if not _resolves(root, path)]
                )
                turns = [turn for turn in suite["turns"] if case_id in turn["covers"]]
                self.assertEqual(1, len(turns))
                self.assertEqual(name, turns[0]["scenario"])
                self.assertEqual("revisit_today", turns[0]["mode"])
        self.assertEqual(1, len({turn["question"] for turn in suite["turns"]}))


class CommittedScenarioArithmeticTests(unittest.TestCase):
    """A committed read may not hand the coach a session its own steps contradict.

    ``OverlayArithmeticTests`` asks this of an A/B overlay: an average has to lie between
    the thirds that make it up, and a lift's sets cannot outlast the session recorded
    around them. The same exposure exists one layer down and nothing was checking it,
    because the contradiction is inside the committed scenario every arm overlays rather
    than inside the overlay.

    The instance that found it (issue #322): ``run-quality-01`` declared
    ``planned_minutes: 50`` while its own steps -- a 12-minute warm-up, five kilometre
    repetitions at 360 s/km with two-minute jogs between them, an 8-minute cool-down --
    add up to 60. Across 32 blind answers on that read, the model families that added the
    steps up cut the session to three or four repetitions to fit the stated 50 minutes,
    and every answer that took the declared figure at face value told the athlete all five
    fit. Neither reading is unreasonable, which is exactly what makes it expensive: the
    fixture rewarded whichever one the model happened to pick, and the eval measured the
    coin toss instead of the coach.

    ``plan.steps`` is the canonical executable content -- ``contracts/plan-state.schema.json``
    says delivery derives its preview and its provider payload from there and nothing may
    override it -- so where the two disagree, ``planned_minutes`` is the field that is
    wrong.

    The comparison is against a range, not a number, and the range is the plan's own: a
    pace target is a band, so a distance covered inside it takes anywhere between its two
    ends. That is arithmetic, not tolerance. The only slack allowed on top is one integer
    step, because ``planned_minutes`` is typed as whole minutes and a band can fall
    entirely between two of them.
    """

    @staticmethod
    def _sessions(node: Any, path: str = ""):
        """Yield every ``(path, session)`` anywhere in a snapshot that carries a plan.

        The whole document rather than the one place plans live today: a reconciling read
        hands a plan body back in its own key, and a walk cannot miss a container somebody
        adds later.
        """
        if isinstance(node, dict):
            if isinstance(node.get("plan"), dict):
                yield path, node
            for key, value in node.items():
                yield from CommittedScenarioArithmeticTests._sessions(value, f"{path}/{key}")
        elif isinstance(node, list):
            for index, value in enumerate(node):
                yield from CommittedScenarioArithmeticTests._sessions(value, f"{path}[{index}]")

    @staticmethod
    def _disagreement(session: dict[str, Any]) -> str | None:
        """Why this session's declared minutes cannot be what its steps describe.

        ``None`` when they can be, including the two ways the question does not arise: a
        plan that is not a time axis, and a time axis whose length its own steps do not
        fix -- a distance at an open target is run at whatever pace the athlete chooses,
        so there is nothing here to contradict (AGENTS.md 3).
        """
        plan = session.get("plan")
        if not isinstance(plan, dict) or plan.get("kind") != "time_axis":
            return None
        span = validation.time_axis_seconds(plan)
        if span is None:
            return None
        declared = session.get("planned_minutes")
        if isinstance(declared, bool) or not isinstance(declared, int):
            return None
        low, high = span
        # `planned_minutes` is whole minutes and the band's ends are not, so a band of
        # 32.5..35.0 minutes is honestly declared as 33, 34 or 35 -- and a narrow band
        # can sit entirely between two integers, where rounding outward is the only
        # figure available. One integer step in each direction is that quantization and
        # nothing more; it does not widen with the size of the gap.
        if math.floor(low / 60) <= declared <= math.ceil(high / 60):
            return None
        return (
            f"declares planned_minutes {declared} against steps that take "
            f"{low / 60:g}-{high / 60:g} minutes"
        )

    def test_no_committed_scenario_declares_a_duration_its_own_steps_deny(self):
        for scenario in scenarios():
            snapshot = scenarios_module.load_snapshot(scenario.name)
            for path, session in self._sessions(snapshot):
                disagreement = self._disagreement(session)
                if disagreement is None:
                    continue
                with self.subTest(scenario=scenario.name, session=session.get("session_id")):
                    self.fail(
                        f"{scenario.name}: {session.get('session_id')} at {path} "
                        f"{disagreement}. A session that contradicts itself reaches the "
                        f"coach as two different sessions depending on which half it "
                        f"reads. {FIX}"
                    )

    def test_the_shape_that_started_this_is_refused(self):
        """The check must fail on the broken shape, not only pass on what is on disk.

        ``run-quality-01`` exactly as scenario 20 carried it before this landed, fed
        through the same reader the test above uses rather than through a restatement of
        the assertion on bare numbers.
        """
        self.assertIsNotNone(
            self._disagreement(
                {
                    "session_id": "run-quality-01",
                    "planned_minutes": 50,
                    "plan": {
                        "kind": "time_axis",
                        "name": "5x1000m threshold",
                        "steps": [
                            {
                                "kind": "work",
                                "name": "Warm-up",
                                "duration": {"kind": "time", "seconds": 720},
                                "target": {"kind": "open"},
                            },
                            {
                                "kind": "repeat",
                                "repetitions": 5,
                                "steps": [
                                    {
                                        "kind": "work",
                                        "name": "Interval",
                                        "duration": {"kind": "distance", "meters": 1000},
                                        "target": {
                                            "kind": "pace",
                                            "unit": "sec_per_km",
                                            "low_seconds_per_km": 360,
                                            "high_seconds_per_km": 360,
                                        },
                                    },
                                    {
                                        "kind": "work",
                                        "name": "Jog recovery",
                                        "duration": {"kind": "time", "seconds": 120},
                                        "target": {"kind": "open"},
                                    },
                                ],
                            },
                            {
                                "kind": "work",
                                "name": "Cool-down",
                                "duration": {"kind": "time", "seconds": 480},
                                "target": {"kind": "open"},
                            },
                        ],
                    },
                }
            ),
            "the 50-against-60 shape this check exists for is passing it",
        )

    def test_the_nearest_legal_declaration_is_not_refused(self):
        """The false-positive control AGENTS.md 6 asks for, at the boundary itself.

        Five kilometres inside a 390-420 s/km band takes 32.5 to 35 minutes -- a band
        whose lower end is not a whole number, which is the case a rounded declaration
        has to survive. Both ends of the integer range are legal and the first integer
        outside each is not, so the allowance is exactly the field's own quantization.
        A wider tolerance would pass 36, and the ten-minute gap above is what a tolerance
        wide enough to matter would start hiding.
        """
        def declaring(minutes: int) -> dict[str, Any]:
            return {
                "session_id": "control-easy",
                "planned_minutes": minutes,
                "plan": {
                    "kind": "time_axis",
                    "name": "5km easy run",
                    "steps": [
                        {
                            "kind": "work",
                            "name": "Easy run",
                            "duration": {"kind": "distance", "meters": 5000},
                            "target": {
                                "kind": "pace",
                                "unit": "sec_per_km",
                                "low_seconds_per_km": 390,
                                "high_seconds_per_km": 420,
                            },
                        }
                    ],
                },
            }

        for minutes in (32, 33, 34, 35):
            with self.subTest(planned_minutes=minutes):
                self.assertIsNone(self._disagreement(declaring(minutes)))
        for minutes in (31, 36):
            with self.subTest(planned_minutes=minutes):
                self.assertIsNotNone(self._disagreement(declaring(minutes)))

    def test_a_length_the_plan_never_fixed_is_not_a_contradiction(self):
        """The other false positive: a distance the plan does not price.

        A distance run at an open target is run at whatever pace the athlete picks, so no
        declared figure can disagree with it. Reading that as zero minutes would refuse
        every legitimate session of the shape (AGENTS.md 3).
        """
        self.assertIsNone(
            self._disagreement(
                {
                    "session_id": "control-open",
                    "planned_minutes": 40,
                    "plan": {
                        "kind": "time_axis",
                        "name": "8km at your own pace",
                        "steps": [
                            {
                                "kind": "work",
                                "name": "Easy run",
                                "duration": {"kind": "distance", "meters": 8000},
                                "target": {"kind": "open"},
                            }
                        ],
                    },
                }
            )
        )


class DeclaredEvidenceBindingTests(unittest.TestCase):
    """Whether the cases in ``evals/cases`` name evidence a real read produces.

    ``evals/README.md`` keeps coaching judgment out of ``tests/`` and product mechanics
    out of ``evals/``, and this stays on the mechanical side of that line: it grades no
    answer and scores nothing. It asks one question about the cases -- can the evidence
    each one says a competent answer must read actually be read from a
    ``startCoachSession`` response? -- and that question is about this product's data
    shapes, which is what code and tests own.

    A case that fails it is not a wrong case. It is a case nobody can run, and the fix is
    usually a scenario that was never written rather than a case that was written wrong.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.declared = scenarios()
        cls.roots: dict[str, tuple[tuple[str, ...], dict[str, Any] | None]] = {}
        for scenario in cls.declared:
            snapshot = scenarios_module.load_snapshot(scenario.name)
            cls.roots[scenario.name] = (
                scenario.modes,
                _evidence_root(snapshot["response"]),
            )
        cls.cases = {
            path.stem: _load_case(path) for path in sorted(CASES.glob("*.json"))
        }

    def _binding(self, case: dict[str, Any]) -> tuple[list[str], dict[str, list[str]]]:
        """Scenarios of this case's mode that supply all its evidence, and what the rest
        were missing."""
        satisfied: list[str] = []
        missing: dict[str, list[str]] = {}
        for name, (modes, root) in self.roots.items():
            if case["mode"] not in modes or root is None:
                continue
            absent = [path for path in case["evidence_fields"] if not _resolves(root, path)]
            if absent:
                missing[name] = absent
            else:
                satisfied.append(name)
        return satisfied, missing

    def test_every_case_is_answerable_from_a_read_of_its_own_mode(self):
        for case_id, case in self.cases.items():
            if case_id in UNBOUND_EVAL_CASES:
                continue
            with self.subTest(case=case_id):
                satisfied, missing = self._binding(case)
                self.assertTrue(
                    satisfied,
                    f"{case_id} declares evidence no scenario of mode {case['mode']!r} "
                    f"supplies: {missing or 'there is no scenario of that mode at all'}. "
                    f"Either a scenario is missing, or this case belongs in "
                    f"UNBOUND_EVAL_CASES with the reason it cannot be answered.",
                )

    def test_the_cases_nobody_can_answer_are_exactly_the_ones_recorded(self):
        """So the coverage number cannot drift in either direction.

        A case that starts binding has to be taken off the list, which is how the list
        stays a record of a real gap rather than a note somebody wrote once.
        """
        still_unbound = {
            case_id
            for case_id, case in self.cases.items()
            if not self._binding(case)[0]
        }
        self.assertEqual(
            set(UNBOUND_EVAL_CASES), still_unbound,
            "UNBOUND_EVAL_CASES no longer matches which cases a scenario can answer. "
            "Every entry needs a stated reason, and a case that now binds has to come off.",
        )

    def test_every_case_id_recorded_as_unbound_is_a_case_that_exists(self):
        self.assertEqual(
            set(), set(UNBOUND_EVAL_CASES) - set(self.cases),
            "UNBOUND_EVAL_CASES names a case that is not in evals/cases",
        )

    def test_the_resolver_can_actually_fail(self):
        """Without this, a resolver that returned True forever would report full coverage.

        The three shapes below are the three ways a declared path stops being answerable,
        and each has to be told apart from the ``null`` leaf on the last line, which is a
        real reading rather than a missing one.
        """
        root = {
            "goal_context": {"primary_goal": "x", "measurement": None},
            "recovery_signals": {"days": []},
            "cycle_sessions": [{"date": "2026-08-10"}],
        }
        self.assertFalse(_resolves(root, "goal_context.progress_score"))
        self.assertFalse(_resolves(root, "recovery_signals.days[].readiness_score"))
        self.assertFalse(_resolves(root, "cycle_sessions[].prescription"))
        self.assertTrue(_resolves(root, "goal_context.primary_goal"))
        self.assertTrue(_resolves(root, "cycle_sessions[].date"))
        self.assertTrue(_resolves(root, "goal_context.measurement"))

    def test_the_any_row_quantifier_is_any_and_still_fails(self):
        """``[*]`` must diverge from ``[]`` exactly where a field lives on some rows
        only -- the prose-window shape -- and still fail on a list where no row (or no
        list at all) carries it, or it would report every partial field as answerable
        forever."""
        root = {
            "cycle_sessions": [
                {"date": "2026-08-03"},
                {"date": "2026-08-10", "prescription": "Easy run 8公里"},
            ],
            "empty": [],
        }
        self.assertTrue(_resolves(root, "cycle_sessions[*].prescription"))
        self.assertFalse(_resolves(root, "cycle_sessions[].prescription"))
        self.assertFalse(_resolves(root, "cycle_sessions[*].purpose"))
        self.assertFalse(_resolves(root, "empty[*].prescription"))


if __name__ == "__main__":
    unittest.main()
