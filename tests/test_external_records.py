"""An assistant hands over one selected record. No provider or credential is involved."""

import contextlib
import datetime as dt
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from garmin_coach_loop import athlete_evidence, cli, external_records as records, mcp_transport, store
from test_gateway import NOW, TOKEN_B
from test_mcp_output_contract import OutputContractCase


def sample(kind="activity", ago=0):
    end = NOW - dt.timedelta(days=ago, minutes=10)
    start = end - dt.timedelta(hours=8 if kind == "sleep" else 1)
    fields = {
        "activity": dict(sport="running", distance_m=6735.5),
        "sleep": dict(asleep_minutes=401),
        "strength": dict(
            title="Private Lift",
            exercises=[
                dict(
                    title="Bench",
                    sets=[
                        dict(type="warmup", weight_kg=None, reps=None),
                        dict(type="normal", weight_kg=47.5, reps=9 - ago),
                    ],
                )
            ],
        ),
    }
    return dict(
        source="Fixture App_1.2-X",
        kind=kind,
        start_time=start.isoformat(),
        end_time=end.isoformat(),
        **fields[kind],
    )


class ExternalRecordsTests(OutputContractCase):
    def save(self, item):
        return self.checked(
            "importAthleteHistory",
            dict(format="external_record", record=item, confirmed=True),
        )["external_receipt"]

    def retract(self, identifier):
        return self.checked(
            "retractAthleteRecord", dict(kind="external_record", record_id=identifier)
        )

    def test_preview_confirm_and_withdraw_are_owner_scoped(self):
        item = sample()
        path = athlete_evidence.evidence_path(self.state_dir)
        before = store.read_current_plan(self.state_dir)
        prior = list(self.fake.calls)
        preview = self.checked("getCoachState", dict(preview_record=item))[
            "record_preview"
        ]
        self.assertFalse(preview["saved"])
        for confirmation in (None, False, 1, "true"):
            result = self.tool_result(
                "importAthleteHistory",
                dict(format="external_record", record=item, confirmed=confirmation),
            )
            self.assertTrue(result.get("isError"), result)
        self.assertFalse(path.exists())
        receipt = self.save(item)
        self.assertTrue(receipt["saved"])
        self.assertEqual(preview["record_id"], receipt["record_id"])
        original = path.read_bytes()
        shifted = dt.datetime.fromisoformat(item["start_time"]).astimezone(
            dt.timezone(dt.timedelta(hours=8))
        )
        again = self.save(
            dict(item, start_time=shifted.isoformat(), source=item["source"].lower())
        )
        self.assertTrue(again["duplicate"])
        self.assertFalse(again["saved"])
        conflict = self.tool_result(
            "importAthleteHistory",
            dict(
                format="external_record",
                record=dict(item, distance_m=None),
                confirmed=True,
            ),
        )
        self.assertTrue(conflict.get("isError"))
        self.assertEqual(path.read_bytes(), original)
        self.seed_owner(TOKEN_B, athlete_id="i2")
        self.assertNotIn(
            "external_records",
            self.tool_payload(self.tool_result("getCoachState", token=TOKEN_B)),
        )
        self.assertEqual(
            self.checked("getCoachState")["external_records"]["records"][0][
                "distance_m"
            ],
            6735.5,
        )
        self.assertEqual(before, store.read_current_plan(self.state_dir))
        removed = self.retract(receipt["record_id"])
        self.assertEqual(removed["removed"]["record_id"], receipt["record_id"])
        self.assertNotIn("external_records", self.checked("getCoachState"))
        self.assertIsNone(self.retract(receipt["record_id"])["removed"])
        self.assertEqual(prior, self.fake.calls)

    def test_notes_and_imports_survive_each_others_writes_and_retractions(self):
        saved = self.save(sample())
        note = self.checked("recordAthleteNote", {"statement": "easy day"})["note"]
        first = self.checked("getCoachState", {"read": ["today"]})
        self.assertEqual(saved["record_id"], first["external_records"]["records"][0]["record_id"])
        version = first["plan_state"]["plan_version"]
        read = self.checked("getCoachState", {"read": ["recovery"], "plan_version_held": version})
        self.assertNotIn("current_plan", read["plan_state"])
        self.assertIn(f"plan_version {version}", read["plan_state"]["current_plan_held"])
        self.assertEqual(first["external_records"], read["external_records"])

        self.retract(saved["record_id"])
        replacement = self.save(sample("sleep"))
        removed = self.checked("retractAthleteRecord",
                               {"kind": "athlete_note", "note_id": note["note_id"]})
        self.assertEqual("easy day", removed["removed"]["statement"])
        remaining = self.checked("getCoachState")["external_records"]["records"]
        self.assertEqual([replacement["record_id"]], [row["record_id"] for row in remaining])

    def test_check_plan_does_not_pool_sources_or_change_actuals(self):
        request = dict(read=["today"])
        before = self.checked("getCoachState", request)
        for kind in ("activity", "sleep", "strength"):
            self.save(sample(kind, 2))
            self.save(dict(sample(kind, 1), source="Another"))
            self.save(sample(kind))
        self.checked("recordAthleteProfile", dict(timezone="Asia/Taipei"))
        read = self.checked("getCoachState", request)
        page = read["external_records"]
        self.assertNotIn("Private Lift", str(page))
        self.assertEqual(len(page["records"]), 8)
        self.assertEqual(
            before["context"]["recent_actuals"], read["context"]["recent_actuals"]
        )
        self.assertEqual(before["plan_state"], read["plan_state"])
        current = {row["kind"]: row for row in page["records"][:3]}
        self.assertEqual(current["strength"]["same_load_and_sets"]["more_reps"], 1)
        for kind in ("activity", "sleep"):
            prior = current[kind]["previous"]
            self.assertEqual(
                prior["record_id"],
                records.preview(self.state_dir, sample(kind, 2), now=NOW)["record_id"],
            )
        tail = self.checked("getCoachState", dict(external_before=page["more_before"]))
        self.assertEqual(len(tail["external_records"]["records"]), 1)
        self.assertEqual(page, self.checked("startCoachSession")["external_records"])
        self.assertEqual(
            9, len(athlete_evidence.load_evidence(self.state_dir)["external_records"])
        )

    def test_a_full_read_can_page_external_records_without_losing_any(self):
        request = {"read": ["today"]}
        base = self.checked("getCoachState", request)
        ids = [self.save(sample("activity", day))["record_id"] for day in range(8)]
        limit = mcp_transport.client_result_characters(base) + 1500
        with patch.object(mcp_transport, "MAX_CLIENT_RESULT_CHARACTERS", limit):
            result = self.checked("getCoachState", request)
        self.assertLessEqual(mcp_transport.client_result_characters(result), limit)
        self.assertEqual(result["plan_state"], base["plan_state"])
        page = result["external_records"]
        self.assertTrue(page["more_before"])
        rest = self.checked("getCoachState", {"external_before": page["more_before"]})
        rows = page["records"] + rest["external_records"]["records"]
        self.assertEqual(ids, [row["record_id"] for row in rows])

    def test_unclassified_activities_need_not_be_the_same_sport(self):
        for day in (1, 0):
            self.save(dict(sample("activity", day), sport="other"))
        page = self.checked("getCoachState")["external_records"]
        self.assertEqual(2, len(page["records"]))
        self.assertNotIn("previous", page["records"][0])

    def test_overlap_removes_both_sides_from_comparisons(self):
        earlier = self.save(sample(ago=2))
        self.save(sample(ago=1))
        other = self.save(dict(sample(ago=1), source="Second"))
        self.save(sample())
        rows = self.checked("getCoachState")["external_records"]["records"]
        self.assertEqual(earlier["record_id"], rows[0]["previous"]["record_id"])
        for row in rows[1:3]:
            self.assertTrue(row["overlap_unresolved"])
            self.assertNotIn("previous", row)
        self.retract(other["record_id"])
        rows = self.checked("getCoachState")["external_records"]["records"]
        self.assertEqual(rows[1]["record_id"], rows[0]["previous"]["record_id"])

    def test_strength_compares_each_movement_to_its_latest_occurrence_only(self):
        def movement(title, weight=25, reps=8):
            return dict(
                title=title, sets=[dict(type="normal", weight_kg=weight, reps=reps)]
            )

        a, b, c = movement("A"), movement("B"), movement("C")
        self.save(dict(sample("strength", 3), exercises=[a, c]))
        self.save(dict(sample("strength", 2), exercises=[b]))
        self.save(dict(sample("strength", 1), exercises=[movement("C", 30)]))
        self.save(
            dict(
                sample("strength"),
                exercises=[movement("A", reps=7), movement("B", reps=10), c],
            )
        )
        rows = self.checked("getCoachState")["external_records"]["records"]
        self.assertEqual(
            dict(more_reps=1, fewer_reps=1, same_reps=0), rows[0]["same_load_and_sets"]
        )

    def test_overlap_on_different_pages_disqualifies_both(self):
        for ago in range(8):
            self.save(sample(ago=ago))
        self.save(dict(sample(ago=7), source="Second"))
        first = self.checked("getCoachState")["external_records"]
        second = self.checked(
            "getCoachState", dict(external_before=first["more_before"])
        )["external_records"]
        self.assertNotIn("previous", first["records"][-2])
        self.assertTrue(first["records"][-1]["overlap_unresolved"])
        self.assertTrue(second["records"][0]["overlap_unresolved"])

    def test_strength_names_and_comparability(self):
        exercise = sample("strength")["exercises"][0]
        for name in ("x" * 151, "https://example.org"):
            with self.assertRaises(athlete_evidence.AthleteEvidenceError):
                records.normalize(
                    dict(sample("strength"), exercises=[dict(exercise, title=name)]),
                    NOW,
                )
        self.save(
            dict(
                sample("strength"),
                title="x" * 160,
                exercises=[dict(exercise, title="x" * 150)],
            )
        )
        self.save(sample("strength", 1))
        rows = self.checked("getCoachState")["external_records"]["records"]
        self.assertNotIn("same_load_and_sets", rows[0])

    def test_no_arbitrary_payloads_or_future_intervals(self):
        item = sample()
        strength = sample("strength")
        strength["exercises"][0]["sets"][0]["note"] = "do-not-echo-private"
        for bad in (
            dict(item, track=[]),
            dict(item, source="https://example.org"),
            strength,
            dict(item, start_time="2026-08-11T05:00:00"),
            dict(item, end_time=(NOW + dt.timedelta(seconds=1)).isoformat()),
            dict(sample("sleep"), asleep_minutes=481),
            dict(item, distance_m=True),
        ):
            error = self.tool_result(
                "importAthleteHistory",
                dict(format="external_record", record=bad, confirmed=True),
            )
            self.assertTrue(error.get("isError"), error)
            self.assertNotIn("do-not-echo-private", str(error))
        self.assertFalse(athlete_evidence.evidence_path(self.state_dir).exists())
        self.assertTrue(self.save(dict(item, distance_m=None))["saved"])


class NoHealthTests(OutputContractCase):
    deployment_product = "training"

    def test_cached_tool_arguments_cannot_bypass_scope(self):
        for tool, body in (
            ("getCoachState", dict(preview_record=sample("sleep"))),
            (
                "importAthleteHistory",
                dict(format="external_record", confirmed=True, record=sample("sleep")),
            ),
            ("retractAthleteRecord", dict(kind="external_record", record_id="a" * 64)),
        ):
            self.assertTrue(self.tool_result(tool, body).get("isError"))
        self.assertFalse(athlete_evidence.evidence_path(self.state_dir).exists())


class LocalRecordsTests(unittest.TestCase):
    def test_cli_preview_save_read_retract_and_invalid_values(self):
        with (
            tempfile.TemporaryDirectory() as work,
            patch.dict("os.environ", {}, clear=True),
        ):
            root = Path(work) / "private"
            path = Path(work) / "record.json"
            path.write_text(json.dumps(sample("strength")))

            def invoke(*args):
                stream = io.StringIO()
                with contextlib.redirect_stdout(stream):
                    self.assertEqual(0, cli.main([*args, "--state-dir", str(root)]))
                return json.loads(stream.getvalue())

            args = ["import-record", "--record", str(path)]
            self.assertFalse(invoke(*args)["record_preview"]["saved"])
            self.assertFalse(root.exists())
            saved = invoke(*args, "--confirm")
            self.assertTrue(saved["saved"])
            self.assertTrue(invoke(*args, "--confirm")["duplicate"])
            page = invoke("list-records")["external_records"]
            self.assertEqual(saved["record_id"], page["records"][0]["record_id"])
            self.assertTrue(
                invoke("retract-record", "--record-id", saved["record_id"])["removed"]
            )
            self.assertFalse(invoke("list-records")["external_records"])
