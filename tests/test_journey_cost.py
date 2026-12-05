"""The journey ceilings, so a regression fails here rather than in a release note.

`journey_cost.py` says what this measures and why one call's ceiling is not enough. This
file is the gate: four common journeys, two arms each, with a ceiling on the candidate
arm and one property that matters more than any number -- the candidate arm must not
cost *more* than reading everything, on the journeys it was built for.
"""

from __future__ import annotations

import datetime as dt
import shutil
import unittest

from tests.journey_cost import JOURNEY_NAMES, JourneyDriver, report, run_all
from tests.test_gateway import (
    GatewayTestCase,
    TOKEN_A,
    WEEKLY_CHANGE,
    load,
    schema_rich_change_request,
)


# Characters of compact JSON for the whole journey, sent plus received, on the fixture
# account below. Ceilings rather than measurements, set above what this checkout
# produces, for the reason every other budget in this repository is: a journey that grows
# has to say what it bought.
#
# Raised once, by ~900 characters on every journey, and what it bought is the
# execution-trend / declared-outcome split in `hybrid_training.md` (issue #467). The
# whole of that text rides every refresh as `coaching_guidance`, which is why one
# paragraph moves all four numbers at once and why the cost is stated here rather than
# absorbed. What it fixes is a coach answering "cannot tell" about a visible,
# direction-consistent trend because the cycle's measurement protocol was never run.
#
# Raised again by 500 on the three journeys it crossed, for `best_efforts` (issue #563):
# the fastest 1, 5 and 10 km the provider recorded, which ride the `week` and `cycle`
# groups beside the threshold claim they are read against, so a journey that reads both
# pays for it twice (measured +500 to +552 against the base, +201 on the day question).
# What it fixes is a reassessment keeping pace targets from a claim no recent run came
# near, because nothing in the read stated an effort.
#
# Raised again, by 500 to 800, for the planning reads of issue #575: the three most recent
# structured runs' repetitions in `week` and `cycle`, the newest in `today`, and each
# cycle_sessions row naming its cycle. Measured at 27,857, 32,677, 32,223 and 54,175, each
# over its previous ceiling. What it buys is a week planned from where the last sessions
# of a kind left off, across the cycle boundary.
#
# Raised again for the second stage of issue #575: `weekly_training` in `week` and `cycle`
# (sessions and minutes per sport for each of up to eight weeks) and the three habit
# slots and the notes for a period in the core, in place of the preferences. Measured at
# 28,050, 33,570, 33,081 and 55,139. What it buys is a habit -- days, weekly time,
# sports -- read beside the weeks it is about.
#
# Raised again for issue #602, on the one journey that reads the `week` group: `week_edges`,
# the three days before the athlete's week and the two after it. Measured at 55,741
# (+602). What it buys is a week planned with what its Monday follows and what its Sunday
# leads into in view, rather than copying a fixed menu across the seam unseen.
CANDIDATE_CEILINGS: dict[str, int] = {
    "what_should_i_do_today": 28_200,
    "correct_a_goal_then_move_thursday": 33_700,
    "how_did_thursdays_session_go": 33_200,
    "review_the_week_and_roll_it": 55_900,
}

# The one journey the candidate arm does not win, and by how much. A day question
# answered narrowly and then expanded to one session makes two calls where reading
# everything makes one, and this fixture's whole account is small enough that the second
# call's fixed cost -- envelope, index, group map -- is not repaid. Measured at +1,640
# characters, +6%.
#
# It is bounded rather than hidden. The mechanism's claim is a ceiling on any single
# result and a cheap narrow turn on a real account, not that every journey is smaller;
# a heavy account reads 59,744 characters for every group and 4,399-9,748 for one
# session, median 5,765 (`test_context_view.py`). What this pin catches is that ratio getting worse.
KNOWN_LOSS = {"how_did_thursdays_session_go": 1.10}

class JourneyCostTests(GatewayTestCase):
    def setUp(self):
        super().setUp()
        self.before = load("plan-state-v1.json")
        self.owner_id = self.seed_owner(TOKEN_A, plan=self.before)
        self.driver = JourneyDriver(
            self._call,
            plan_id=self.before["plan_id"],
            plan_version=self.before["version"],
            weekly_change=WEEKLY_CHANGE,
            reset=self._reset,
        )

    def _reset(self):
        """The same account, from the same commit, for every arm of every journey.

        The clock moves too. A `context_id` is derived from the instant it was built at,
        so two arms measured at one frozen instant would produce the same id -- and the
        second arm would resolve the first arm's held context, which is a comparison of
        nothing.
        """
        shutil.rmtree(self.owner_dir(self.owner_id), ignore_errors=True)
        self.gateway._forget_retained_contexts(self.owner_id)
        self.now = self.now + dt.timedelta(minutes=1)
        self.seed_owner(TOKEN_A, plan=load("plan-state-v1.json"))

    def _call(self, kind, body):
        status, payload = self.route(kind, body=body, token=TOKEN_A)
        self.assertEqual(200, status, payload)
        return payload

    def _journeys(self):
        return {
            (name, arm): self.driver.run(name, arm)
            for name in JOURNEY_NAMES
            for arm in ("reference", "candidate")
        }

    def test_every_journey_fits_its_ceiling(self):
        for name in JOURNEY_NAMES:
            with self.subTest(journey=name):
                journey = self.driver.run(name, "candidate")
                self.assertLessEqual(
                    journey.total,
                    CANDIDATE_CEILINGS[name],
                    f"{name} is over budget:\n{report([journey])}",
                )

    def test_no_journey_costs_materially_more_than_reading_everything(self):
        """The failure this whole lane could most easily become.

        A mechanism that halves one call and adds two is not a saving, and the way that
        happens is a compact read followed by expanding everything -- which pays the
        compact read *plus* the whole payload. Every journey here is one a coach really
        has, and the only one allowed to come out worse is the one `KNOWN_LOSS` names,
        by the margin it names.
        """
        for name in JOURNEY_NAMES:
            with self.subTest(journey=name):
                reference = self.driver.run(name, "reference")
                candidate = self.driver.run(name, "candidate")
                self.assertLessEqual(
                    candidate.total,
                    reference.total * KNOWN_LOSS.get(name, 1.0),
                    f"{name} costs more than reading everything:\n"
                    f"{report([reference, candidate])}",
                )

    def test_the_whole_set_of_journeys_is_materially_cheaper(self):
        """Four journeys, both arms, one number.

        Per-journey results can be traded against each other -- that is what an average
        hides. This is the total, and it is the claim the release makes: measured at
        184,381 characters against 133,437, a 28% saving, with one journey losing.
        """
        journeys = run_all(self.driver)
        reference = sum(item.total for item in journeys if item.arm == "reference")
        candidate = sum(item.total for item in journeys if item.arm == "candidate")

        self.assertLess(candidate * 5, reference * 4, report(journeys))

    def test_the_journeys_the_mechanism_was_built_for_are_materially_cheaper(self):
        """A stored-record turn and a weekly change are the shapes it was built for.

        The first stops carrying six weeks of provider actuals to correct a goal; the
        second stops authoring the context and the change request a second time to
        confirm the preview it was just shown.
        """
        for name in ("correct_a_goal_then_move_thursday", "review_the_week_and_roll_it"):
            with self.subTest(journey=name):
                reference = self.driver.run(name, "reference")
                candidate = self.driver.run(name, "candidate")
                # Both arms now omit echoed apply state. The reference became cheaper;
                # compact reads must still save at least 20% across the weekly journey.
                if name == "review_the_week_and_roll_it":
                    self.assertLess(candidate.total * 5, reference.total * 4)
                else:
                    self.assertLess(candidate.total * 3, reference.total * 2)


class ColdFirstPlanJourneyTests(GatewayTestCase):
    """no_plan_state -> prepare first plan -> confirm, on a schema-rich valid request.

    The four established-plan journeys never walk this path. #427 survived because every
    first-plan unit test built on a fixture that omitted the fields the schema advertises.
    """

    def setUp(self):
        super().setUp()
        self.owner_id = self.seed_owner(TOKEN_A)
        self.state_dir = self.owner_dir(self.owner_id)
        self.driver = JourneyDriver(
            self._call,
            plan_id="",
            plan_version=0,
            weekly_change={},
            first_plan_change=schema_rich_change_request(),
            reset=self._reset,
        )

    def _reset(self):
        shutil.rmtree(self.owner_dir(self.owner_id), ignore_errors=True)
        self.gateway._forget_retained_contexts(self.owner_id)
        self.now = self.now + dt.timedelta(minutes=1)
        self.owner_id = self.seed_owner(TOKEN_A)
        self.state_dir = self.owner_dir(self.owner_id)

    def _call(self, kind, body):
        status, payload = self.route(kind, body=body, token=TOKEN_A)
        self.assertEqual(200, status, payload)
        if kind == "session":
            self.assertEqual("no_plan_state", payload["status"], payload)
        if kind == "decision_prepare":
            self.assertEqual("passed", payload["status"], payload)
            self.assertTrue(payload.get("confirmation_required"), payload)
        return payload

    def test_a_schema_rich_first_plan_succeeds_on_the_first_prepare_call(self):
        journey = self.driver.run("cold_first_plan", "candidate")

        self.assertEqual(
            ["startCoachSession", "prepareCoachDecision", "applyCoachDecision"],
            [call["tool"] for call in journey.calls],
        )
        prepare = [
            call for call in journey.calls if call["tool"] == "prepareCoachDecision"
        ]
        self.assertEqual(1, len(prepare), report([journey]))


if __name__ == "__main__":  # pragma: no cover - a report, not a test run
    unittest.main()
