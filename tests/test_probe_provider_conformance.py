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
        self.assertEqual(len(built), len(probe.PROBES) + len(probe.ENTRY_PROBES))
        self.assertEqual(
            [kind for kind, _, _, _ in built],
            [kind for kind, _, _ in probe.PROBES]
            + [entry[0] for entry in probe.ENTRY_PROBES],
        )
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
        for kind, _, sport, session_id, _ in probe.ENTRY_PROBES:
            with self.subTest(probe=kind):
                plan = probe._entry_plan_for(sport, session_id, DAY)
                self.assertEqual(validate_plan_state(plan)["errors"], [])

    def test_every_delivered_sport_has_a_probe(self) -> None:
        """A sport added to the product without a probe leaves the live gate uncovered."""
        probed = {"running"} | {entry[2] for entry in probe.ENTRY_PROBES}
        self.assertEqual(probed, set(delivery._PROVIDER_TYPES))

    def test_entry_payloads_use_the_provider_type_and_tempting_prose(self) -> None:
        built = {kind: (proposal, payload) for kind, _, proposal, payload in probe._payloads(DAY)}
        for kind, _, sport, _, description in probe.ENTRY_PROBES:
            with self.subTest(probe=kind):
                proposal, payload = built[kind]
                self.assertEqual(payload["type"], delivery._PROVIDER_TYPES[sport])
                self.assertEqual(payload["description"], description)
                self.assertEqual(proposal["workout"]["description"], description)
                self.assertNotIn("workout_doc", payload)
                self.assertIn("4x200m", description)
                self.assertTrue(
                    any(line.startswith("- ") for line in description.splitlines())
                )
                self.assertRegex(description, r"\d+分鐘")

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
        kind = "cycling-entry"
        for change in ({"type": "Run"}, {"description": "rewritten"}):
            with self.subTest(change=change):
                with self.assertRaises(delivery.DeliveryError):
                    delivery.verify_readback(*self._echo(kind, **change))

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
        self.assertIn("cycling-entry", out.getvalue())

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
