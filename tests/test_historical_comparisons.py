import unittest

from evals.ab.historical_comparisons import lookup, seed, select
from evals.ab.return_discovery import session


class HistoricalComparisons(unittest.TestCase):
    def test_both_arms_scan_same_provider_evidence(self):
        from test_gateway import TOKEN_A

        with session("lookup") as (client, _):
            seed(client.fake)

            def read(arm):
                before = len(client.fake.calls)
                out = lookup(client, TOKEN_A, arm)
                self.assertEqual(len(client.fake.calls) - before, 6)
                return out

            best = read("best")
            plus = read("plus")
            self.assertEqual(best["returned"], plus["returned"][:1])
            self.assertEqual([r["seconds"] for r in plus["returned"]], [300, 210, 210])
            self.assertEqual(len({r["date"] for r in plus["returned"]}), 3)
            self.assertEqual(best["comparable"], 5)
            # Missing segments cannot turn a planned or summarized best effort into an actual.
            client.fake.segments_by_activity["i94000"] = []
            plus = read("plus")
            self.assertEqual(plus["comparable"], 4)
            self.assertEqual(plus["returned"][0]["seconds"], 270)

    def test_comparison_requires_distinct_days_and_matching_work_recovery(self):
        row = dict(date="2026-05-24", seconds=300, reps=4, rest_s=110,
                   pace_s_km=[350, 350], indoor=None)
        recent = dict(row, seconds=210, date="2026-06-01")
        for different in (dict(recent), dict(recent, date="2026-05-31", rest_s=180),
                          dict(recent, date="2026-05-31", pace_s_km=[400, 400])):
            self.assertEqual(select([row, recent, different], "plus"), [row])
        self.assertEqual(select([], "plus"), [])
        self.assertEqual(select([row], "plus"), [row])
