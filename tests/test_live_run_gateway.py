"""The watch data field over HTTP: pairing, uploads, and the reads that carry the run."""

import datetime as dt
import json
import sqlite3
import tempfile
import threading
import time
import urllib.error
import urllib.request
import unittest
from dataclasses import replace
from pathlib import Path

from garmin_coach_loop import connected_account, product_scope, profile_training
from garmin_coach_loop.gateway import (
    LIVE_RUN_PATH, MCP_PATH, WATCH_FIELD_SENDS, WATCH_PAIRING_PATH, WATCH_PAIRING_POLL_PATH,
    WATCH_PAIRING_REDEEM_PATH, WATCH_PASTE, WATCH_ROUTES, WATCH_RUN_KEPT, WATCH_STOP, CoachGateway,
    CoachGatewayHandler, CoachGatewayServer,
    GatewayConfig, GatewayError, run_preflight,
)
from garmin_coach_loop.identity import (
    lookup_or_create_owner, record_token_fingerprint, token_fingerprint, watch_device,
)
from garmin_coach_loop.live_run import RETENTION_SECONDS, LiveRunStore
from garmin_coach_loop.rate_limit import RateLimiter
from tests.test_gateway import (
    CLIENT_ID_VALUE, CLIENT_SECRET_VALUE, HMAC_KEY, NOW, TOKEN_A, TOKEN_B, FakeIntervals, GatewayTestCase,
    athlete_profile, publishable_plan,
)


SECRET = "a1" * 32
OTHER_SECRET = "b2" * 32


def running(seq, timer_ms, observed_at, **updates):
    return {"session_id": "fixture-1", "seq": seq, "observed_at": observed_at, "state": "running",
            "heart_rate_bpm": 140, "cadence_rpm": 84, "speed_mps": 2.8, "timer_ms": timer_ms,
            "distance_m": timer_ms * 0.0028, "altitude_m": 30.0, "ascent_m": 4, "descent_m": 3,
            "power_w": None, "steps_done": 0, **updates}


class WatchGatewayTestCase(GatewayTestCase):
    """A full-product gateway with two accounts, A holding a plan."""

    def setUp(self):
        super().setUp()
        self.owner = self.seed_owner(TOKEN_A, plan=self.seeded_plan())
        self.other = self.seed_owner(TOKEN_B, athlete_id="i2")

    def seeded_plan(self):
        return publishable_plan()

    def tool(self, token, name, arguments=None):
        status, reply = self.call("POST", MCP_PATH, body=self.tool_rpc(name, arguments),
                                  token=self.mcp_bearer(token))
        self.assertEqual(200, status, reply)
        return reply["result"]

    def read(self, token, tool="getCoachState"):
        result = self.tool(token, tool)
        self.assertFalse(result.get("isError"), result)
        return result["structuredContent"]

    def start(self, secret=SECRET, headers=None):
        status, started = self.call("POST", WATCH_PAIRING_PATH, body={"secret": secret}, headers=headers)
        self.assertEqual(200, status, started)
        return started

    def poll(self, code, secret=SECRET, headers=None):
        status, polled = self.call("POST", WATCH_PAIRING_POLL_PATH, body={"code": code, "secret": secret},
                                   headers=headers)
        self.assertEqual(200, status, polled)
        return polled

    def redeem(self, code, headers=None):
        status, redeemed = self.call("POST", WATCH_PAIRING_REDEEM_PATH, body={"code": code}, headers=headers)
        self.assertEqual(200, status, redeemed)
        return redeemed

    def pair(self, token=TOKEN_A, secret=SECRET):
        code = self.start(secret)["code"]
        self.assertEqual({"status": "pending"}, self.poll(code, secret))
        said = self.tool(token, "connectWatch", {"code": code})["structuredContent"]
        self.assertEqual("connected", said["status"], said)
        issued = self.poll(code, secret)
        self.assertEqual("issued", issued["status"])
        self.last_code = code
        return issued["credential"]

    def raw_post(self, path, body, *, token=None, headers=None):
        request = urllib.request.Request(self.base_url + path, data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json", **(headers or {})})
        if token is not None:
            request.add_header("Authorization", "Bearer " + token)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, dict(response.headers), json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, dict(exc.headers), json.loads(exc.read() or b"{}")


class WatchPairingTests(WatchGatewayTestCase):
    def test_a_code_said_in_the_conversation_pairs_the_watch_to_that_account(self):
        started = self.start()
        self.assertEqual({"code", "expires_in", "interval"}, set(started))
        self.assertEqual((8, 600, 5), (len(started["code"]), started["expires_in"], started["interval"]))
        code = started["code"]
        self.assertEqual({"status": "pending"}, self.poll(code))
        said = self.tool(TOKEN_A, "connectWatch", {"code": code.lower()[:4] + " " + code[4:]})
        self.assertFalse(said.get("isError"), said)
        result = said["structuredContent"]
        email = athlete_profile("i1")["email"]
        label = connected_account.masked_email(email)
        self.assertEqual(("connected", label), (result["status"], result["account_label"]))
        self.assertEqual((WATCH_FIELD_SENDS, WATCH_RUN_KEPT, WATCH_STOP),
                         (result["sends"], result["kept"], result["stop"]))
        # The conversation hears the whole address; the watch and the registry keep the mask.
        self.assertEqual(email, result["account_email"])
        self.assertIn("Full", result["watch"])
        self.assertIn("Only older fields", result["watch"])
        self.assertIn("Pairing code setting", result["watch"])
        self.assertIn(label, result["watch"])
        self.assertIn(email, result["watch"])
        self.assertNotIn("api_version", result)
        issued = self.poll(code)
        self.assertEqual(("issued", label), (issued["status"], issued["account_label"]))
        self.assertGreaterEqual(len(issued["credential"]), 32)
        # One credential per pairing, and the same code said again is the same pairing.
        self.assertEqual({"status": "invalid"}, self.poll(code))
        again = self.tool(TOKEN_A, "connectWatch", {"code": code})["structuredContent"]
        self.assertEqual("connected", again["status"])
        self.assertEqual({"paired_at", "last_seen_at", "account_label"},
                         set(watch_device(self.identity_db, self.owner)))
        self.assertEqual(label, watch_device(self.identity_db, self.owner)["account_label"])
        with sqlite3.connect(self.identity_db) as db:
            stored = "\n".join(repr(row) for table in ("watch_pairings", "watch_devices")
                               for row in db.execute(f"SELECT * FROM {table}"))
        self.assertNotIn(email, stored)
        # Nothing that opens anything reaches a log line: not the code, not either secret.
        for secret in (code, SECRET, issued["credential"]):
            self.assertFalse(any(secret in line for line in self.log_handler.records), secret)
        # Asked, said, issued, refused on the second poll, said again.
        events = [line for line in self.log_handler.records if '"event": "watch_pairing"' in line]
        self.assertEqual(5, len(events), events)

    def test_a_code_that_is_wrong_expired_or_taken_is_not_accepted_alike(self):
        code = self.start()["code"]
        self.assertEqual("connected", self.tool(TOKEN_A, "connectWatch", {"code": code})["structuredContent"]["status"])
        other_code = self.start(OTHER_SECRET)["code"]
        # Taken by another account while it is still live, then each other kind after.
        refusals = [self.tool(TOKEN_B, "connectWatch", {"code": code})["structuredContent"]]
        self.now = NOW.replace(minute=11)
        refusals += [
            self.tool(TOKEN_B, "connectWatch", {"code": other_code})["structuredContent"],  # expired
            self.tool(TOKEN_B, "connectWatch", {"code": "ZZZZ2222"})["structuredContent"],  # unknown
            self.tool(TOKEN_B, "connectWatch", {"code": "not a code"})["structuredContent"],
        ]
        for refusal in refusals:
            self.assertEqual({"status", "detail"}, set(refusal))
            self.assertEqual(refusals[0], refusal)
        self.assertEqual("code_not_accepted", refusals[0]["status"])
        for text in ("Full or Plugin", "same email or no email", "Pairing code setting", "Only older fields"):
            self.assertIn(text, refusals[0]["detail"])
        self.assertIsNone(watch_device(self.identity_db, self.other))

    def test_a_wrong_secret_never_receives_the_credential(self):
        code = self.start()["code"]
        self.tool(TOKEN_A, "connectWatch", {"code": code})
        self.assertEqual({"status": "invalid"}, self.poll(code, OTHER_SECRET))
        self.assertEqual("issued", self.poll(code)["status"])

    def test_a_secret_that_is_not_one_is_refused_before_anything_is_stored(self):
        for body in ({}, {"secret": "short"}, {"secret": SECRET, "owner_id": self.owner},
                     {"secret": "é" * 40}, {"secret": 12345678901234567890123456789012345}):
            with self.subTest(body=body):
                self.assertEqual(400, self.call("POST", WATCH_PAIRING_PATH, body=body)[0])

    def test_an_unreadable_email_costs_the_label_not_the_pairing(self):
        self.fake.profile_status = 403
        code = self.start()["code"]
        result = self.tool(TOKEN_A, "connectWatch", {"code": code})["structuredContent"]
        self.assertEqual(("connected", None, None),
                         (result["status"], result["account_label"], result["account_email"]))
        self.assertIn("Full", result["watch"])
        self.assertIn("link icon", result["watch"])
        self.assertNotIn("@", result["watch"])
        issued = self.poll(code)
        self.assertEqual(("issued", None), (issued["status"], issued["account_label"]))

    def test_pairing_another_watch_retires_the_first_credential(self):
        first = self.pair()
        self.gateway._watch_upload_limit = RateLimiter(10_000, 60)
        sample = running(1, 5000, int(time.time()))
        self.assertEqual(200, self.call("POST", LIVE_RUN_PATH, token=first, body=sample)[0])
        first_code = self.last_code
        second = self.pair(secret=OTHER_SECRET)
        status, refused = self.call("POST", LIVE_RUN_PATH, token=first, body=running(2, 10000, int(time.time())))
        self.assertEqual((401, "invalid_device_credential"), (status, refused["error"]))
        # The first watch's code, said again, no longer reports a connection it lost.
        again = self.tool(TOKEN_A, "connectWatch", {"code": first_code})["structuredContent"]
        self.assertEqual("code_not_accepted", again["status"])
        self.assertEqual(200, self.call("POST", LIVE_RUN_PATH, token=second,
                                        body=running(2, 10000, int(time.time())))[0])


class PhonePairingTests(WatchGatewayTestCase):
    """A code the conversation issues, pasted into the field's settings on the phone."""

    def ask(self, token=TOKEN_A):
        result = self.tool(token, "connectWatch", {})
        self.assertFalse(result.get("isError"), result)
        return result["structuredContent"]

    def test_with_no_code_the_conversation_issues_one_the_watch_redeems(self):
        issued = self.ask()
        email = athlete_profile("i1")["email"]
        label = connected_account.masked_email(email)
        self.assertEqual(("code_issued", email, label), (issued["status"], issued["account_email"],
                                                         issued["account_label"]))
        self.assertEqual(8, len(issued["code"]))
        self.assertEqual((WATCH_PASTE, WATCH_FIELD_SENDS, WATCH_RUN_KEPT, WATCH_STOP),
                         (issued["paste"], issued["sends"], issued["kept"], issued["stop"]))
        self.assertIn("not already on a single-field data page", issued["paste"])
        self.assertIn("wait for Full", issued["paste"])
        self.assertIn(label, issued["watch"])
        self.assertIn(email, issued["watch"])
        self.assertNotIn("api_version", issued)
        # Asked again before the watch redeems it: the same code, so either one pasted works.
        self.assertEqual(issued["code"], self.ask()["code"])
        redeemed = self.redeem(issued["code"])
        self.assertEqual(({"status", "credential", "account_label"}, "issued", label),
                         (set(redeemed), redeemed["status"], redeemed["account_label"]))
        self.assertEqual(label, watch_device(self.identity_db, self.owner)["account_label"])
        # The credential is the one a polled pairing is issued: it uploads for this account.
        self.gateway._watch_upload_limit = RateLimiter(10_000, 60)
        self.assertEqual(200, self.call("POST", LIVE_RUN_PATH, token=redeemed["credential"],
                                        body=running(1, 5000, int(time.time())))[0])
        self.assertEqual({"status": "invalid"}, self.redeem(issued["code"]))
        self.assertNotEqual(issued["code"], self.ask()["code"])
        for secret in (issued["code"], redeemed["credential"]):
            self.assertFalse(any(secret in line for line in self.log_handler.records), secret)
        # Issued, issued again, redeemed, refused, issued anew.
        events = [line for line in self.log_handler.records if '"event": "watch_pairing"' in line]
        self.assertEqual(5, len(events), events)

    def test_the_watch_redeems_nothing_that_is_not_a_live_issued_code(self):
        shown = self.start()["code"]
        self.tool(TOKEN_A, "connectWatch", {"code": shown})
        issued = self.ask(TOKEN_B)["code"]
        # A code a watch showed, junk, and a body with no code are one answer; a code said
        # back in the conversation is not a watch's code either.
        for body in ({"code": shown}, {"code": "TEST1234"}, {"code": "ZZZZ2222"}, {}, {"code": 7}):
            with self.subTest(body=body):
                status, answer = self.call("POST", WATCH_PAIRING_REDEEM_PATH, body=body)
                self.assertEqual((200, {"status": "invalid"}), (status, answer))
        said = self.tool(TOKEN_B, "connectWatch", {"code": issued})["structuredContent"]
        self.assertEqual("code_not_accepted", said["status"])
        self.assertIsNone(watch_device(self.identity_db, self.other))
        self.assertEqual("issued", self.redeem(issued)["status"])

    def test_an_unreadable_email_costs_the_label_not_the_code(self):
        self.fake.profile_status = 403
        issued = self.ask()
        self.assertEqual(("code_issued", None, None),
                         (issued["status"], issued["account_email"], issued["account_label"]))
        self.assertIn("link icon", issued["watch"])
        self.assertNotIn("@", issued["watch"])
        redeemed = self.redeem(issued["code"])
        self.assertEqual(("issued", None), (redeemed["status"], redeemed["account_label"]))

    def test_a_blank_code_is_refused_rather_than_read_as_none(self):
        refused = self.tool(TOKEN_A, "connectWatch", {"code": "  "})
        self.assertTrue(refused.get("isError"), refused)

    def test_redeeming_has_a_ceiling_for_everyone_together(self):
        """A caller that varies X-Real-IP is still held to one count for all."""
        self.gateway._watch_redeem_ceiling = RateLimiter(3, 600)
        code = self.ask()["code"]
        # A normal redeem inside the ceiling is unaffected.
        self.assertEqual("issued", self.redeem(code, headers={"X-Real-IP": "198.51.100.21"})["status"])
        for index in range(2):
            self.assertEqual({"status": "invalid"},
                             self.redeem("ZZZZ2222", headers={"X-Real-IP": f"198.51.100.{index + 22}"}))
        status, headers, refused = self.raw_post(WATCH_PAIRING_REDEEM_PATH, {"code": "ZZZZ2222"},
                                                 headers={"X-Real-IP": "203.0.113.99"})
        self.assertEqual((429, "rate_limited"), (status, refused["error"]))
        self.assertGreaterEqual(int(headers["Retry-After"]), 1)
        # Asking for a code and polling are not held to it.
        self.assertEqual("pending", self.poll(self.start()["code"])["status"])

    def test_redeeming_is_counted_per_source_address(self):
        here = {"X-Real-IP": "198.51.100.9"}
        for _ in range(10):
            self.redeem("ZZZZ2222", headers=here)
        status, headers, refused = self.raw_post(WATCH_PAIRING_REDEEM_PATH, {"code": "ZZZZ2222"}, headers=here)
        self.assertEqual((429, "rate_limited"), (status, refused["error"]))
        self.assertIn("Retry-After", headers)
        self.assertEqual({"status": "invalid"}, self.redeem("ZZZZ2222", headers={"X-Real-IP": "198.51.100.10"}))


def delivered_today_plan():
    """The fixture plan with today's (2026-08-13) interval run delivered to the calendar."""
    plan = publishable_plan()
    for item in plan["week"]["sessions"]:
        if item["session_id"] == "run-quality-01":
            item["execution"].update(external_id="9001", delivery_state="intervals_accepted")
    return plan


class PlannedStepsReceiptTests(WatchGatewayTestCase):
    def seeded_plan(self):
        return delivered_today_plan()

    def setUp(self):
        super().setUp()
        self.watch = self.pair()
        self.gateway._watch_upload_limit = RateLimiter(10_000, 60)
        self.gateway._watch_address_limits["live_run_samples"] = RateLimiter(10_000, 60)

    def post(self, sample):
        status, ack = self.call("POST", LIVE_RUN_PATH, token=self.watch, body=sample)
        self.assertEqual(200, status, ack)
        return ack

    def test_a_running_receipt_names_the_steps_of_todays_delivered_workout(self):
        now = int(time.time()) - 20
        first = self.post(running(1, 5000, now))
        # Warm-up, five repetitions of two steps, cool-down.
        self.assertEqual(("accepted", 12), (first["status"], first["planned_steps"]))
        self.assertEqual(12, self.post(running(2, 10000, now + 5))["planned_steps"])
        # A retransmission answers what the lost receipt did.
        again = self.post(running(2, 10000, now + 5))
        self.assertEqual(("duplicate", 12), (again["status"], again["planned_steps"]))
        paused = self.post({**running(3, 15000, now + 10), "state": "paused"})
        self.assertEqual({"session_id", "seq", "status"}, set(paused))

    def test_it_is_null_when_nothing_is_delivered_today_or_the_plan_cannot_be_read(self):
        # Another day: the same plan, read a day later, has no run scheduled today.
        self.now = NOW.replace(day=20)
        self.assertIsNone(self.post(running(1, 5000, int(time.time()) - 10))["planned_steps"])
        self.now = NOW
        for path in self.owner_dir(self.owner).rglob("store.json"):
            path.write_text("not json")
        again = self.post(running(1, 5000, int(time.time()), session_id="fixture-2"))
        self.assertEqual(("accepted", None), (again["status"], again["planned_steps"]))

    def test_reading_the_plan_for_a_receipt_writes_nothing(self):
        before = self.snapshot(self.owner_dir(self.owner))
        self.post(running(1, 5000, int(time.time())))
        self.assertEqual(before, self.snapshot(self.owner_dir(self.owner)))


class WatchRunReadTests(WatchGatewayTestCase):
    def setUp(self):
        super().setUp()
        self.watch = self.pair()
        # A whole run arrives here in one burst; a real watch spends 20 minutes on it.
        self.gateway._watch_upload_limit = RateLimiter(10_000, 60)
        self.gateway._watch_address_limits["live_run_samples"] = RateLimiter(10_000, 60)
        self.sample = running(1, 5000, int(time.time()))

    def post(self, sample):
        status, ack = self.call("POST", LIVE_RUN_PATH, token=self.watch, body=sample)
        self.assertEqual(200, status, ack)
        return ack

    def finish_a_run(self, minutes=20, start=None):
        start = int(time.time()) - minutes * 60 - 30 if start is None else start
        for seq in range(1, minutes * 12 + 1):
            self.assertEqual("accepted", self.post(running(seq, seq * 5000, start + seq * 5))["status"])
        self.post({"session_id": "fixture-1", "seq": minutes * 12 + 1, "observed_at": start + minutes * 60 + 3,
                   "state": "ended", "heart_rate_bpm": None, "cadence_rpm": None, "speed_mps": None})

    def test_a_finished_run_reaches_both_reads_for_its_owner_only(self):
        self.assertIsNone(self.read(TOKEN_A)["watch_run"])
        provider_calls = len(self.fake.calls)
        self.finish_a_run()
        self.assertEqual(provider_calls, len(self.fake.calls))
        for tool in ("getCoachState", "startCoachSession"):
            with self.subTest(tool=tool):
                recap = self.read(TOKEN_A, tool)["watch_run"]
                self.assertEqual(("pacepal_run_watch_field", "ended", 20.0, 3.36, 140),
                                 (recap["source"], recap["state"], recap["timer_minutes"], recap["distance_km"],
                                  recap["average_hr"]))
        # An account with no paired watch reads exactly what it read before watches existed.
        self.assertNotIn("watch_run", self.read(TOKEN_B))
        self.assertNotIn("watch_run", self.read(TOKEN_B, "startCoachSession"))

    def run_at_now(self):
        """A run that ended just before the gateway's own now, so its day is in the read."""
        wall = NOW.timestamp()
        self.gateway.live_runs = LiveRunStore(clock=lambda: wall, monotonic=time.monotonic)
        self.finish_a_run(start=int(wall) - 20 * 60 - 30)

    def test_a_run_intervals_has_not_listed_is_read_first_and_said_to_be_the_only_record(self):
        self.fake.activities = [{"id": "i4001", "type": "Run", "start_date_local": "2026-08-11T07:00:00",
                                 "moving_time": 1200, "distance": 3360.0, "average_speed": 2.8,
                                 "average_heartrate": 140}]
        self.run_at_now()
        answer = self.read(TOKEN_A, "startCoachSession")
        self.assertEqual("watch_run", next(iter(answer)))
        handed = answer["watch_run"]
        self.assertEqual(("not_yet", "latest_run"), (handed["in_intervals"], next(iter(handed))))
        self.assertIn("Intervals' latest run is 2026-08-11, not this one", handed["latest_run"])
        self.assertEqual(20.0, handed["timer_minutes"])

    def test_once_intervals_lists_the_run_the_read_carries_one_source(self):
        self.fake.activities = [{"id": "i4002", "type": "Run", "start_date_local": "2026-08-13T07:39:35",
                                 "moving_time": 1190, "distance": 3355.0, "average_speed": 2.8,
                                 "average_heartrate": 139}]
        self.run_at_now()
        handed = self.read(TOKEN_A, "startCoachSession")["watch_run"]
        self.assertEqual({"source", "started_at", "in_intervals", "note"}, set(handed))
        # The id the same run carries in recent_actuals, so the model can find it there.
        self.assertEqual("intervals:i4002", handed["in_intervals"])

    def test_a_read_that_built_no_context_claims_neither_way(self):
        self.run_at_now()
        handed = self.read(TOKEN_A)["watch_run"]
        self.assertEqual("unknown", handed["in_intervals"])
        self.assertNotIn("latest_run", handed)

    def test_the_run_does_not_wait_on_an_intervals_permission(self):
        self.finish_a_run()
        limited = "synthetic-calendar-only"
        record_token_fingerprint(self.identity_db, token_fingerprint(limited, hmac_key=HMAC_KEY),
                                 self.owner, "intervals", scope_names=("CALENDAR:READ",))
        self.assertEqual("ended", self.read(limited)["watch_run"]["state"])

    def test_the_watch_run_changes_nothing_the_coach_counts_or_stores(self):
        before = self.read(TOKEN_A, "startCoachSession")
        state_before = self.read(TOKEN_A)
        self.finish_a_run()
        after = self.read(TOKEN_A, "startCoachSession")
        state_after = self.read(TOKEN_A)
        self.assertIsNone(before.pop("watch_run"))
        self.assertIsNotNone(after.pop("watch_run"))
        for answer in (before, after):
            answer["context"].pop("context_id")
        self.assertEqual(before, after)
        self.assertIsNone(state_before.pop("watch_run"))
        self.assertIsNotNone(state_after.pop("watch_run"))
        self.assertEqual(state_before, state_after)
        # A sample carries the session id and only a recap carries this key.
        for path in self.state_root.rglob("*"):
            if path.is_file():
                for trace in (b"fixture-1", b"stopped_or_walking"):
                    self.assertNotIn(trace, path.read_bytes(), path)

    def test_a_finished_run_is_held_a_day_then_dropped(self):
        wall, elapsed = [time.time()], [1000.0]
        self.gateway.live_runs = LiveRunStore(clock=lambda: wall[0], monotonic=lambda: elapsed[0])
        self.finish_a_run(start=int(wall[0]) - 20 * 60 - 30)
        wall[0] += RETENTION_SECONDS - 60
        elapsed[0] += RETENTION_SECONDS - 60
        self.assertEqual("ended", self.read(TOKEN_A)["watch_run"]["state"])
        wall[0] += 60
        elapsed[0] += 60
        self.assertIsNone(self.read(TOKEN_A)["watch_run"])
        self.assertIsNone(self.read(TOKEN_A, "startCoachSession")["watch_run"])

    def test_the_device_credential_opens_uploads_and_nothing_else(self):
        for bad in (None, TOKEN_A, self.mcp_bearer(TOKEN_A), self.watch + "x"):
            with self.subTest(bearer=bad):
                status, refused = self.call("POST", LIVE_RUN_PATH, token=bad, body=self.sample)
                self.assertEqual((401, "invalid_device_credential"), (status, refused["error"]))
        self.assertEqual(401, self.call("POST", MCP_PATH, token=self.watch,
                                        body=self.tool_rpc("getCoachState"))[0])
        self.assertEqual(400, self.call("POST", LIVE_RUN_PATH, token=self.watch,
                                        body={**self.sample, "owner_id": self.owner})[0])
        refusals = [line for line in self.log_handler.records if '"event": "watch_authentication"' in line]
        self.assertEqual(4, len(refusals), refusals)
        self.assertFalse(any(self.watch in line for line in self.log_handler.records))


class WatchRateLimitTests(WatchGatewayTestCase):
    def test_asking_for_codes_is_counted_per_source_address(self):
        here = {"X-Real-IP": "203.0.113.7"}
        for _ in range(10):
            self.start(headers=here)
        status, headers, refused = self.raw_post(WATCH_PAIRING_PATH, {"secret": SECRET}, headers=here)
        self.assertEqual((429, "rate_limited"), (status, refused["error"]))
        self.assertGreaterEqual(int(headers["Retry-After"]), 1)
        # Another address has its own count, and a header that is not an address is the
        # socket peer's count rather than a key of the caller's choosing.
        self.start(headers={"X-Real-IP": "2001:db8::7"})
        for _ in range(10):
            self.start(headers={"X-Real-IP": "not-an-address"})
        self.assertEqual(429, self.raw_post(WATCH_PAIRING_PATH, {"secret": SECRET},
                                            headers={"X-Real-IP": "127.0.0.1"})[0])

    def test_codes_have_a_ceiling_for_everyone_together(self):
        """A caller with many addresses still cannot grow the registry without end."""
        self.gateway._watch_start_ceiling = RateLimiter(3, 600)
        for index in range(3):
            self.start(headers={"X-Real-IP": f"198.51.100.{index + 1}"})
        status, headers, refused = self.raw_post(WATCH_PAIRING_PATH, {"secret": SECRET},
                                                 headers={"X-Real-IP": "203.0.113.200"})
        self.assertEqual((429, "rate_limited"), (status, refused["error"]))
        self.assertIn("Retry-After", headers)
        # Polls write no row and are not held to it.
        self.assertEqual({"status": "invalid"}, self.poll("ZZZZ2222"))

    def test_one_ipv6_subscriber_block_is_one_count(self):
        self.gateway._watch_address_limits["watch_pairing_start"] = RateLimiter(2, 600)
        for suffix in ("::1", "::2"):
            self.start(headers={"X-Real-IP": "2001:db8:1:2" + suffix})
        self.assertEqual(429, self.raw_post(WATCH_PAIRING_PATH, {"secret": SECRET},
                                            headers={"X-Real-IP": "2001:db8:1:2::3"})[0])
        self.start(headers={"X-Real-IP": "2001:db8:1:3::1"})

    def test_polling_and_uploads_are_counted_too(self):
        code = self.start()["code"]
        here = {"X-Real-IP": "198.51.100.4"}
        for _ in range(60):
            self.poll(code, headers=here)
        self.assertEqual(429, self.raw_post(WATCH_PAIRING_POLL_PATH, {"code": code, "secret": SECRET},
                                            headers=here)[0])
        watch = self.pair()
        for seq in range(1, 31):
            self.assertEqual(200, self.call("POST", LIVE_RUN_PATH, token=watch,
                                            body=running(seq, seq * 5000, int(time.time())))[0])
        status, headers, refused = self.raw_post(LIVE_RUN_PATH, running(31, 155000, int(time.time())), token=watch)
        self.assertEqual((429, "rate_limited"), (status, refused["error"]))
        self.assertIn("Retry-After", headers)

    def test_an_account_saying_codes_in_a_loop_is_stopped(self):
        for _ in range(10):
            self.assertEqual("code_not_accepted",
                             self.tool(TOKEN_A, "connectWatch", {"code": "ZZZZ2222"})["structuredContent"]["status"])
        refused = self.tool(TOKEN_A, "connectWatch", {"code": "ZZZZ2222"})
        self.assertTrue(refused.get("isError"), refused)
        self.assertIn("rate_limited", json.dumps(refused))
        # Another account is not held to this one's count.
        self.assertEqual("code_not_accepted",
                         self.tool(TOKEN_B, "connectWatch", {"code": "ZZZZ2222"})["structuredContent"]["status"])


class PluginWatchCase(WatchGatewayTestCase):
    deployment_product = "training"

    def seeded_plan(self):
        return delivered_today_plan()


class IndependentWatchTests(PluginWatchCase):
    def test_both_product_registries_steps_and_handoff_over_http(self):
        full = WatchGatewayTestCase()
        full.setUp()
        self.addCleanup(full.tearDown)
        previous = full.pair()
        self.assertNotIn("watch_run", self.read(TOKEN_A))
        for path in (WATCH_PAIRING_PATH, WATCH_PAIRING_POLL_PATH):
            self.assertEqual(404, self.call("POST", path, body={"secret": SECRET})[0])
        self.assertTrue(self.tool(TOKEN_A, "connectWatch", {"code": full.last_code})["isError"])
        issued = self.tool(TOKEN_A, "connectWatch")["structuredContent"]
        self.assertEqual("code_issued", issued["status"])
        self.assertRegex(issued["code"], r"^P-[23456789ABCDEFGHJKMNPQRSTVWXYZ]{8}$")
        self.assertNotIn("Show pairing code on the watch", issued["paste"])
        self.assertIn("not already on a single-field data page", issued["paste"])
        self.assertIn("wait for Plugin", issued["paste"])
        self.assertIn("Plugin", issued["watch"])
        code = issued["code"][2:]
        self.assertEqual({"status": "invalid"}, full.redeem(code))
        self.assertEqual({"status": "invalid"}, self.redeem(issued["code"]))
        self.assertEqual(issued["code"], self.tool(TOKEN_A, "connectWatch")["structuredContent"]["code"])
        credential = self.redeem(code)["credential"]
        self.assertEqual({"status": "invalid"}, self.redeem(code))
        self.assertNotIn("watch_run", self.read(TOKEN_B))

        clock = int(NOW.timestamp())
        self.gateway.live_runs = LiveRunStore(clock=lambda: clock, monotonic=time.monotonic)
        full.gateway.live_runs = LiveRunStore(clock=lambda: clock, monotonic=time.monotonic)
        sample = running(1, 1200000, clock - 10)
        self.assertEqual(401, self.call("POST", LIVE_RUN_PATH, token=previous, body=sample)[0])
        self.assertEqual(401, full.call("POST", LIVE_RUN_PATH, token=credential, body=sample)[0])
        self.assertIsNone(full.read(TOKEN_A)["watch_run"])
        self.assertEqual(400, self.call("POST", LIVE_RUN_PATH, token=credential,
                                        body={**sample, "resting_hr_bpm": 52})[0])
        status, receipt = self.call("POST", LIVE_RUN_PATH, token=credential, body=sample)
        self.assertEqual((200, 12), (status, receipt["planned_steps"]))
        self.assertIsNone(full.read(TOKEN_A)["watch_run"])
        # The old full-product device still reaches its own plan; the new client
        # routes to only one service. One registry never revokes the other's devices.
        status, receipt = full.call("POST", LIVE_RUN_PATH, token=previous, body=sample)
        self.assertEqual((200, None), (status, receipt["planned_steps"]))

        self.fake.activities = []
        review = self.read(TOKEN_A, "startCoachSession")["watch_run"]
        self.assertEqual("not_yet", review["in_intervals"])
        self.fake.activities = [{"id": "i4002", "type": "Run", "start_date_local": "2026-08-13T07:39:35",
                                 "moving_time": 1200, "distance": 3360.0, "average_speed": 2.8}]
        synced = self.read(TOKEN_A, "startCoachSession")["watch_run"]
        self.assertEqual({"source", "started_at", "in_intervals", "note"}, set(synced))
        self.assertEqual("intervals:i4002", synced["in_intervals"])
        self.assertFalse(any("/wellness" in url for _, url in self.fake.calls))

    def test_issue_only_annotation_and_product_marker_without_an_email(self):
        self.fake.profile_status = 403
        result = self.tool(TOKEN_A, "connectWatch")["structuredContent"]
        self.assertIsNone(result["account_email"])
        self.assertIn("shows Plugin before each run", result["watch"])
        self.assertFalse(self.gateway.surface.tools_by_name["connectWatch"].annotations["destructiveHint"])
        self.assertTrue(product_scope.FULL_SURFACE.tools_by_name["connectWatch"].annotations["destructiveHint"])

    def test_expired_plugin_code_preserves_working_device_until_new_code_is_redeemed(self):
        def issue():
            return self.tool(TOKEN_A, "connectWatch")["structuredContent"]["code"][2:]

        original = self.redeem(issue())["credential"]
        expires = issue()
        self.now += dt.timedelta(hours=25)
        self.assertEqual({"status": "invalid"}, self.redeem(expires))
        sample = running(1, 5000, int(time.time()))
        self.assertEqual(200, self.call("POST", LIVE_RUN_PATH, token=original, body=sample)[0])
        replacement = self.redeem(issue())["credential"]
        self.assertEqual(401, self.call("POST", LIVE_RUN_PATH, token=original, body=sample)[0])
        self.assertEqual(200, self.call("POST", LIVE_RUN_PATH, token=replacement, body=sample)[0])


class TrainingProductBoundaryTests(unittest.TestCase):
    """The deployment capability gates HTTP routes, the catalogue and the actual reads."""

    def gateway_for(self, product, health_data):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = GatewayConfig(
            state_root=Path(tmp.name).resolve(), token_hmac_key=HMAC_KEY, product=product,
            intervals_client_id=CLIENT_ID_VALUE, intervals_client_secret=CLIENT_SECRET_VALUE,
            health_data=health_data,
        )
        run_preflight(config)
        gateway = CoachGateway(config, fetch=FakeIntervals(), now=lambda: NOW)
        owner = lookup_or_create_owner(config.identity_db_path, "intervals", "synthetic-athlete")
        record_token_fingerprint(config.identity_db_path, token_fingerprint(TOKEN_A, hmac_key=HMAC_KEY),
                                 owner, "intervals", scope_names=("ACTIVITY:READ",))
        return gateway, owner

    def closed(self):
        return (("hybrid", False),)

    def test_watch_capability_of_each_deployment(self):
        for product, health_data in (*self.closed(), ("hybrid", True), ("training", False), ("training", True)):
            with self.subTest(product=product, health_data=health_data):
                gateway, _ = self.gateway_for(product, health_data)
                expected = product == "training" or health_data
                self.assertIs(expected, gateway.config.watch_pairing)
                self.assertIs(expected, "connectWatch" in gateway.surface.tools_by_name)

    def test_a_closed_deployment_answers_every_watch_route_404(self):
        for product, health_data in self.closed():
            with self.subTest(product=product, health_data=health_data):
                gateway, _ = self.gateway_for(product, health_data)
                server = CoachGatewayServer(("127.0.0.1", 0), CoachGatewayHandler, gateway=gateway)
                thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
                thread.start()
                try:
                    for path in WATCH_ROUTES:
                        request = urllib.request.Request(
                            "http://127.0.0.1:%d%s" % (server.server_address[1], path),
                            data=json.dumps({"secret": SECRET, "code": "K7P4QX9A"}).encode(), method="POST",
                            headers={"Content-Type": "application/json", "Authorization": "Bearer synthetic-watch"},
                        )
                        with self.assertRaises(urllib.error.HTTPError) as refused:
                            urllib.request.urlopen(request, timeout=10)
                        refused.exception.close()
                        self.assertEqual(404, refused.exception.code, path)
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(5)

    def test_a_closed_deployment_refuses_the_pairing_act_called_directly(self):
        for product, health_data in self.closed():
            with self.subTest(product=product, health_data=health_data):
                gateway, owner = self.gateway_for(product, health_data)
                self.assertNotIn("connectWatch", gateway.surface.tools_by_name)
                for call in (lambda: gateway.route("watch_connect", owner, TOKEN_A, {"code": "K7P4QX9A"}),
                             lambda: gateway.start_watch_pairing({"secret": SECRET}),
                             lambda: gateway.poll_watch_pairing({"code": "K7P4QX9A", "secret": SECRET}),
                             lambda: gateway.redeem_phone_pairing({"code": "K7P4QX9A"}),
                             lambda: gateway.route("watch_connect", owner, TOKEN_A, {}),
                             lambda: gateway.live_run_writer("synthetic-watch")):
                    with self.assertRaises(GatewayError) as refused:
                        call()
                    self.assertEqual(404, refused.exception.status)

    def test_a_closed_read_never_returns_samples_its_store_holds(self):
        for product, health_data in self.closed():
            with self.subTest(product=product, health_data=health_data):
                gateway, owner = self.gateway_for(product, health_data)
                gateway.live_runs.ingest(owner, running(1, 5000, int(time.time())))
                for kind in ("state", "session"):
                    answer = gateway.route(kind, owner, TOKEN_A, {})
                    self.assertNotIn("watch_run", answer)
                    self.assertNotIn("fixture-1", json.dumps(answer))

    def test_the_plugin_catalogue_offers_only_issuing_a_phone_code(self):
        for health_data in (False, True):
            with self.subTest(health_data=health_data):
                served = product_scope.surface(health_data, product="training")
                self.assertEqual({}, served.tools_by_name["connectWatch"].input_schema["properties"])
        self.assertEqual(
            profile_training.TOOL_CATALOGUE_SHA256,
            product_scope.surface(False, product="training").tool_catalogue_sha256(),
        )


if __name__ == "__main__":
    unittest.main()
