"""Offline, synthetic controls for the planning handoff experiment."""

import copy
import unittest

from evals.ab import brief_replay as replay
from evals.ab.coaching_brief import ABSENT, build_brief


def unpack(table):
    return [dict(zip(table["cols"], row, strict=True)) for row in table["rows"]]


class BriefTests(unittest.TestCase):
    def setUp(self):
        self.response = replay.read("open")

    def test_read_only_and_prescription_not_execution(self):
        before = copy.deepcopy(self.response)
        brief = build_brief(self.response)
        self.assertEqual(before, self.response)
        self.assertEqual(brief["by_kind"]["planned_date_id"]["long_run"],
                         [["2026-08-10", "run-long-01"]])
        self.assertNotIn("long_run", brief["by_kind"]["recorded_date_id"])
        actuals = brief["by_kind"]["recent_actuals"]["by_sport"]["running"]
        self.assertEqual(actuals[0][:4], ["2026-08-10", 7, "intervals:i-run-long-01", 68])
        self.assertEqual(brief["context"]["unknowns"], before["unknowns"])
        self.assertEqual(brief["delivery"]["unresolved_delivery"], before["delivery"]["unresolved_delivery"])
        rows = unpack(brief["plan_state"]["current_plan"]["week"]["sessions"])
        for old, new in zip(before["plan_state"]["current_plan"]["week"]["sessions"], rows, strict=True):
            self.assertEqual(old["prescription"], new["prescription"])
            self.assertNotIn("plan", new)

    def test_duplicate_or_conflicting_actual_retains_the_attachment(self):
        ctx = self.response["context"]
        activity = ctx["cycle_sessions"][0]["activity"]
        recent = next(a for a in ctx["recent_actuals"] if a["activity_id"] == activity["activity_id"])

        def attached():
            return unpack(build_brief(self.response)["context"]["cycle_sessions"])[0]["activity"]

        self.assertEqual(attached(), {"ref_activity_id": activity["activity_id"]})
        ctx["recent_actuals"].append(dict(recent))
        self.assertEqual(attached(), activity)
        ctx["recent_actuals"].pop()
        recent["match_confidence"] = None
        self.assertEqual(attached(), activity)

    def test_sparse_evidence_and_explicit_safety_signal(self):
        ctx = self.response["context"]
        ctx["constraints"]["red_flags"]["pain"] = True
        ctx["recent_actuals"][0]["session_label"] = None
        ctx["recent_actuals"][1].pop("session_label", None)
        ctx["cycle_sessions"] = []
        ctx["recovery_signals"] = None
        brief = build_brief(self.response)["context"]
        rows = unpack(brief["recent_actuals"])
        self.assertIsNone(rows[0]["session_label"])
        self.assertEqual(rows[1]["session_label"], ABSENT)
        self.assertTrue(brief["constraints"]["red_flags"]["pain"])
        self.assertEqual(brief["cycle_sessions"], [])
        self.assertIsNone(brief["recovery_signals"])
        del ctx["recent_actuals"]
        self.assertNotIn("recent_actuals", build_brief(self.response)["context"])

    def test_failed_or_unplanned_read_passes_through(self):
        for response in ({"status": "blocked"}, {"status": "no_plan_state", "context": None}):
            self.assertEqual(build_brief(response), response)

    def test_same_question_and_guidance_for_both_arms(self):
        for case, (day, _) in replay.CASES.items():
            with self.subTest(case=case):
                pair = replay.pair(case, "test")
                a, b = pair["base"], pair["brief"]
                for key in ("asked_at", "athlete_says", "materials", "instructions"):
                    self.assertEqual(a[key], b[key])
                self.assertNotEqual(a["binding"], b["binding"])
                self.assertLess(len(replay.compact_json(b)), len(replay.compact_json(a)))
                read = b["start_coach_session"]
                self.assertNotIn("coaching_guidance", read)
                ctx = read["context"]
                self.assertEqual(ctx["review_frame"]["cycle_day"], day)
                for row in unpack(ctx["recent_actuals"]) if ctx["recent_actuals"] else []:
                    self.assertLess(row["date"], ctx["as_of"][:10])

    def test_handoff_separates_unobserved_dose_and_calendar_gaps(self):
        for case in ("early", "open"):
            pair = replay.pair(case, "test", handoff=True)
            handoff = pair["brief"]["start_coach_session"]["handoff"]
            self.assertEqual(handoff["target_dates"], ["2026-08-17", "2026-08-23"])
            rows = unpack(handoff["prior_sessions"])
            long_run = next(row for row in rows if row["planned_label"] == "long_run")
            self.assertEqual(long_run["days_from_row_date_to_target_start_end"], [7, 13])
            self.assertEqual(long_run["link_confidence"], "same_day")
            self.assertEqual(long_run["observed_minutes"], 68)
            self.assertEqual(handoff["step_execution"]["sessions"], [])
            if case == "open":
                self.assertIsNone(rows[-1]["observed_minutes"])
                self.assertEqual(rows[-1]["evidence"], "none_found")

    def test_label_requires_unique_dated_identity(self):
        import datetime
        day = datetime.date(2026, 8, 17)
        sessions = self.response["plan_state"]["current_plan"]["week"]["sessions"]
        sessions.append({**sessions[0], "scheduled_date": "2026-08-03", "label": "easy_run"})

        def first_label():
            view = build_brief(self.response, target=day)
            return unpack(view["handoff"]["prior_sessions"])[0]["planned_label"]

        self.assertEqual(first_label(), "long_run")
        sessions.append(dict(sessions[0]))
        self.assertIsNone(first_label())
