import unittest
from unittest.mock import patch

from evals.ab.historical_comparisons import seed
from evals.ab.return_discovery import _add_run, session
from garmin_coach_loop import source_intervals
from garmin_coach_loop.source_intervals import _interval_references, _timed_interval_session


class WeeklyIntervalHistory(unittest.TestCase):
    def test_week_and_retained_history_share_the_same_three_actuals(self):
        with session("released") as (client, _):
            seed(client.fake)
            response = client.tool("startCoachSession", {"read": ["week", "recovery"]})
            ctx = response["context"]
            history = ctx["historical_interval_runs"]
            self.assertEqual((5, 5, 5, False), tuple(history[k] for k in
                             ("candidates", "inspected", "usable", "partial")))
            self.assertEqual(history["latest_observed"]["work_sec"], [100, 100])
            peak = history["longest_single_bout_session"]
            self.assertEqual((peak["date"], peak["work_sec"]), ("2026-05-24", [300, 300]))
            pair = history["longest_format_repeated_on_separate_dates"]
            self.assertEqual([(r["date"], r["work_sec"]) for r in pair],
                             [("2026-06-01", [210, 210]), ("2026-05-17", [210, 210])])
            self.assertIn("隔天腿感正常", ctx["subjective_states"]["states"][0]["note"])
            before = list(client.fake.calls)
            saved = client.tool("readCoachEvidence", {"context_id": ctx["context_id"],
                                                      "read": ["history"]})
            self.assertEqual(saved["evidence"]["historical_interval_runs"], history)
            # Identity requests, if any, do not fetch activities or segment details.
            self.assertFalse(any("/activities?" in url or url.endswith("/intervals")
                                 for _, url in client.fake.calls[len(before):]))

    def test_archive_outage_preserves_current_actual_and_recovery_as_observed(self):
        with session("released") as (client, _):
            seed(client.fake)
            read = source_intervals._fetch_activities

            def fail_older(credentials, window, *, fetch):
                if window.window42_end != window.window_end:
                    raise source_intervals.ProviderUnavailableError("archive unavailable")
                return read(credentials, window, fetch=fetch)

            with patch.object(source_intervals, "_fetch_activities", side_effect=fail_older):
                context = client.tool("startCoachSession", {"read": ["week", "session_detail",
                                                                    "recovery"]})["context"]
            self.assertNotIn("historical_interval_runs", context)
            self.assertIn("historical_interval_runs: provider unavailable", context["unknowns"])
            self.assertEqual("2026-08-10", context["segment_execution"]["activities"][0]["date"])
            self.assertIn("隔天腿感正常", context["subjective_states"]["states"][0]["note"])

    def test_limit_counts_uninspected_and_missing_repetitions(self):
        with session("released") as (client, _):
            seed(client.fake)
            for day in (2, 3):
                _add_run(client.fake, f"2026-06-0{day}", f"extra{day}", 250, 700)
            client.fake.segments_by_activity["extra3"] = []
            history = client.tool("startCoachSession", {"read": ["week"]})["context"][
                "historical_interval_runs"]
            self.assertEqual((7, 6, 5, True), tuple(history[k] for k in
                             ("candidates", "inspected", "usable", "partial")))

    def test_only_comparable_executions_on_distinct_dates_form_a_pair(self):
        w = dict(provider_type="WORK", moving_time_sec=120, distance_m=340)
        r = dict(provider_type="RECOVERY", moving_time_sec=90)
        def summary(day, rows):
            return _timed_interval_session(day, day, False, rows)
        row = summary("2026-05-01", [dict(provider_type="WARMUP"), w, r,
                                     dict(w, moving_time_sec=121), r, dict(provider_type="COOLDOWN")])
        self.assertEqual(row["work_sec"], [120, 121])
        self.assertIsNone(summary("2026-05-02", [w, w, w]))
        self.assertIsNone(summary("2026-05-02", [w, r, dict(w, distance_m=None)]))
        for other in (dict(row, activity_id="duplicate"), dict(row, date="2026-05-02",
                     pace_sec_per_km=[410, 415]), dict(row, date="2026-05-02", rest_sec=[110, 110])):
            self.assertEqual(_interval_references([row, other])[1], [])
        second = dict(row, date="2026-05-02", activity_id="second")
        third = dict(row, date="2026-05-03", activity_id="third")
        peak, pair = _interval_references([row, second, third])
        self.assertEqual(peak, third)
        self.assertEqual(pair, [second, row])
