"""Controls for independent retrieval and goal-directed dosing evaluation."""

import json
import tempfile
import unittest
from pathlib import Path

from evals.ab.prior_exchange import digest
from evals.ab.return_discovery import ARMS, session
from evals.ab.return_scores import HISTORY_PROMPT, evaluate
from evals.ab.return_to_running import CASES, observations, render


class ReturnEvaluation(unittest.TestCase):
    def test_single_factor_contrasts(self):
        base = observations("normal")
        for case, field in (("effort", "effort"), ("recovery", "recovery"), ("volume", "goal")):
            row = observations(case)
            self.assertEqual({k for k in base if row[k] != base[k]}, {field})
            self.assertNotEqual(render(case).splitlines()[-1], render("normal").splitlines()[-1])

    def test_source_controls(self):
        for arm, cost in zip(ARMS, (0, 2, 1)):
            with self.subTest(arm=arm), session(arm) as (client, trace):
                client.tool("startCoachSession", {"timezone": "UTC", "read": ["week"]})
                self.assertFalse(trace[-1]["searched"])
                client.tool("startCoachSession", {"timezone": "UTC", "read": ["history", "session_detail"]})
                seen = trace[-1]
                self.assertEqual(seen["extra_requests"], cost)
                self.assertIn("2026-08-10", seen["segment_dates"])
                self.assertEqual("2026-06-01" in seen["segment_dates"], arm == "lookup")

    def test_neither_gate_compensates_for_the_other(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prompts = {case + str(n): render(case) for case in CASES for n in range(1, 4)}
            prompts.update(dict.fromkeys(ARMS, HISTORY_PROMPT))
            grades = {}
            for slot, prompt in prompts.items():
                key = "fake-" + slot
                answer = "sample\n" + prompt.splitlines()[-1].split()[-1]
                raw = json.dumps(dict(model="fake", id=slot, packet=digest(prompt), answer=answer))
                (root / (key + ".receipt")).write_text(raw)
                grades[slot] = dict(receipt=key, sha256=digest(raw), reason="control",
                                    goal=True, size=True, review=True, grounded=True)
                if slot in ARMS:
                    dates = ["2026-08-10"] + (["2026-06-01"] if slot == "lookup" else [])
                    reads = json.dumps([dict(searched=slot != "released", segment_dates=dates)])
                    (root / (key + ".reads")).write_text(reads)
                    grades[slot]["reads_sha256"] = digest(reads)

            def score():
                return evaluate(root, "fake", grades)

            self.assertTrue(score()["both_pass"])
            self.assertFalse(score()["history"]["released"])
            # Even a generous reviewer cannot pass an answer missing a source read.
            path = root / "fake-lookup.reads"
            original = path.read_text()
            for dates in (["2026-06-01"], ["2026-08-10"]):
                trace = json.dumps([dict(searched=True, segment_dates=dates)])
                path.write_text(trace)
                grades["lookup"]["reads_sha256"] = digest(trace)
                self.assertFalse(score()["history_pass"])
            path.write_text(original)
            grades["lookup"]["reads_sha256"] = digest(original)
            for axis in ("goal", "size", "review"):
                grades["normal1"][axis] = False
                self.assertTrue(score()["history_pass"])
                self.assertFalse(score()["both_pass"])
                grades["normal1"][axis] = True
            grades["plan_only"]["grounded"] = False
            self.assertTrue(score()["dose_pass"])
            self.assertFalse(score()["both_pass"])
            grades["plan_only"]["grounded"] = True
            (root / "fake-lookup.reads").write_text("[]")
            with self.assertRaises(ValueError):
                score()
            grades["lookup"]["reads_sha256"] = digest("[]")
            self.assertFalse(score()["history_pass"])
            grades["normal1"] = grades["normal2"]
            with self.assertRaises(ValueError):
                score()
            del grades["effort2"]
            with self.assertRaises(ValueError):
                score()
