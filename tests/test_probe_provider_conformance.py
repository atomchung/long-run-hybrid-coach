"""The provider conformance probe has to still run when someone reaches for it.

The probe is the only thing that checks what Intervals *stored* against what the product
*sent*, and it is opt-in and manual by construction: it writes to a real calendar, so it
never runs in CI. That is exactly why it rots unnoticed. It did: the outlook validation
added in #127 made the rebased fixture plan invalid, and from then on every invocation --
including the read-only listing -- died in `prepare_delivery_set` before a single payload
was built. The live-provider-smoke gate had no working tool behind it and nothing said so.

These tests build the probe payloads the way the operator's first command does, with no
credentials and no network, and assert the two properties the script cannot check about
itself: that each probe plan is a plan the product would accept, and that no probe can be
mistaken for a delivered workout in either direction.
"""

from __future__ import annotations

import contextlib
import copy
import datetime as dt
import importlib.util
import io
import unittest
from pathlib import Path
from unittest import mock

from garmin_coach_loop import delivery
from garmin_coach_loop.validation import validate_plan_state


ROOT = Path(__file__).resolve().parents[1]


def _load_probe():
    """Import the probe from scripts/, which is not an installed package."""
    spec = importlib.util.spec_from_file_location(
        "probe_provider_conformance", ROOT / "scripts" / "probe_provider_conformance.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


probe = _load_probe()

# Any ISO date works: the probe takes the date as an argument, and the default is computed.
DAY = "2028-01-03"


class ProbePayloadsBuildOffline(unittest.TestCase):
    """`python3 scripts/probe_provider_conformance.py` with no arguments must work.

    That invocation writes nothing and reads no credentials, so a failure here is the
    script being broken rather than the environment lacking an account.
    """

    def setUp(self) -> None:
        # The live account's Run threshold HR is read only when the probe writes. Stubbing
        # it keeps these tests off the network without changing the payloads under test.
        patcher = mock.patch.object(probe, "_read_run_threshold_hr", lambda: 168)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_every_probe_shape_builds_a_payload(self) -> None:
        built = probe._payloads(DAY)
        kinds = (
            [kind for kind, _, _ in probe.PROBES]
            + [entry[0] for entry in probe.ENTRY_PROBES]
            + [entry[0] for entry in probe.PARSE_CHECKS]
        )
        self.assertEqual([kind for kind, _, _, _ in built], kinds)
        for kind, _, _, payload in built:
            with self.subTest(probe=kind):
                self.assertTrue(payload.get("description"), "payload carries no workout text")

    def test_each_probe_plan_is_one_the_product_would_accept(self) -> None:
        """The regression. An invalid plan stops the probe before it reaches Intervals."""
        for kind, _, plan_body in probe.PROBES:
            with self.subTest(probe=kind):
                plan = probe._plan_for(kind, plan_body, DAY)
                report = validate_plan_state(plan)
                self.assertEqual(report["errors"], [])

    def test_entry_plans_are_plans_the_product_would_accept(self) -> None:
        for kind, _, sport, session_id, minutes, plan_body in probe.ENTRY_PROBES:
            with self.subTest(probe=kind):
                plan = probe._entry_plan_for(sport, session_id, DAY, minutes, plan_body)
                self.assertEqual(validate_plan_state(plan)["errors"], [])

    def test_every_delivered_sport_has_a_gate_probe_and_a_type_has_a_parse_check(self) -> None:
        """A sport added to the product without a probe leaves the live gate uncovered."""
        probed = {"running"} | {entry[2] for entry in probe.ENTRY_PROBES}
        self.assertEqual(probed, set(delivery._PROVIDER_TYPES))
        checked_types = {provider_type for _, provider_type, _ in probe.PARSE_CHECKS}
        entry_types = {
            delivery._PROVIDER_TYPES[sport] for sport in set(delivery._PROVIDER_TYPES)
        } - {"Run"}
        self.assertEqual(checked_types, entry_types)

    def test_the_plan_shapes_the_brief_names_are_all_covered(self) -> None:
        by_kind = {entry[0]: entry for entry in probe.ENTRY_PROBES}
        for sport in ("cycling", "swimming"):
            repeat = by_kind[f"entry-{sport}-repeat"]
            self.assertEqual(repeat[5]["kind"], "time_axis")
            self.assertTrue(any(step["kind"] == "repeat" for step in repeat[5]["steps"]))
        self.assertIsNone(by_kind["entry-strength-movements"][5])  # the example's own list
        self.assertEqual(by_kind["entry-strength-unstructured"][5], {"kind": "unstructured"})

    def test_gate_entries_send_exactly_what_the_products_builder_produces(self) -> None:
        """No override: title and description are the product's, only the marker is ours."""
        built = {kind: (proposal, payload) for kind, _, proposal, payload in probe._payloads(DAY)}
        for kind, _, sport, session_id, minutes, plan_body in probe.ENTRY_PROBES:
            with self.subTest(probe=kind):
                proposal, payload = built[kind]
                fresh = probe._entry_proposal(sport, session_id, DAY, minutes, plan_body)
                self.assertEqual(payload["type"], delivery._PROVIDER_TYPES[sport])
                self.assertEqual(
                    payload["description"], delivery._provider_payload(fresh)["description"]
                )
                self.assertEqual(payload["description"], fresh["workout"]["description"])
                self.assertEqual(payload["name"], f"探測 {fresh['workout']['name']}")
                self.assertNotIn("workout_doc", payload)

    def test_parse_checks_send_step_like_prose_the_product_never_sends(self) -> None:
        built = {kind: payload for kind, _, _, payload in probe._payloads(DAY)}
        for kind, provider_type, _ in probe.PARSE_CHECKS:
            with self.subTest(probe=kind):
                payload = built[kind]
                self.assertEqual(payload["type"], provider_type)
                self.assertIn("4x200m", payload["description"])
                self.assertTrue(
                    any(line.startswith("- ") for line in payload["description"].splitlines())
                )
        gate_descriptions = {
            payload["description"]
            for kind, payload in built.items()
            if kind.startswith("entry-")
        }
        self.assertNotIn(probe._parse_check_description(), gate_descriptions)

    def _echo(self, kind: str, **changes: object) -> tuple[dict, dict, str]:
        """What a faithful provider returns for one entry probe, with optional damage."""
        proposal, payload = next(
            (proposal, payload)
            for k, _, proposal, payload in probe._payloads(DAY)
            if k == kind
        )
        checked = copy.deepcopy(proposal)
        checked["owned_external_id"] = payload["external_id"]
        checked["workout"]["name"] = payload["name"]
        event = {
            "id": 7,
            "external_id": payload["external_id"],
            "category": "WORKOUT",
            "type": payload["type"],
            "name": payload["name"],
            "start_date_local": payload["start_date_local"],
            "description": payload["description"],
            "workout_doc": {"description": payload["description"]},
        }
        event.update(changes)
        return checked, event, "7"

    def test_the_products_verifier_accepts_a_faithful_entry_echo(self) -> None:
        for kind, *_ in probe.ENTRY_PROBES:
            with self.subTest(probe=kind):
                delivery.verify_readback(*self._echo(kind))

    def test_the_products_verifier_refuses_a_provider_that_parses_steps(self) -> None:
        for kind, *_ in probe.ENTRY_PROBES:
            with self.subTest(probe=kind):
                parsed = {"description": "x", "steps": [{"duration": 600}]}
                with self.assertRaises(delivery.DeliveryError):
                    delivery.verify_readback(*self._echo(kind, workout_doc=parsed))

    def test_the_products_verifier_refuses_another_type_or_description(self) -> None:
        kind = "entry-cycling-minutes"
        for change in ({"type": "Run"}, {"description": "rewritten"}):
            with self.subTest(change=change):
                with self.assertRaises(delivery.DeliveryError):
                    delivery.verify_readback(*self._echo(kind, **change))

    def _run_write(self, parses_types: set[str], damage: set[str] = frozenset()) -> tuple[int, str, mock.Mock]:
        """`--write` against a fake provider. `parses_types` parse step-like prose."""
        stored: dict[str, dict] = {}

        class Fake:
            def list_events(self, day):
                return []

            def bulk_upsert(self, payload):
                event_id = str(len(stored) + 1)
                stored[event_id] = dict(payload, id=event_id)
                return [{"id": event_id}]

            def get_event(self, event_id):
                event = dict(stored[event_id])
                parsed = event["type"] in parses_types and (
                    "4x200m" in event["description"]
                    or event["external_id"].endswith(tuple(damage))
                )
                event["workout_doc"] = (
                    {"description": event["description"], "steps": [{"duration": 600}]}
                    if parsed else {"description": event["description"]}
                )
                return event

            delete_event = mock.Mock()

        fake = Fake()
        out = io.StringIO()
        with mock.patch.object(probe, "resolve_credentials", return_value=object()), \
                mock.patch.object(probe, "IntervalsTransport", return_value=fake), \
                contextlib.redirect_stdout(out):
            # Run probes echo back no workout_doc steps here, so they report MISMATCH; the
            # property under test is the entry-* and parse-check-* rows.
            code = probe.main(["--write", "--date", DAY])
        return code, out.getvalue(), fake

    def _run_write_refusing(self, refused: dict[str, str]) -> tuple[int, str]:
        """`--write` where the write of the named probes raises the given message."""
        stored: dict[str, dict] = {}

        class Fake:
            def list_events(self, day):
                return []

            def bulk_upsert(self, payload):
                message = refused.get(payload["external_id"].removeprefix(probe.PROBE_PREFIX))
                if message is not None:
                    raise delivery.DeliveryError(message)
                event_id = str(len(stored) + 1)
                stored[event_id] = dict(payload, id=event_id)
                return [{"id": event_id}]

            def get_event(self, event_id):
                event = dict(stored[event_id])
                event["workout_doc"] = {"description": event["description"]}
                return event

            delete_event = mock.Mock()

        out = io.StringIO()
        with mock.patch.object(probe, "resolve_credentials", return_value=object()), \
                mock.patch.object(probe, "IntervalsTransport", return_value=Fake()), \
                contextlib.redirect_stdout(out):
            code = probe.main(["--write", "--date", DAY])
        return code, out.getvalue()

    def test_a_refused_parse_check_is_information_and_leaves_other_probes_alone(self) -> None:
        refusal = "Intervals POST failed with HTTP 422"
        code, text = self._run_write_refusing({"parse-check-yoga": refusal})
        lines = {line.split()[0]: line for line in text.splitlines() if line.startswith("  ")}
        self.assertEqual(code, 0)
        self.assertIn("info", lines["parse-check-yoga"])
        self.assertIn("provider refuses step-like prose on Yoga (HTTP 422)", lines["parse-check-yoga"])
        self.assertNotIn("ERROR", lines["parse-check-yoga"])
        self.assertIn("info", lines["parse-check-ride"])
        for kind, *_ in probe.ENTRY_PROBES:
            self.assertIn("exact", lines[kind], kind)

    def test_a_refused_gate_probe_or_a_non_refusal_stays_an_error(self) -> None:
        refusal = "Intervals POST failed with HTTP 422"
        _, text = self._run_write_refusing({"entry-cycling-minutes": refusal})
        lines = {line.split()[0]: line for line in text.splitlines() if line.startswith("  ")}
        self.assertIn("ERROR", lines["entry-cycling-minutes"])
        self.assertIn("exact", lines["entry-cycling-repeat"])
        for message in (
            "Intervals POST failed with HTTP 500",
            "Intervals POST was rate-limited (HTTP 429)",
            "Intervals POST failed with HTTP 403",
            "connection reset",
        ):
            with self.subTest(message=message):
                _, text = self._run_write_refusing({"parse-check-ride": message})
                lines = {
                    line.split()[0]: line for line in text.splitlines() if line.startswith("  ")
                }
                self.assertIn("ERROR", lines["parse-check-ride"])

    def test_a_provider_that_parses_prose_is_information_not_a_product_failure(self) -> None:
        _, text, _ = self._run_write({"Ride", "Swim"})
        lines = {line.split()[0]: line for line in text.splitlines() if line.startswith("  ")}
        self.assertIn("provider parses step-like prose on Ride: yes", lines["parse-check-ride"])
        self.assertIn("provider parses step-like prose on Hike: no", lines["parse-check-hike"])
        for kind, *_ in probe.PARSE_CHECKS:
            self.assertIn("info", lines[kind])
            self.assertNotIn("MISMATCH", lines[kind])
        for kind, *_ in probe.ENTRY_PROBES:
            self.assertIn("exact", lines[kind], kind)

    def test_a_provider_that_parses_what_the_product_sends_fails_the_gate_probe(self) -> None:
        # Strength movement text contains `4x6`, but this fake only parses `4x200m`, so
        # damage the repeat probe by name instead.
        _, text, _ = self._run_write({"Swim"}, damage={"entry-swimming-repeat"})
        lines = {line.split()[0]: line for line in text.splitlines() if line.startswith("  ")}
        self.assertIn("MISMATCH", lines["entry-swimming-repeat"])
        self.assertIn("exact", lines["entry-swimming-minutes"])

    def test_the_default_probe_date_is_computed_ahead(self) -> None:
        today = dt.date(2026, 11, 29)
        self.assertEqual(
            probe.default_probe_date(today),
            (today + dt.timedelta(days=probe.DEFAULT_DATE_OFFSET_DAYS)).isoformat(),
        )
        self.assertGreaterEqual(probe.DEFAULT_DATE_OFFSET_DAYS, 365)
        later = probe.default_probe_date(dt.date(2027, 6, 1))
        self.assertGreater(later, probe.default_probe_date(today))

    def test_main_prints_probes_with_computed_default_and_touches_nothing(self) -> None:
        out = io.StringIO()
        with mock.patch.object(probe, "resolve_credentials", side_effect=AssertionError):
            with contextlib.redirect_stdout(out):
                self.assertEqual(probe.main([]), 0)
        self.assertIn(probe.default_probe_date(), out.getvalue())
        for kind, *_ in probe.ENTRY_PROBES:
            self.assertIn(kind, out.getvalue())
        self.assertIn("type:  Ride", out.getvalue())
        self.assertIn("title: 探測 游泳 4x200m 45分", out.getvalue())
        self.assertIn("| 4趟：主段 200公尺、休息 30秒", out.getvalue())

    def test_clean_without_a_date_refuses_before_any_network_call(self) -> None:
        err = io.StringIO()
        with mock.patch.object(probe, "resolve_credentials", side_effect=AssertionError):
            with contextlib.redirect_stderr(err):
                self.assertEqual(probe.main(["--clean"]), 2)
        self.assertIn("--date", err.getvalue())

    def test_write_refuses_a_date_holding_foreign_events(self) -> None:
        """The rule that the date must be empty survives a computed default."""
        transport = mock.Mock()
        transport.list_events.return_value = [{"id": 1, "external_id": "gcl:real"}]
        err = io.StringIO()
        with mock.patch.object(probe, "resolve_credentials", return_value=object()), \
                mock.patch.object(probe, "IntervalsTransport", return_value=transport), \
                contextlib.redirect_stderr(err):
            self.assertEqual(probe.main(["--write"]), 2)
        transport.bulk_upsert.assert_not_called()
        transport.delete_event.assert_not_called()

    def test_the_rebased_outlook_follows_the_rebased_week(self) -> None:
        """What #127 started checking, and what the rebase had stopped doing."""
        kind, _, plan_body = probe.PROBES[0]
        plan = probe._plan_for(kind, plan_body, DAY)
        week_start = dt.date.fromisoformat(plan["week"]["start"])
        self.assertEqual(
            [entry["week_start"] for entry in plan["cycle"]["outlook"]],
            [
                (week_start + dt.timedelta(days=7 * (index + 1))).isoformat()
                for index in range(len(plan["cycle"]["outlook"]))
            ],
        )

    def test_the_probe_date_falls_in_the_week_the_probe_built(self) -> None:
        kind, _, plan_body = probe.PROBES[0]
        plan = probe._plan_for(kind, plan_body, DAY)
        week_start = dt.date.fromisoformat(plan["week"]["start"])
        probe_day = dt.date.fromisoformat(DAY)
        self.assertLessEqual(week_start, probe_day)
        self.assertLess((probe_day - week_start).days, 7)

    def test_no_probe_can_be_mistaken_for_a_delivered_workout(self) -> None:
        """`gcl-probe:` is not `gcl:`, in both directions.

        The product owns an event by its `gcl:` external id, and `--clean` deletes every
        event whose id starts with `PROBE_PREFIX`. A prefix that was a prefix of the other
        would make one of those two operations reach the wrong events.
        """
        self.assertFalse(probe.PROBE_PREFIX.startswith("gcl:"))
        self.assertFalse("gcl:".startswith(probe.PROBE_PREFIX))
        built = probe._payloads(DAY)
        for kind, _, _, payload in built:
            with self.subTest(probe=kind):
                self.assertTrue(payload["external_id"].startswith(probe.PROBE_PREFIX))

    def test_each_probe_writes_its_own_event(self) -> None:
        built = probe._payloads(DAY)
        ids = [payload["external_id"] for _, _, _, payload in built]
        self.assertEqual(len(set(ids)), len(ids))


if __name__ == "__main__":
    unittest.main()
