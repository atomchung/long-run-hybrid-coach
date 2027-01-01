"""The MCP entry -- the only HTTP entry -- against a real loopback server.

Every test here goes through a real socket and the real handler, so what is asserted is
what an MCP client would actually receive -- including the response headers, which is
where the OAuth discovery contract lives.
"""

from __future__ import annotations

import base64
import copy
import datetime as dt
import hashlib
import http.client
import json
import logging
import re
import sqlite3
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import replace
from pathlib import Path
from typing import Any

from garmin_coach_loop import (
    athlete_evidence,
    gateway,
    mcp_sdk_transport,
    mcp_transport,
    orchestration,
    owner_data,
    product_identity,
    request_events,
    security_log,
    token_envelope,
)
from garmin_coach_loop.gateway import (
    AUTHORIZATION_CODE_TTL_SECONDS,
    CONTEXT_RETENTION_SECONDS,
    HELD_SESSION_READ,
    CoachGateway,
    INTERVALS_AUTHORIZE_URL,
    INTERVALS_OAUTH_SCOPES,
    MAX_REGISTERED_CLIENT_NAME_CHARACTERS,
    MAX_REGISTERED_REDIRECT_URI_CHARACTERS,
    MAX_REGISTERED_REDIRECT_URIS,
    MAX_REGISTRATION_BYTES,
    MAX_REQUEST_BYTES,
    PRODUCT_VERSION,
    authorization_server_metadata,
    protected_resource_metadata,
    public_base_url,
)
from garmin_coach_loop.identity import (
    IdentityError,
    activity_report,
    client_origin_disclosed,
    lookup_or_create_owner,
    owner_for_fingerprint,
    owner_for_provider_athlete,
    record_token_fingerprint,
    token_fingerprint,
)
from garmin_coach_loop.mcp_transport import (
    MAX_CLIENT_RESULT_CHARACTERS,
    TOOLS,
    TOOLS_BY_NAME,
    client_result_characters,
    client_result_json,
)
from mcp_types.jsonrpc import INVALID_PARAMS, INVALID_REQUEST, METHOD_NOT_FOUND, PARSE_ERROR
from mcp_types.version import (
    HANDSHAKE_PROTOCOL_VERSIONS,
    LATEST_HANDSHAKE_VERSION,
    MODERN_PROTOCOL_VERSIONS,
)

# The 2025-era revision every client this product is actually reached from negotiates --
# claude.ai's connector, ChatGPT's, Codex, the local MCP client in `hosted.py`. Written
# out rather than read from the SDK's registry because these tests are about what those
# clients see, and the newest revision the SDK *could* negotiate is a different question
# (`LATEST_HANDSHAKE_VERSION`, used where that is what a test means).
PROTOCOL_VERSION = "2025-06-18"

# A value no MCP revision will ever be. The refusal tests need one, and every date-shaped
# placeholder they used to use -- 2026-07-28 most of all -- is now a revision this server
# serves.
UNSERVED_VERSION = "not-a-version"
from garmin_coach_loop.store import canonical_hash, init_store, read_current_plan

# `test_gateway`'s harness -- a real loopback server over one injected fetcher --
# reused rather than rebuilt: a second fake provider would be a second answer to what
# Intervals does. Resolved by the documented `unittest discover -s tests` run, which puts
# this directory on the path.
from test_gateway import (
    CLIENT_ID_VALUE,
    CLIENT_SECRET_VALUE,
    HMAC_KEY,
    RUN_SPORT_SETTINGS,
    TOKEN_A,
    TOKEN_B,
    UNKNOWN_TOKEN,
    WEEKLY_CHANGE,
    GatewayTestCase,
    as_change_request,
    athlete_profile,
    onboarding,
    load,
    publishable_plan,
    recovery_signals_upload,
    release_identity_for,
)


ROOT = Path(__file__).resolve().parents[1]


class McpTestCase(GatewayTestCase):
    """One MCP request over the real server, with the headers kept."""

    def post_mcp(
        self,
        message: Any = None,
        *,
        token: str | None = TOKEN_A,
        bearer: str | None = None,
        raw: bytes | None = None,
        content_type: str = "application/json",
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        """``token`` is the athlete's Intervals token, sent as the envelope around it.

        ``bearer`` overrides that with a verbatim value, for the cases where what the
        client presents is exactly the point: a bare provider token, an envelope minted
        for another origin, a value this gateway never issued.
        """
        data = raw if raw is not None else json.dumps(message).encode("utf-8")
        request = urllib.request.Request(self.base_url + "/mcp", data=data, method="POST")
        request.add_header("Content-Type", content_type)
        if bearer is not None:
            request.add_header("Authorization", "Bearer " + bearer)
        elif token is not None:
            request.add_header("Authorization", "Bearer " + self.mcp_bearer(token))
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, dict(exc.headers), exc.read()

    def rpc(self, method: str, params: Any = None, *, message_id: Any = 1, **kwargs) -> Any:
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": message_id, "method": method}
        if params is not None:
            message["params"] = params
        status, _, body = self.post_mcp(message, **kwargs)
        self.assertEqual(200, status)
        return json.loads(body)

    def tool_result(
        self, name: str, arguments: dict[str, Any] | None = None, **kwargs
    ) -> Any:
        return self.rpc(
            "tools/call", {"name": name, "arguments": arguments or {}}, **kwargs
        )["result"]

    @staticmethod
    def tool_payload(result: dict[str, Any]) -> dict[str, Any]:
        content = result["content"]
        assert len(content) == 1, content
        assert content[0]["type"] == "text", content
        return json.loads(content[0]["text"])

    def register(self, *redirect_uris: Any, **body: Any) -> tuple[int, Any]:
        """RFC 7591 registration, as an MCP client with no configured id sends it."""
        return self.call(
            "POST", "/oauth/register", body={"redirect_uris": list(redirect_uris), **body}
        )

    def registered_client_id(self, *redirect_uris: str) -> str:
        status, payload = self.register(*redirect_uris)
        self.assertEqual(201, status, payload)
        return payload["client_id"]

    def request(
        self,
        method: str,
        url: str,
        *,
        form: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], Any]:
        """One HTTP call whose answer may be a redirect or a page rather than JSON.

        ``call`` follows redirects and parses the body as JSON, which is right for every
        route a program talks to and wrong for the three an athlete's browser reaches.
        """
        data = urllib.parse.urlencode(form).encode("utf-8") if form is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        if data is not None:
            request.add_header("Content-Type", "application/x-www-form-urlencoded")

        opener = urllib.request.build_opener(_NoRedirect)
        try:
            with opener.open(request, timeout=10) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, dict(exc.headers), exc.read()

    @staticmethod
    def query_of(location: str) -> dict[str, str]:
        return {
            key: values[0]
            for key, values in urllib.parse.parse_qs(
                urllib.parse.urlsplit(location).query
            ).items()
        }

    def chain(self) -> list[tuple[str, str, str | None]]:
        return [
            (event["event"], event["result"], event["reason"])
            for event in self.security_events()
        ]

    def authorize_url(self, client_id: str, redirect_uri: str, **overrides: str) -> str:
        query = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": CODE_CHALLENGE,
            "code_challenge_method": "S256",
            **overrides,
        }
        return self.base_url + "/oauth/authorize?" + urllib.parse.urlencode(query)

    # The two shapes a refused registration takes. RFC 7591 has one error code for both,
    # so what separates them is the description -- and they have opposite fixes, which is
    # the whole reason the description is there.
    MALFORMED = "must be an https URL"
    BLOCKED = "does not accept callbacks on that origin"

    def assert_registration_refused(self, redirect_uris: Any, *, because: str) -> None:
        status, payload = (
            self.register(*redirect_uris)
            if isinstance(redirect_uris, (list, tuple))
            else self.call("POST", "/oauth/register", body=redirect_uris)
        )
        self.assertEqual(400, status, payload)
        self.assertEqual({"error", "error_description"}, set(payload))
        self.assertEqual("invalid_redirect_uri", payload["error"])
        self.assertIn(because, payload["error_description"])


# --------------------------------------------------------------------------------------
# Identity and the OAuth challenge
# --------------------------------------------------------------------------------------


class McpAuthenticationTests(McpTestCase):
    def _challenge(self, headers: dict[str, str]) -> str:
        value = headers.get("WWW-Authenticate")
        self.assertIsNotNone(value, "a 401 on /mcp must say where to authorize")
        return str(value)

    def test_a_request_without_a_token_is_refused_and_points_at_the_metadata(self):
        status, headers, body = self.post_mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, token=None
        )

        self.assertEqual(401, status)
        self.assertEqual({"status": "blocked", "error": "unauthorized"}, json.loads(body))
        # The path-aware spelling: RFC 9728 derives it from the resource's own path,
        # and this resource is `/mcp` rather than the host. Both are served, so this is
        # about what a client validating the document against the resource is told.
        self.assertEqual(
            'Bearer resource_metadata="%s/.well-known/oauth-protected-resource/mcp"'
            % self.base_url,
            self._challenge(headers),
        )
        # Identity precedes the protocol: nothing was parsed, so nothing was dispatched.
        self.assertEqual([], self.fake.calls)

    def test_an_unknown_token_is_refused_the_same_way_and_creates_no_state(self):
        status, headers, body = self.post_mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, token=UNKNOWN_TOKEN
        )

        self.assertEqual(401, status)
        self.assertEqual({"status": "blocked", "error": "unauthorized"}, json.loads(body))
        self.assertIn("resource_metadata=", self._challenge(headers))
        self.assertFalse((self.state_root / "owners").exists())

    def test_a_bare_intervals_token_is_not_an_identity_this_entry_accepts(self):
        # The athlete's own provider credential, presented directly. It resolves to
        # nothing: an MCP bearer is only ever a token this gateway issued, which is what
        # stops a client from holding one it could leak as the athlete's whole Intervals
        # account. This entry is the only one, so this is now the whole statement --
        # `RetiredRestSurfaceTests` holds the paths that used to answer it.
        self.seed_owner(TOKEN_A, plan=publishable_plan())

        status, headers, body = self.post_mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, bearer=TOKEN_A
        )

        self.assertEqual(401, status)
        self.assertEqual({"status": "blocked", "error": "unauthorized"}, json.loads(body))
        self.assertIn("resource_metadata=", self._challenge(headers))
        self.assertEqual([], self.fake.calls)

    def test_a_token_minted_for_another_origin_is_refused(self):
        # Audience, the check a passthrough bearer could not support: this same code
        # deployed twice must not accept the other deployment's tokens, and neither must
        # one host accept a token an athlete obtained for another.
        self.seed_owner(TOKEN_A, plan=publishable_plan())
        elsewhere = self.mcp_bearer(TOKEN_A, base_url="https://coach.example")

        status, headers, body = self.post_mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, bearer=elsewhere
        )

        self.assertEqual(401, status)
        self.assertEqual({"status": "blocked", "error": "unauthorized"}, json.loads(body))
        self.assertIn("resource_metadata=", self._challenge(headers))

        # And it is accepted on the host it was actually issued for.
        status, _, _ = self.post_mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            bearer=elsewhere,
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "coach.example"},
        )
        self.assertEqual(200, status)

    def test_the_envelope_kinds_are_not_interchangeable(self):
        # One key, four uses. A state, a code or a client registration presented as a
        # bearer opens nothing, because the kind is part of what the tag covers.
        self.seed_owner(TOKEN_A, plan=publishable_plan())
        payload = {
            "intervals_token": TOKEN_A,
            "aud": self.base_url + "/mcp",
            "scope": "ACTIVITY:READ",
            "client_redirect_uri": "https://client.example/callback",
            "redirect_uris": ["https://client.example/callback"],
            "code_challenge": "x",
            "iat": int(self.now.timestamp()),
        }
        for kind in (
            token_envelope.AUTHORIZE_STATE,
            token_envelope.AUTHORIZATION_CODE,
            token_envelope.CLIENT_REGISTRATION,
        ):
            with self.subTest(kind=kind):
                wrong = token_envelope.seal(payload, kind=kind, key=HMAC_KEY)
                status, _, body = self.post_mcp(
                    {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, bearer=wrong
                )
                self.assertEqual(401, status)
                self.assertEqual(
                    {"status": "blocked", "error": "unauthorized"}, json.loads(body)
                )

    def test_the_challenge_names_the_origin_the_client_reached_through_a_proxy(self):
        _, headers, _ = self.post_mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            token=None,
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "coach.example"},
        )

        self.assertEqual(
            'Bearer resource_metadata="https://coach.example'
            '/.well-known/oauth-protected-resource/mcp"',
            self._challenge(headers),
        )

    def test_the_challenge_names_a_document_that_is_actually_served(self):
        """A challenge pointing at a 404 is worse than no challenge at all."""
        _, headers, _ = self.post_mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, token=None
        )
        named = re.search(r'resource_metadata="([^"]+)"', self._challenge(headers))
        assert named is not None, self._challenge(headers)

        with urllib.request.urlopen(named.group(1), timeout=10) as response:
            document = json.loads(response.read())
        self.assertEqual(200, response.status)
        # And it is the document for this resource, not for the host it happens to sit on.
        self.assertEqual(self.base_url + "/mcp", document["resource"])

    def test_every_spelling_a_client_looks_under_answers_with_the_same_document(self):
        """Discovery is the one failure a client cannot recover from.

        Two of these three are the RFC's own spellings. The third -- the well-known
        segment joined onto the end of the endpoint URL -- is nobody's spelling, and is
        served anyway because production logged a client probing it and then giving up
        rather than trying either of the others. A client that finds none of them
        concludes this server has no authorization to discover, which is the opposite of
        true.
        """
        for path in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
            "/mcp/.well-known/oauth-protected-resource",
        ):
            with self.subTest(path=path):
                with urllib.request.urlopen(self.base_url + path, timeout=10) as response:
                    self.assertEqual(200, response.status)
                    self.assertEqual(
                        self.base_url + "/mcp", json.loads(response.read())["resource"]
                    )
        for path in (
            "/.well-known/oauth-authorization-server",
            "/.well-known/oauth-authorization-server/mcp",
            "/mcp/.well-known/oauth-authorization-server",
        ):
            with self.subTest(path=path):
                with urllib.request.urlopen(self.base_url + path, timeout=10) as response:
                    self.assertEqual(200, response.status)
                    self.assertEqual(
                        self.base_url, json.loads(response.read())["issuer"]
                    )

    def test_the_challenge_carries_no_error_code_when_no_token_was_presented(self):
        """RFC 6750 keeps `error` for a token that was sent and rejected.

        A client that sent nothing is told authentication is needed, not that its
        credential failed -- naming a failure that did not happen is what would send it
        looking for a bad token it never had.
        """
        _, headers, _ = self.post_mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, token=None
        )
        self.assertNotIn("error=", self._challenge(headers))

    def test_an_authenticated_response_carries_no_challenge(self):
        self.seed_owner(TOKEN_A, plan=publishable_plan())
        _, headers, _ = self.post_mcp({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertNotIn("WWW-Authenticate", headers)

    def test_only_the_mcp_path_challenges(self):
        """Only ``/mcp`` is a protected resource in RFC 9728's sense.

        The challenge is what tells a client where to authenticate, so a path that is
        not the protected resource must not carry one -- a retired path least of all,
        where it would invite a client to authenticate for something that no longer
        answers.
        """
        for path in ("/nope", "/v1/coach/session"):
            with self.subTest(path=path):
                request = urllib.request.Request(
                    self.base_url + path, data=b"{}", method="POST"
                )
                request.add_header("Content-Type", "application/json")
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(request, timeout=10)
                with caught.exception as exc:
                    self.assertEqual(404, exc.code)
                    self.assertNotIn("WWW-Authenticate", dict(exc.headers))

    def test_a_get_is_refused_because_this_server_opens_no_stream(self):
        status, payload = self.call("GET", "/mcp", token=TOKEN_A)
        self.assertEqual(405, status)
        self.assertEqual("method_not_allowed", payload["error"])

    def test_a_get_without_a_token_names_the_setup_guide(self):
        """The address pasted into a browser or a fetch tool says where setup starts.

        Still a 405 -- an MCP client opening a stream reads only the status -- and still
        no challenge, since nothing here asked to be authenticated.
        """
        request = urllib.request.Request(self.base_url + "/mcp", method="GET")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=10)
        with caught.exception as exc:
            self.assertEqual(405, exc.code)
            self.assertNotIn("WWW-Authenticate", dict(exc.headers))
            payload = json.loads(exc.read())
        self.assertEqual("method_not_allowed", payload["error"])
        self.assertEqual("https://paceandstaystrong.com/#setup", payload["setup_guide"])
        self.assertEqual("https://paceandstaystrong.com/llms.txt", payload["llms_txt"])

    def test_another_wrong_method_carries_no_setup_pointer(self):
        request = urllib.request.Request(self.base_url + "/healthz", data=b"{}", method="POST")
        request.add_header("Content-Type", "application/json")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=10)
        with caught.exception as exc:
            self.assertEqual(405, exc.code)
            payload = json.loads(exc.read())
        self.assertEqual({"status": "blocked", "error": "method_not_allowed"}, payload)

    def test_the_root_says_what_this_is_and_where_setup_starts(self):
        """A GET on the root is anonymous, owner-free and reaches no provider."""
        with urllib.request.urlopen(self.base_url + "/", timeout=10) as response:
            self.assertEqual(200, response.status)
            payload = json.loads(response.read())
        self.assertEqual("Long Run Hybrid Coach", payload["name"])
        self.assertEqual(f"{self.base_url}/mcp", payload["mcp_endpoint"])
        self.assertEqual("https://paceandstaystrong.com/#setup", payload["setup_guide"])
        self.assertEqual(
            "https://paceandstaystrong.com/zh/#setup", payload["setup_guide_zh_hant"]
        )
        self.assertIn("Intervals.icu", payload["about"])
        self.assertFalse((self.state_root / "owners").exists())


# --------------------------------------------------------------------------------------
# Protocol
# --------------------------------------------------------------------------------------


class McpProtocolTests(McpTestCase):
    def setUp(self):
        super().setUp()
        self.owner_id = self.seed_owner(TOKEN_A, plan=publishable_plan())

    def test_initialize_carries_the_sequencing_without_being_asked(self):
        """The one layer a host can put in front of its model with nobody choosing it.

        Prompts are user-controlled by specification, so serving one is not delivering
        it. A client driving these operations without knowing that exactly one
        confirmation stands before a write can reach an athlete's calendar the product
        never meant it to, which is why the sequencing rides the field the specification
        defines for text a host may add to a system prompt rather than only the field a
        user has to pick.
        """
        result = self.rpc(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "test-client", "version": "0"},
            },
        )["result"]

        # The file itself, not a summary of it: two copies of this text would drift, and
        # the release binds the digest of exactly one of them.
        self.assertEqual(orchestration.instructions(), result["instructions"])
        # The coaching layer stays out. `instructions` is defined as how to use the
        # server, and a host that appends it to a system prompt has not agreed to carry
        # a training reference there.
        self.assertNotIn("Hybrid running and strength judgment", result["instructions"])

    def test_initialize_answers_with_the_supported_version_and_what_it_serves(self):
        response = self.rpc(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "test-client", "version": "0"},
            },
        )

        self.assertEqual("2.0", response["jsonrpc"])
        self.assertEqual(1, response["id"])
        result = response["result"]
        self.assertEqual(PROTOCOL_VERSION, result["protocolVersion"])
        # Tools, and the prompts that say how to sequence them (issue #125). Nothing
        # else: resources, sampling and logging would each be a second way to the same
        # state, and a capability advertised is a capability a client will call. The SDK
        # states each one's `listChanged` rather than leaving it to the specification's
        # default, which is the same claim written out; what matters to this assertion is
        # the *set*, and that nothing joined it.
        self.assertEqual({"experimental", "prompts", "tools"}, set(result["capabilities"]))
        self.assertEqual({"listChanged": False}, result["capabilities"]["tools"])
        self.assertEqual({"listChanged": False}, result["capabilities"]["prompts"])
        self.assertEqual({}, result["capabilities"]["experimental"])
        self.assertEqual("garmin-coach-loop", result["serverInfo"]["name"])
        # The identifier stays what connected clients already key on; the published
        # brand travels in `title`, the display field 2025-06-18 added for exactly this
        # (issue #376). Pinned to the same string the listings and the website use.
        self.assertEqual("Long Run Hybrid Coach", result["serverInfo"]["title"])
        # Pinned, not merely truthy: this is the version a person quotes when saying
        # what is live, so a client and /readyz must state the same one.
        self.assertEqual(PRODUCT_VERSION, result["serverInfo"]["version"])

    def _initialize(self, requested: str) -> dict[str, Any]:
        return self.rpc(
            "initialize",
            {
                "protocolVersion": requested,
                "capabilities": {},
                "clientInfo": {"name": "test-client", "version": "0"},
            },
        )["result"]

    def test_every_handshake_revision_the_sdk_serves_is_agreed_to_as_asked(self):
        """A revision this server speaks is answered with itself, not counter-offered.

        This is one of the two behaviours the SDK migration changed, and it changed
        towards the specification: the hand-written transport answered 2024-11-05 and
        2025-03-26 with 2025-06-18, because it did not implement them. The SDK does, so
        agreeing is now the truthful answer -- and a client that asked for an older
        revision no longer has to decide whether it can live with a newer one.
        """
        for requested in HANDSHAKE_PROTOCOL_VERSIONS:
            with self.subTest(requested=requested):
                self.assertEqual(requested, self._initialize(requested)["protocolVersion"])

    def test_a_revision_the_handshake_cannot_reach_is_counter_offered_the_newest_one(self):
        """Including 2026-07-28, which is a real revision but not a handshake one.

        A client that asks for it here has already failed to use the era it belongs to,
        so the answer is the newest revision this handshake does reach. It is a real
        offer either way: the client disconnects if it cannot live with it, which is the
        protocol's own resolution.
        """
        for requested in ("2026-07-28", UNSERVED_VERSION):
            with self.subTest(requested=requested):
                self.assertEqual(
                    LATEST_HANDSHAKE_VERSION, self._initialize(requested)["protocolVersion"]
                )

    def test_a_notification_is_accepted_with_no_body(self):
        status, _, body = self.post_mcp(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
        self.assertEqual(202, status)
        self.assertEqual(b"", body)

    def test_no_session_id_is_issued(self):
        _, headers, _ = self.post_mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        )
        self.assertNotIn("Mcp-Session-Id", headers)

    def test_ping_is_answered_so_the_connection_does_not_read_as_dead(self):
        self.assertEqual({}, self.rpc("ping")["result"])

    def test_an_unknown_method_is_a_json_rpc_error(self):
        response = self.rpc("resources/list")
        self.assertEqual(METHOD_NOT_FOUND, response["error"]["code"])
        self.assertNotIn("result", response)

    def test_a_body_that_is_not_json_is_a_parse_error(self):
        status, _, body = self.post_mcp(raw=b"{not json")
        self.assertEqual(400, status)
        self.assertEqual(PARSE_ERROR, json.loads(body)["error"]["code"])

    def test_an_empty_body_is_a_parse_error_rather_than_a_silent_success(self):
        status, _, body = self.post_mcp(raw=b"")
        self.assertEqual(400, status)
        self.assertEqual(PARSE_ERROR, json.loads(body)["error"]["code"])

    def test_a_batch_is_refused_rather_than_partly_answered(self):
        """Batching left the protocol in 2025-06-18, and nothing here answers one.

        The code moved from `INVALID_REQUEST` to `INVALID_PARAMS` when the SDK took the
        wire over -- it reads a batch as a body that is not one of the four JSON-RPC
        shapes. The answer a client acts on is the same: a `400`, and not one element
        answered while the rest are dropped.
        """
        status, _, body = self.post_mcp(
            [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}]
        )
        self.assertEqual(400, status)
        self.assertEqual(INVALID_PARAMS, json.loads(body)["error"]["code"])
        self.assertNotIn("result", json.loads(body))

    def test_a_message_that_is_not_json_rpc_is_refused(self):
        status, _, body = self.post_mcp({"method": "tools/list", "id": 1})
        self.assertEqual(400, status)
        self.assertIn(json.loads(body)["error"]["code"], (INVALID_REQUEST, INVALID_PARAMS))
        self.assertNotIn("result", json.loads(body))


class McpTransportHeaderTests(McpTestCase):
    """The two headers MCP asks a streamable-HTTP server to check before anything else."""

    def setUp(self):
        super().setUp()
        self.seed_owner(TOKEN_A, plan=publishable_plan())

    def list_tools(self, **kwargs) -> tuple[int, dict[str, str], bytes]:
        return self.post_mcp({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, **kwargs)

    def start_session(self, **kwargs) -> tuple[int, dict[str, str], bytes]:
        """A message that does reach the provider when it is served, so a refusal shows."""
        return self.post_mcp(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "startCoachSession", "arguments": {}},
            },
            **kwargs,
        )

    # -- Origin -----------------------------------------------------------------------

    def test_a_client_that_sends_no_origin_is_the_normal_case_and_passes(self):
        # Every server-side MCP client -- which is every client this product is actually
        # reached from -- sends none, so refusing an absent header would refuse them all.
        self.assertEqual(200, self.list_tools()[0])

    def test_the_origin_this_request_arrived_on_passes(self):
        self.assertEqual(200, self.list_tools(headers={"Origin": self.base_url})[0])

    def test_the_forwarded_origin_passes_where_that_is_what_the_browser_reached(self):
        status, _, _ = self.list_tools(
            headers={
                "Origin": "https://coach.example",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "coach.example",
            },
            bearer=self.mcp_bearer(TOKEN_A, base_url="https://coach.example"),
        )
        self.assertEqual(200, status)

    def test_the_first_party_connector_host_passes(self):
        for origin in ("https://claude.ai", "HTTPS://Claude.AI"):
            with self.subTest(origin=origin):
                self.assertEqual(200, self.list_tools(headers={"Origin": origin})[0])

    def test_a_foreign_origin_is_refused_before_any_owner_or_provider_is_reached(self):
        status, headers, body = self.start_session(headers={"Origin": "https://evil.example"})

        self.assertEqual(403, status)
        self.assertEqual({"status": "blocked", "error": "forbidden_origin"}, json.loads(body))
        # Not a 401: this is not a client that needs to authorize, and pointing it at the
        # metadata would be inviting it to try.
        self.assertNotIn("WWW-Authenticate", headers)
        self.assertEqual([], self.fake.calls)

    def test_an_origin_that_merely_looks_like_an_allowed_one_is_refused(self):
        # DNS rebinding is the whole reason this check exists, and a suffix or substring
        # test would hand it exactly the domain it needs.
        for origin in (
            "https://claude.ai.evil.example",
            "https://evil.example?x=https://claude.ai",
            "http://claude.ai",
            "https://claude.ai:8443",
            "null",
            "",
        ):
            with self.subTest(origin=origin):
                status, _, body = self.list_tools(headers={"Origin": origin})
                self.assertEqual(403, status)
                self.assertEqual(
                    {"status": "blocked", "error": "forbidden_origin"}, json.loads(body)
                )

    def test_an_operator_may_name_further_origins_and_they_are_the_only_extras(self):
        self.gateway.config = replace(
            self.config, allowed_mcp_origins=("https://studio.example",)
        )
        self.assertEqual(200, self.list_tools(headers={"Origin": "https://studio.example"})[0])
        self.assertEqual(403, self.list_tools(headers={"Origin": "https://other.example"})[0])

    # -- MCP-Protocol-Version ---------------------------------------------------------

    def test_a_request_without_the_version_header_is_accepted(self):
        # 2025-06-18 says an absent header means 2025-03-26 rather than a refusal.
        self.assertEqual(200, self.list_tools()[0])
        self.assertEqual([], self._protocol_events())

    def test_the_revisions_this_server_speaks_over_http_are_accepted(self):
        for version in mcp_sdk_transport.HTTP_PROTOCOL_VERSIONS:
            with self.subTest(version=version):
                # A 2026-07-28 request is a different message, not the same one with a
                # different header on it: its `params._meta` carries the protocol version
                # and the client's capabilities, and the routing headers have to agree
                # with the body. `tests/test_mcp_sdk_transport.py` exercises that era in
                # full; here it is one member of the accepted set like any other.
                modern = version in MODERN_PROTOCOL_VERSIONS
                message: dict[str, Any] = {
                    "jsonrpc": "2.0", "id": 1, "method": "tools/list"
                }
                headers = {"MCP-Protocol-Version": version}
                if modern:
                    message["params"] = {
                        "_meta": {
                            "io.modelcontextprotocol/protocolVersion": version,
                            "io.modelcontextprotocol/clientCapabilities": {},
                        }
                    }
                    headers["Mcp-Method"] = "tools/list"
                status, _, _ = self.post_mcp(message, headers=headers)
                self.assertEqual(200, status)
                self.assertEqual([], self._protocol_events())
        # Both eras, from one endpoint, which is what the migration was for. 2026-07-28
        # used to be this class's example of a revision that gets refused; it is now one
        # a client reaches the coach with (issue #352).
        self.assertIn("2025-03-26", mcp_sdk_transport.HTTP_PROTOCOL_VERSIONS)
        self.assertIn(PROTOCOL_VERSION, mcp_sdk_transport.HTTP_PROTOCOL_VERSIONS)
        self.assertIn("2026-07-28", mcp_sdk_transport.HTTP_PROTOCOL_VERSIONS)

    def test_the_accepted_set_is_the_sdk_registry_rather_than_a_local_list(self):
        """The refusal this class tests must never again outlive the protocol.

        Every 2026-07-28 connection that fell back to 2025 did so because a tuple in this
        repository had not been edited. Reading the SDK's own registry is what stops the
        next revision needing an edit here at all, so this holds that the set *is* that
        registry rather than a copy that happens to match today.
        """
        self.assertEqual(
            (*HANDSHAKE_PROTOCOL_VERSIONS, *MODERN_PROTOCOL_VERSIONS),
            mcp_sdk_transport.HTTP_PROTOCOL_VERSIONS,
        )

    def test_a_revision_this_server_does_not_implement_is_refused(self):
        for version in (UNSERVED_VERSION, "", "2025-06-18, 2025-03-26"):
            with self.subTest(version=version):
                status, _, body = self.start_session(
                    headers={"MCP-Protocol-Version": version}
                )
                self.assertEqual(400, status)
                self.assertEqual(
                    {
                        "status": "blocked",
                        "error": "unsupported_protocol_version",
                        "supported": list(mcp_sdk_transport.HTTP_PROTOCOL_VERSIONS),
                    },
                    json.loads(body),
                )
                self.assertEqual([], self.fake.calls)

    def test_the_refusal_names_the_revisions_a_client_could_retry_with(self):
        """A `400` saying only "not that one" leaves the client nothing to do next."""
        _, _, body = self.start_session(headers={"MCP-Protocol-Version": UNSERVED_VERSION})
        self.assertEqual(
            list(mcp_sdk_transport.HTTP_PROTOCOL_VERSIONS), json.loads(body)["supported"]
        )

    def test_an_unauthenticated_client_is_challenged_rather_than_refused_on_revision(self):
        """The challenge is the only thing that says where to authenticate.

        A client leading with its own preferred revision used to be answered `400`
        before its token was ever looked at, and a `400` carries no
        `WWW-Authenticate`. From that client's side the service is not protected, it
        is down -- and it has no way to find the authorization server. Identity is
        settled first so the answer is the challenge; the revision disagreement is
        still there, and is answered on the next attempt once the caller can be served.
        """
        status, headers, body = self.start_session(
            token=None, headers={"MCP-Protocol-Version": UNSERVED_VERSION}
        )
        self.assertEqual(401, status)
        self.assertIn("resource_metadata=", headers.get("WWW-Authenticate", ""))
        self.assertEqual("unauthorized", json.loads(body)["error"])
        self.assertEqual([], self.fake.calls)
        self.assertEqual([], self._protocol_events())

    def test_an_authenticated_client_still_gets_the_revision_refusal(self):
        """Reordering must not have turned the refusal off for callers it applies to."""
        status, _, body = self.start_session(
            headers={"MCP-Protocol-Version": UNSERVED_VERSION}
        )
        self.assertEqual(400, status)
        self.assertEqual("unsupported_protocol_version", json.loads(body)["error"])

    def _protocol_events(self) -> list[dict[str, Any]]:
        return [
            event for event in self.security_events()
            if event["event"] == security_log.MCP_PROTOCOL
        ]

    def _assert_unchanged_protocol_refusal(self, status: int, body: bytes) -> None:
        self.assertEqual(400, status)
        self.assertEqual(
            {
                "status": "blocked",
                "error": "unsupported_protocol_version",
                "supported": list(mcp_sdk_transport.HTTP_PROTOCOL_VERSIONS),
            },
            json.loads(body),
        )
        self.assertEqual([], self.fake.calls)

    def test_a_refused_revision_is_named_in_the_security_log_only(self):
        status, _, body = self.start_session(
            headers={"MCP-Protocol-Version": UNSERVED_VERSION}
        )
        self._assert_unchanged_protocol_refusal(status, body)
        self.assertEqual(
            [{"event": "mcp_protocol", "result": "refused",
              "reason": "unsupported_protocol_version", "origin": None,
              "client": None, "protocol_version": "invalid"}],
            self._protocol_events(),
        )
        self.assertNotIn(UNSERVED_VERSION, body.decode())

    def test_unusable_revision_headers_leave_only_a_fixed_classification(self):
        for raw, classification in (
            (TOKEN_A, "invalid"),
            ("https://provider.example/athlete/private?token=secret", "invalid"),
            ("private-header-content-" * 500, "invalid"),
            ("2026-02-30", "invalid"),
            ("2026-07-28\x01", "invalid"),
            (UNSERVED_VERSION + ", private-second-value", "duplicate"),
        ):
            with self.subTest(classification=classification, length=len(raw)):
                self.log_handler.records.clear()
                status, _, body = self.start_session(
                    headers={"MCP-Protocol-Version": raw}
                )
                self._assert_unchanged_protocol_refusal(status, body)
                events = self._protocol_events()
                self.assertEqual(1, len(events))
                self.assertEqual(classification, events[0]["protocol_version"])
                self.assertNotIn(raw, "\n".join(self.log_handler.records))
                self.assertNotIn(raw, body.decode())

    def test_duplicate_headers_are_diagnosed_without_changing_the_acceptance_rule(self):
        for versions, expected_status, expected_events in (
            ((UNSERVED_VERSION, "private-second-value"), 400, 1),
            ((UNSERVED_VERSION, UNSERVED_VERSION), 400, 1),
            ((PROTOCOL_VERSION, "private-second-value"), 200, 0),
        ):
            with self.subTest(versions=versions):
                self.log_handler.records.clear()
                message = json.dumps(
                    {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
                ).encode()
                connection = http.client.HTTPConnection(
                    *self.server.server_address, timeout=10
                )
                try:
                    connection.putrequest("POST", "/mcp")
                    connection.putheader("Authorization", "Bearer " + self.mcp_bearer(TOKEN_A))
                    connection.putheader("Content-Type", "application/json")
                    connection.putheader("Content-Length", str(len(message)))
                    for version in versions:
                        connection.putheader("MCP-Protocol-Version", version)
                    connection.endheaders(message)
                    response = connection.getresponse()
                    body = response.read()
                    self.assertEqual(expected_status, response.status)
                    if expected_status == 400:
                        self._assert_unchanged_protocol_refusal(response.status, body)
                finally:
                    connection.close()
                events = self._protocol_events()
                self.assertEqual(expected_events, len(events))
                if events:
                    self.assertEqual("duplicate", events[0]["protocol_version"])
                self.assertNotIn("private-second-value", "\n".join(self.log_handler.records))

    def test_a_logging_failure_cannot_replace_the_protocol_refusal(self):
        with mock.patch.object(security_log.LOGGER, "info", side_effect=OSError("log unavailable")):
            status, _, body = self.start_session(
                headers={"MCP-Protocol-Version": UNSERVED_VERSION}
            )
        self._assert_unchanged_protocol_refusal(status, body)

    def test_the_header_is_checked_separately_from_the_initialize_handshake(self):
        # Two checks, one connection: the handshake settles which revision is in use and
        # the header states it on every request after. 2025-03-26 passes both -- it is a
        # revision the SDK serves, and it is what the specification assumes of a client
        # that sends no header at all.
        result = self.rpc(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "test-client", "version": "0"},
            },
            headers={"MCP-Protocol-Version": "2025-03-26"},
        )["result"]
        self.assertEqual("2025-03-26", result["protocolVersion"])


# --------------------------------------------------------------------------------------
# Tools
# --------------------------------------------------------------------------------------


class McpToolTests(McpTestCase):
    def setUp(self):
        super().setUp()
        self.owner_id = self.seed_owner(TOKEN_A, plan=publishable_plan())
        self.state_dir = self.owner_dir(self.owner_id)

    def test_a_deletion_request_is_answerable_without_calling_anything(self):
        """Issue #417: the support URL has to be readable before any tool runs.

        This is the whole of the new contract that a client can check: the page an
        erasure is requested at reaches the model through `tools/list`, which every
        client delivers, rather than through the served instructions, which claude.ai
        discards and Claude Code truncates at 2 KB -- and the URL sits at byte 7,081 of
        a 7.6 KB prompt, well past that cut.

        The description that carries it also has to tell the model not to call the tool
        it is attached to. Measured, not assumed: with the URL merely appended to
        `exportOwnerData`'s description, a real Claude Code client called that tool on
        five runs out of five before answering -- handing an athlete who asked for a
        deletion their entire training history. With the refusal first, the same five
        runs called nothing.
        """
        catalogue = self.rpc("tools/list")["result"]["tools"]
        carrying = [
            tool for tool in catalogue
            if mcp_transport.SUPPORT_DATA_REQUEST_URL in tool["description"]
        ]

        self.assertEqual(
            ["exportOwnerData"],
            [tool["name"] for tool in carrying],
            "exactly one tool description carries the page, or the model has to choose",
        )
        described = carrying[0]["description"]
        # The prohibition leads: a client that shows only the opening of a description,
        # and a model that stops reading at the first sentence, both still get it.
        self.assertTrue(
            described.startswith("Asked to delete"),
            f"the refusal must lead the description, not trail it: {described[:80]!r}",
        )
        self.assertIn("Call nothing", described)
        self.assertIn(mcp_transport.SUPPORT_DATA_REQUEST_URL_ZH, described)
        # And nothing in the catalogue offers the erasure itself.
        for tool in catalogue:
            with self.subTest(tool=tool["name"]):
                self.assertNotIn("deletion", tool["annotations"]["title"].lower())
                self.assertFalse(tool["annotations"].get("destructiveHint") and "erase" in
                                 tool["annotations"]["title"].lower())

    def test_a_retired_name_can_never_shadow_a_tool_this_server_serves(self):
        """The retired check runs before the catalogue lookup, so an overlap is silent.

        A future tool reusing either name would be refused forever, and every test of it
        would read as a deliberate refusal rather than as the bug it is.
        """
        self.assertEqual(
            set(),
            set(mcp_transport.RETIRED_TOOLS) & set(mcp_transport.TOOLS_BY_NAME),
        )

    def test_declared_scope_reaches_one_cycle_and_week_confirmation_over_mcp(self):
        catalogue = self.rpc("tools/list")["result"]["tools"]
        shape = next(tool for tool in catalogue if tool["name"] == "prepareCoachDecision")[
            "inputSchema"]["properties"]["change_request"]
        self.assertIn("decision_scope", shape["required"])
        self.assertEqual(["week", "cycle"], shape["properties"]["decision_scope"]["enum"])
        session = self.tool_payload(self.tool_result("startCoachSession", {}))
        request = {**WEEKLY_CHANGE, "decision_scope": "cycle",
                   "cycle": {"primary_adaptation": "aerobic_base"}}
        shared = {
            "plan_id": session["plan_state"]["plan_id"],
            "plan_version": session["plan_state"]["plan_version"],
            "change_request": request,
        }
        result = self.tool_result("prepareCoachDecision", {
            **shared, "context": {"context_id": session["context"]["context_id"]},
        })
        self.assertFalse(result.get("isError"), result)
        prepared = self.tool_payload(result)
        self.assertEqual("cycle", prepared["preview"]["decision_scope"])
        result = self.tool_result("applyCoachDecision", {
            "proposal": prepared["proposal"], "confirmed": True,
        })
        self.assertFalse(result.get("isError"), result)
        after = read_current_plan(self.state_dir)["current_plan"]
        self.assertEqual(2, after["version"])
        self.assertEqual("aerobic_base", after["cycle"]["primary_adaptation"])

    def test_the_catalogue_is_the_whole_coaching_surface_and_nothing_else(self):
        tools = self.rpc("tools/list")["result"]["tools"]

        self.assertEqual(23, len(tools))
        self.assertEqual(
            {
                "startCoachSession",
                "confirmActivityMatch",
                "confirmSessionNotTrained",
                "readCoachEvidence",
                "getCoachState",
                "inspectIntervalsPermissions",
                "recordAthleteProfile",
                "recordAthleteAvailability",
                "recordLongTermGoal",
                "recordAthleteNote",
                "recordStrengthExecution",
                "recordBodyMeasurement",
                "recordActivitySummary",
                "retractAthleteRecord",
                "importAthleteHistory",
                "confirmPrescribedStrength",
                "prepareCoachDecision",
                "applyCoachDecision",
                "prepareWorkoutDelivery",
                "applyWorkoutDelivery",
                "clearDeliveryAttempt",
                "exportOwnerData",
                "connectWatch",
            },
            {tool["name"] for tool in tools},
        )
        for tool in tools:
            with self.subTest(tool=tool["name"]):
                self.assertTrue(tool["description"].strip())
                self.assertEqual("object", tool["inputSchema"]["type"])

    def test_the_retired_delivery_and_withdrawal_tool_names_are_gone(self):
        """The converged pair replaces three names outright; none is a live alias."""
        names = {tool.name for tool in TOOLS}
        for retired in (
            "publishWorkoutDelivery",
            "prepareDeliveryWithdrawal",
            "applyDeliveryWithdrawal",
        ):
            with self.subTest(tool=retired):
                self.assertNotIn(retired, names)

    def test_every_coaching_act_the_gateway_serves_has_a_tool(self):
        """AGENTS.md invariant 10, now that MCP is the only entry.

        Derived from `CoachGateway.route_kinds` rather than from `ROUTES`. The route
        table names HTTP paths -- health, OAuth, discovery, `/mcp` itself -- none of
        which is a coaching act, and with the retired `/v1/coach/*` paths gone it names
        no coaching act at all. What has to stay in step is the dispatch table and the
        catalogue, in both directions: a kind with no tool is a capability no entry can
        reach, and a tool naming no kind is a call that would raise.
        """
        self.assertEqual(set(CoachGateway.route_kinds()), {tool.kind for tool in TOOLS})

    def test_starting_a_session_returns_the_payload_the_session_route_returns(self):
        result = self.tool_result("startCoachSession", {})

        self.assertNotEqual(True, result.get("isError"))
        payload = self.tool_payload(result)
        self.assertEqual("passed", payload["status"])
        self.assertEqual("fixture-plan-001", payload["plan_state"]["plan_id"])
        self.assertEqual(1, payload["plan_state"]["plan_version"])
        self.assertEqual("intervals_accepted", payload["delivery"]["max_delivery_state"])
        # The provider was read with this request's own bearer token, against athlete 0.
        self.assertTrue(self.fake.calls)
        self.assertTrue(all("/athlete/0/" in url for _, url in self.fake.calls))

    def test_athlete_can_confirm_a_probable_pair_through_mcp(self):
        self.fake.activities = [{
            "id": "probable-run", "type": "Run",
            "start_date_local": "2026-08-13T06:00:00", "moving_time": 2700,
            "distance": 7000, "average_speed": 7000 / 2700,
        }, {
            "id": "other-run", "type": "Run",
            "start_date_local": "2026-08-13T07:00:00", "moving_time": 600,
            "distance": 1600, "average_speed": 1600 / 600,
        }]
        context = self.tool_payload(self.tool_result("startCoachSession"))
        pair = context["reconciliation"]["ambiguous"][0]
        result = self.tool_result("confirmActivityMatch", {
            "session_id": pair["session_id"], "activity_id": pair["activity_id"], "confirmed": True,
        })
        self.assertNotEqual(True, result.get("isError"), result)
        payload = self.tool_payload(result)
        self.assertEqual("completed", payload["match_status"])
        self.assertEqual(2, payload["plan_version"])
        self.assertEqual("confirmed", payload["resolution"])

    def test_training_read_and_assessment_save_use_one_write_classified_tool(self):
        self.fake.activities = [{
            "id": "short-training-run", "type": "Run",
            "start_date_local": "2026-08-13T06:00:00", "moving_time": 900,
            "distance": 2000, "average_speed": 2000 / 900,
        }]
        self.assertTrue(TOOLS_BY_NAME["getCoachState"].annotations["readOnlyHint"])
        self.assertTrue(TOOLS_BY_NAME["prepareCoachDecision"].annotations["readOnlyHint"])
        self.assertFalse(TOOLS_BY_NAME["applyCoachDecision"].annotations["readOnlyHint"])

        read = self.tool_payload(self.tool_result("getCoachState", {"read": ["today"]}))
        self.assertEqual([], read["reconciliation"]["ambiguous"])
        preview = self.tool_payload(self.tool_result("prepareCoachDecision", {
            "plan_id": read["plan_state"]["plan_id"],
            "plan_version": read["plan_state"]["plan_version"],
            "context": {"context_id": read["context"]["context_id"]},
            "change_request": {
                "decision_scope": "week",
                "session_assessments": [{
                    "session_id": "run-quality-01", "date": "2026-08-13", "outcome": "unknown",
                    "basis": "Recorded 15 minutes; the evidence does not identify which repetitions were done.",
                }],
            },
        }))
        self.assertFalse(preview["confirmation_required"])
        saved = self.tool_payload(self.tool_result("applyCoachDecision", {"proposal": preview["proposal"]}))
        self.assertEqual(read["plan_state"]["plan_version"], saved["plan_version"])
        self.assertEqual(15, saved["session_assessments"][0]["observed_day_sport_minutes"])

    def test_starting_a_session_carries_client_uploaded_recovery_evidence(self):
        result = self.tool_result(
            "startCoachSession", {"recovery_signals": recovery_signals_upload()}
        )

        self.assertNotEqual(True, result.get("isError"), result)
        group = self.tool_payload(result)["context"]["recovery_signals"]
        self.assertEqual(
            "client-uploaded:personal-os:recovery_daily+daily_metrics", group["source"]
        )
        self.assertEqual("2026-08-13", group["days"][0]["date"])

    def test_the_training_judgment_arrives_through_the_tool_call_itself(self):
        """The delivery half of issue #82's boundary, checked where a client reads it.

        `prompts/get` serves this same text, but serving is not delivery: a client
        decides whether to fetch a prompt, and the ones in use either drop it or hide it
        behind a command nobody types. A tool result is the one thing every coaching turn
        already reads, and the schema says so in the tool's own description.
        """
        payload = self.tool_payload(self.tool_result("startCoachSession"))

        self.assertEqual(orchestration.training_judgment(), payload["coaching_guidance"])
        self.assertIn(
            "coaching_guidance", TOOLS_BY_NAME["startCoachSession"].description
        )

    def test_a_plan_change_is_authored_from_the_context_id_alone(self):
        """A result-capped client cannot echo the CoachContext (issue #355); the id is
        enough at preview, and the proposal is enough at confirmation."""
        session = self.tool_payload(
            self.tool_result("startCoachSession", {})
        )
        shared = {
            "plan_id": session["plan_state"]["plan_id"],
            "plan_version": session["plan_state"]["plan_version"],
            "change_request": WEEKLY_CHANGE,
        }

        prepared_result = self.tool_result(
            "prepareCoachDecision",
            {**shared, "context": {"context_id": session["context"]["context_id"]}},
        )
        self.assertFalse(prepared_result.get("isError"), prepared_result)
        prepared = self.tool_payload(prepared_result)
        applied_result = self.tool_result(
            "applyCoachDecision",
            {"proposal": prepared["proposal"], "confirmed": True},
        )

        self.assertFalse(applied_result.get("isError"), applied_result)
        applied = self.tool_payload(applied_result)
        self.assertEqual(prepared["resulting_version"], applied["plan_version"])
        self.assertEqual(2, read_current_plan(self.state_dir)["current_version"])

    def test_a_tool_with_no_arguments_still_reaches_its_route(self):
        self.fake.sport_settings = []
        payload = self.tool_payload(self.tool_result("inspectIntervalsPermissions"))
        self.assertEqual("passed", payload["status"])
        self.assertEqual("readable", payload["settings_read"])

    def test_get_coach_state_answers_from_the_store_alone(self):
        payload = self.tool_payload(self.tool_result("getCoachState"))

        self.assertEqual("passed", payload["status"])
        self.assertEqual("fixture-plan-001", payload["plan_id"])
        self.assertEqual(1, payload["plan_version"])
        self.assertIsNone(payload["pending_delivery_attempt_id"])
        # Through this transport too: no provider request, whatever `test_gateway`
        # proves directly against the store's bytes.
        self.assertEqual([], self.fake.calls)

    def test_the_two_conversational_writers_echo_what_they_stored(self):
        """The direct-write contract over this transport: written, then read back.

        The echo is the whole correction mechanism -- no confirmation is asked for, so
        what comes back has to be the stored record rather than a restatement of the
        arguments, which would agree with a call that stored something else.
        """
        measurement = self.tool_payload(
            self.tool_result("recordBodyMeasurement", {"weight_kg": 72.5})
        )
        summary = self.tool_payload(
            self.tool_result(
                "recordActivitySummary", {"sport": "running", "duration_minutes": 40}
            )
        )

        self.assertEqual("passed", measurement["status"])
        self.assertEqual("passed", summary["status"])
        stored = athlete_evidence.load_evidence(self.state_dir)
        # The echo is the stored record through the model-facing projection: identical
        # except the store's own provenance -- its content hashes and the instant it
        # wrote the row -- which the model never sends back.
        self.assertEqual(
            {
                k: v
                for k, v in stored["body_measurements"][0].items()
                if k not in ("measurement_id", "recorded_at")
            },
            measurement["measurement"],
        )
        self.assertEqual(
            {
                k: v
                for k, v in stored["reported_activities"][0].items()
                if k not in ("summary_id", "dedup_keys", "recorded_at")
            },
            summary["activity"],
        )
        # Neither reached the provider: an athlete's own account of a session is not a
        # row on their Intervals calendar.
        self.assertEqual([], self.fake.calls)

    def test_restating_either_one_corrects_it_rather_than_adding_a_second(self):
        self.tool_payload(self.tool_result("recordBodyMeasurement", {"weight_kg": 72.5}))
        corrected = self.tool_payload(
            self.tool_result("recordBodyMeasurement", {"weight_kg": 72.3})
        )
        self.tool_payload(
            self.tool_result(
                "recordActivitySummary", {"sport": "running", "duration_minutes": 40}
            )
        )
        restated = self.tool_payload(
            self.tool_result(
                "recordActivitySummary", {"sport": "running", "duration_minutes": 45}
            )
        )

        self.assertEqual(1, corrected["measurement_count"])
        self.assertEqual(72.5, corrected["replaced"]["weight_kg"])
        self.assertEqual(1, restated["activity_count"])
        self.assertIn("combined summary", restated["replaced_note"])

    def test_a_retraction_over_mcp_removes_what_a_record_call_stored(self):
        """The other kind of statement, over one shared tool: removes rather than replaces."""
        self.tool_payload(
            self.tool_result(
                "recordStrengthExecution",
                {"exercise": "bench press", "sets": [{"weight_kg": 65, "reps": 4}]},
            )
        )
        self.tool_payload(self.tool_result("recordBodyMeasurement", {"weight_kg": 72.5}))
        self.tool_payload(
            self.tool_result(
                "recordActivitySummary", {"sport": "running", "duration_minutes": 40}
            )
        )

        strength = self.tool_payload(
            self.tool_result(
                "retractAthleteRecord",
                {"kind": "strength_execution", "exercise": "bench press"},
            )
        )
        measurement = self.tool_payload(
            self.tool_result("retractAthleteRecord", {"kind": "body_measurement"})
        )
        summary = self.tool_payload(
            self.tool_result(
                "retractAthleteRecord", {"kind": "activity_summary", "sport": "running"}
            )
        )

        for payload in (strength, measurement, summary):
            self.assertEqual("passed", payload["status"])
            self.assertTrue(payload["retracted"])
            self.assertIsNotNone(payload["removed"])
            self.assertEqual(0, payload["record_count"])
        self.assertIsNone(measurement["on_record_that_day"])
        stored = athlete_evidence.load_evidence(self.state_dir)
        self.assertEqual([], stored["strength_reports"])
        self.assertEqual([], stored["body_measurements"])
        self.assertEqual([], stored["reported_activities"])

    def test_a_spoken_session_beside_an_imported_one_retracts_by_naming_a_null_start(self):
        """Issue #461 over the wire: omitted, null and a string are three different asks.

        A spoken summary has no start time, so once an upload holds a swim on the same
        day the only name it has is the `null` the input schema already declares.
        """
        self.tool_payload(
            self.tool_result(
                "importAthleteHistory",
                {
                    "format": "records",
                    "records": [
                        {
                            "date": "2026-08-11",
                            "sport": "swimming",
                            "duration_minutes": 40,
                            "distance_km": 1.2,
                            "started_at": "2026-08-11 07:00:00",
                        }
                    ],
                },
            )
        )
        self.tool_payload(
            self.tool_result(
                "recordActivitySummary",
                {"sport": "swimming", "duration_minutes": 20, "date": "2026-08-11"},
            )
        )
        key = {"kind": "activity_summary", "sport": "swimming", "date": "2026-08-11"}

        omitted = self.tool_payload(self.tool_result("retractAthleteRecord", key))
        self.assertFalse(omitted["retracted"], omitted)
        self.assertEqual(
            [None, "2026-08-11 07:00:00"],
            sorted((c["started_at"] for c in omitted["candidates"]), key=lambda v: v or ""),
        )
        self.assertEqual(2, omitted["record_count"])

        cleared = self.tool_payload(
            self.tool_result("retractAthleteRecord", {**key, "started_at": None})
        )
        self.assertTrue(cleared["retracted"], cleared)
        self.assertEqual(20, cleared["removed"]["duration_minutes"])
        self.assertEqual(1, cleared["record_count"])

        imported = self.tool_payload(
            self.tool_result(
                "retractAthleteRecord", {**key, "started_at": "2026-08-11 07:00:00"}
            )
        )
        self.assertTrue(imported["retracted"], imported)
        self.assertEqual(40, imported["removed"]["duration_minutes"])
        self.assertEqual(0, imported["record_count"])

    def test_an_athlete_note_is_stored_and_echoed_verbatim(self):
        """Issue #188: the athlete's sentence, over the transport, unread by anything."""
        payload = self.tool_payload(
            self.tool_result("recordAthleteNote", {"statement": "這幾天覺得很累"})
        )

        self.assertEqual("passed", payload["status"])
        self.assertIs(False, payload["idempotent_replay"])
        stored = athlete_evidence.load_evidence(self.state_dir)
        # Verbatim through the projection: the sentence, the day, its id -- only the
        # store's own provenance (its write instant and source) stays behind.
        self.assertEqual(
            {
                k: v
                for k, v in stored["athlete_notes"][0].items()
                if k not in ("recorded_at", "source")
            },
            payload["note"],
        )
        self.assertEqual("這幾天覺得很累", payload["note"]["statement"])
        self.assertNotIn("unfit_today", payload["note"])
        # No calendar row: this is a fact about the athlete, not about their week.
        self.assertEqual([], self.fake.calls)

    def test_an_athlete_note_retracts_through_the_one_retraction_tool(self):
        """The mechanism issue #188 asked to be covered, not a second retraction route."""
        recorded = self.tool_payload(self.tool_result("recordAthleteNote", {"statement": "很累"}))

        payload = self.tool_payload(
            self.tool_result(
                "retractAthleteRecord",
                {"kind": "athlete_note", "note_id": recorded["note"]["note_id"]},
            )
        )

        self.assertEqual("passed", payload["status"])
        self.assertTrue(payload["retracted"])
        self.assertEqual("很累", payload["removed"]["statement"])
        self.assertEqual(0, payload["record_count"])
        # Keyed by its id, so there is no "that day" for the response to report.
        self.assertIsNone(payload["on_record_that_day"])
        self.assertEqual([], payload["candidates"])
        self.assertEqual(
            [], athlete_evidence.load_evidence(self.state_dir)["athlete_notes"]
        )

    def test_the_three_record_tools_no_longer_carry_a_retract_property(self):
        """Retraction moved wholly to retractAthleteRecord; the record tools stay additive."""
        for name in ("recordStrengthExecution", "recordBodyMeasurement", "recordActivitySummary"):
            with self.subTest(tool=name):
                self.assertNotIn(
                    "retract", TOOLS_BY_NAME[name].input_schema.get("properties", {})
                )

    def test_omitted_arguments_are_read_as_an_empty_object(self):
        response = self.rpc("tools/call", {"name": "startCoachSession"})
        self.assertEqual("passed", self.tool_payload(response["result"])["status"])

    def test_a_refused_call_is_a_tool_error_the_model_can_read(self):
        result = self.tool_result(
            "startCoachSession", {"timezone": "Nowhere/Nothing"}
        )

        self.assertTrue(result["isError"])
        payload = self.tool_payload(result)
        self.assertEqual("blocked", payload["status"])
        self.assertEqual("invalid_request", payload["error"])
        self.assertEqual([], self.fake.calls)

    def test_a_state_conflict_is_reported_as_the_gateway_reports_it(self):
        result = self.tool_result(
            "prepareWorkoutDelivery",
            {"plan_id": "some-other-plan", "plan_version": 1, "session_ids": ["run-long-01"]},
        )

        self.assertTrue(result["isError"])
        payload = self.tool_payload(result)
        self.assertEqual("plan_mismatch", payload["error"])
        self.assertEqual("fixture-plan-001", payload["current_plan_id"])

    def test_a_tool_error_body_carries_no_credential_or_path_material(self):
        texts = [
            json.dumps(self.tool_result("startCoachSession", {"timezone": "Nope/Nope"})),
            json.dumps(self.tool_result("clearDeliveryAttempt", {"attempt_id": "x"})),
            json.dumps(self.tool_result("prepareCoachDecision", {})),
        ]
        joined = "\n".join(texts)
        for secret in (TOKEN_A, CLIENT_SECRET_VALUE, HMAC_KEY.decode("ascii")):
            self.assertNotIn(secret, joined)
        self.assertNotIn(str(self.state_root), joined)
        self.assertNotIn(self.owner_id, joined)

    def test_an_unknown_tool_name_is_a_protocol_error_not_a_tool_result(self):
        response = self.rpc("tools/call", {"name": "deleteEverything", "arguments": {}})
        self.assertEqual(INVALID_PARAMS, response["error"]["code"])
        self.assertNotIn("result", response)

    def test_arguments_that_are_not_an_object_are_refused_before_any_route(self):
        response = self.rpc("tools/call", {"name": "startCoachSession", "arguments": []})
        self.assertEqual(INVALID_PARAMS, response["error"]["code"])
        self.assertEqual([], self.fake.calls)

    def test_a_write_still_needs_its_confirmation_through_this_entry(self):
        result = self.tool_result(
            "clearDeliveryAttempt", {"attempt_id": "attempt-1", "confirmed": False}
        )
        self.assertTrue(result["isError"])
        self.assertEqual("confirmation_required", self.tool_payload(result)["error"])


# --------------------------------------------------------------------------------------
# What the catalogue claims about itself
# --------------------------------------------------------------------------------------


# Every tool, and what it tells a client it does: read-only, destructive, idempotent,
# open-world. Written out here rather than derived from the catalogue, because a test
# that recomputed the answer would agree with any answer. Changing a hint means changing
# this table, which is the point: the protocol's defaults are the cautious ones, so a
# hint is a claim about real effects, not a formality. For one release every route here
# recorded usage and outcome counters, which the review definition counts as state, and
# every tool answered `false`. The counters are gone (issue #408) and the seven reads and
# previews claim `true` again -- checked below against the owner directory and the
# identity registry byte for byte, on the answered call, the refused one and a retry.
#
# `destructiveHint` is the one worth restating, because this repository read it wrong
# once and the wrong reading is the intuitive one. The specification's words are: "If
# true, the tool may perform destructive updates to its environment. If false, the tool
# performs only additive updates." Additive is the test, not deletion -- so a tool that
# overwrites a value the athlete already stated is destructive even though it removes no
# record and the athlete asked for the correction. The nine record/confirm tools below
# are all of that shape: `athlete-evidence.json` holds one row per key, the row a
# restatement displaces "is returned, never kept", and that file sits outside the
# append-only commit chain, so there is no earlier copy the way there is for a plan
# version. `False` here is therefore the strong claim and `True` is the protocol's own
# default; the table used to say `False` for all nine while its own comment described
# them replacing, which is the drift this pins shut.
#
# `openWorldHint` had its own wrong reading: this table used to answer "does it reach
# Intervals", which marked three pure reads open. The definition this catalogue is
# reviewed under (OpenAI's plugin guidance: "true when a tool can affect public or
# external systems") asks whether a call can leave the provider account *changed*, and
# that is the question a confirmation prompt exists for. So exactly one tool answers
# yes -- applyWorkoutDelivery, the only writer of anything outside this product's own
# store. `_hints` in mcp_transport.py records where this reading and the MCP
# specification's own ("may interact with an open world", read-only web search given as
# open) part ways, and why the reviewed definition wins.
EXPECTED_HINTS: dict[str, tuple[bool, bool, bool, bool]] = {
    # This one is the whole reason the table exists. `startCoachSession` reads like a
    # read: it is what a conversation calls first, and its name says session, not write.
    # It also applies reconciliation, which commits -- to this product's own store,
    # never to Intervals, which it reads and leaves as found. Supplied recovery readings
    # may overwrite earlier values for a date, so its writes are also destructive.
    "startCoachSession": (False, True, False, False),
    # More of the evidence that session already assembled: it answers out of the held
    # snapshot, so it builds no provider request, runs no reconciliation and never opens
    # the store at all. Read-only again since 1.4.3 -- it said otherwise for one release
    # because the dispatch counted every call, and the counters are gone (issue #408).
    "readCoachEvidence": (True, False, True, False),
    # The store-only counterpart to startCoachSession: it never contacts Intervals at
    # all, and neither tool can change it.
    "getCoachState": (True, False, True, False),
    # Probes provider permissions and leaves both sides as it found them.
    "inspectIntervalsPermissions": (True, False, True, False),
    # Destructive: every field is latest-wins, so a second timezone overwrites the first.
    "recordAthleteProfile": (False, True, True, False),
    # Destructive because `recurring` is a single latest-wins value: an athlete who moves
    # their training days leaves no readable trace of the week they moved off. Idempotent
    # on both halves, which each reach it their own way -- `recurring` leaves the record
    # standing when the days match rather than re-stamping it, and the append-only `week`
    # half compares against the statement standing for that week and answers from it, so
    # an identical replay cannot reach the coach as a doubled note.
    "recordAthleteAvailability": (False, True, True, False),
    # The standing statement of what the athlete is training for past this cycle. It goes
    # through `_upsert_standing`, which pops the record for that metric and appends the
    # new one, so restating replaces and what it displaced is gone. Idempotent in the
    # sense that matters -- an identical replay leaves one record holding the same
    # content, not two. It does not reach Intervals: it is not a row on anybody's calendar.
    "recordLongTermGoal": (False, True, True, False),
    # Additive: every note is its own record, a different sentence stands beside the
    # last, and the same note said again the same day is the one already stored, so a
    # retry writes nothing. Removal is retractAthleteRecord's.
    "recordAthleteNote": (False, False, True, False),
    # The three conversational evidence writers, and the correction this table needed.
    # Each holds one row per key -- (date, exercise), (date), (date, sport) --
    # so a restatement overwrites the row rather than joining it, and the row it
    # displaces is returned to the caller once and never stored. That is a destructive
    # update, not an additive one, however ordinary the athlete's "65, sorry, 70" is.
    # Still idempotent, and for a good reason rather than by assumption: each hashes its
    # own content and short-circuits an identical replay before writing. None reaches
    # Intervals: the whole point of this evidence is that it is the athlete's own
    # account, not a row on their calendar.
    "recordStrengthExecution": (False, True, True, False),
    "recordBodyMeasurement": (False, True, True, False),
    "recordActivitySummary": (False, True, True, False),
    # Destructive like the writers above, and no longer distinguished by that: removing
    # a record and overwriting one both leave the athlete's earlier statement
    # unreachable. What still singles this one out is that leaving nothing behind is its
    # purpose rather than a side effect. Idempotent because a repeat -- or a retraction
    # that finds nothing left -- converges rather than erroring. Reaches no Intervals,
    # for the same reason the record tools above do not.
    "retractAthleteRecord": (False, True, True, False),
    # The one bulk writer of this evidence that is additive, beside recordAthleteNote:
    # a session already on record is left standing and only gains
    # the upload's reference, and a body measurement for a day the athlete already stated
    # is skipped rather than overwritten. Idempotent for a stronger reason than the
    # others: the payload's own digest recognises a re-send, so dropping the same export
    # in twice writes nothing the second time.
    "importAthleteHistory": (False, False, True, False),
    # Destructive for a reason its name hides: it writes through the same
    # `_upsert_strength_reports` as recordStrengthExecution, so confirming a session the
    # athlete had already reported movement by movement overwrites what they said with
    # what the plan prescribed.
    "confirmPrescribedStrength": (False, True, True, False),
    "confirmActivityMatch": (False, False, True, False),
    # The one record tool that is not destructive, and the reason is the shape rather
    # than the intent: the statement's whole content is which session it names, so a
    # repeat is the same row and there is no earlier version of it to displace. It
    # overwrites no plan value and no provider evidence either -- the cycle record
    # reads it beside them -- and retractAthleteRecord takes it back.
    "confirmSessionNotTrained": (False, False, True, False),
    # The three previews and the export, all read-only again since 1.4.3 (issue #408).
    # A preview signs its proposal and hands it back rather than storing it, so there is
    # nothing on disk for the apply to find -- which is also why the apply takes the
    # proposal rather than a reference to one.
    "prepareCoachDecision": (True, False, True, False),
    # Appends the plan version but may replace/withdraw its approved calendar projection.
    # Durable exact approvals make retries idempotent even after a gateway restart.
    "applyCoachDecision": (False, True, True, True),
    # Reads the provider prerequisites an exact preview needs and leaves Intervals as it
    # found it: the write it previews belongs to applyWorkoutDelivery below.
    "prepareWorkoutDelivery": (True, False, True, False),
    # Replaces publishWorkoutDelivery and applyDeliveryWithdrawal: destructive because a
    # session already on the calendar is replaced in place, or a superseded one is
    # removed outright; idempotent because retrying the identical set -- either
    # direction -- is how a partial delivery or withdrawal converges.
    "applyWorkoutDelivery": (False, True, True, True),
    "clearDeliveryAttempt": (False, True, True, False),
    "exportOwnerData": (True, False, True, False),
    # Binds a pairing in this service's registry. Destructive because the watch that
    # redeems it replaces the one this account paired before; idempotent because the same
    # code said again by the same account is the same pairing. Nothing reaches Intervals.
    "connectWatch": (False, True, True, False),
    # No deletion pair: erasing a whole account left this catalogue in 1.4.5 and is a
    # written request now (issue #417), so the product no longer serves a destructive
    # tool at all.
}


class ToolSchemaSelfContainmentTests(unittest.TestCase):
    def test_a_tool_schema_is_self_contained(self):
        # No $ref anywhere: an MCP client resolves nothing, so a reference would reach the
        # model as a field it cannot fill. This is why a grammar two tools both accept is
        # written out in both -- the duplication is the protocol's, not this file's.
        rendered = json.dumps([tool.descriptor() for tool in TOOLS])
        self.assertNotIn("$ref", rendered)


class McpToolAnnotationTests(McpTestCase):
    """Issue #117: a client decides what to show the athlete from these, so they are facts."""

    def setUp(self):
        super().setUp()
        self.owner_id = self.seed_owner(TOKEN_A, plan=publishable_plan())
        self.state_dir = self.owner_dir(self.owner_id)

    def held_context_id(self) -> str:
        """A context_id this gateway still holds, for the one read that expands one."""
        payload = self.tool_payload(
            self.tool_result("startCoachSession", {})
        )
        # Off `context`, where a model reads it: the top-level copy is redacted from the
        # tool result as a duplicate.
        return payload["context"]["context_id"]

    def test_every_tool_names_itself_and_states_all_four_hints(self):
        tools = self.rpc("tools/list")["result"]["tools"]

        for tool in tools:
            with self.subTest(tool=tool["name"]):
                annotations = tool["annotations"]
                # The title is in both places the specification has put one, and it is the
                # same string: a client reading either sees the same name.
                self.assertTrue(annotations["title"].strip())
                self.assertEqual(annotations["title"], tool["title"])
                self.assertNotEqual(annotations["title"], tool["name"])
                self.assertEqual(
                    {
                        "title",
                        "readOnlyHint",
                        "destructiveHint",
                        "idempotentHint",
                        "openWorldHint",
                    },
                    set(annotations),
                )
                for hint in (
                    "readOnlyHint",
                    "destructiveHint",
                    "idempotentHint",
                    "openWorldHint",
                ):
                    self.assertIsInstance(annotations[hint], bool, hint)

    def test_each_hint_is_the_one_this_repository_decided_on(self):
        actual = {
            tool.name: (
                tool.annotations["readOnlyHint"],
                tool.annotations["destructiveHint"],
                tool.annotations["idempotentHint"],
                tool.annotations["openWorldHint"],
            )
            for tool in TOOLS
        }
        self.assertEqual(EXPECTED_HINTS, actual)

    def read_only_arguments(self) -> dict[str, dict[str, Any]]:
        """Every read and preview, with arguments that make each do its whole job.

        Built from a live session rather than from literals: a preview refused at the
        door proves nothing about what a preview writes, and both plan previews refuse
        unless they are bound to the plan version the session just read.
        `readCoachEvidence` is here with the six the catalogue calls read-only, because
        it reads out of the snapshot that session held and its annotation says so.
        """
        self.fake.sport_settings = [dict(item) for item in RUN_SPORT_SETTINGS]
        session = self.tool_payload(
            self.tool_result("startCoachSession", {})
        )
        plan = session["plan_state"]
        context_id = session["context"]["context_id"]
        return {
            "getCoachState": {},
            "inspectIntervalsPermissions": {},
            "readCoachEvidence": {"context_id": context_id, "read": ["history"]},
            "prepareCoachDecision": {
                "plan_id": plan["plan_id"],
                "plan_version": plan["plan_version"],
                "context": {"context_id": context_id},
                "change_request": WEEKLY_CHANGE,
            },
            "prepareWorkoutDelivery": {
                "plan_id": plan["plan_id"],
                "plan_version": plan["plan_version"],
                "session_ids": ["run-long-01"],
            },
            "exportOwnerData": {},
        }

    def test_read_and_preview_operations_leave_athlete_state_unchanged(self):
        """The coaching-state purity boundary, independent of any annotation.

        The whole owner directory must stay identical, including on a refused preview.
        """
        arguments: dict[str, dict[str, Any]] = {
            "getCoachState": {},
            "readCoachEvidence": {
                "context_id": self.held_context_id(),
                "read": ["history"],
            },
            "inspectIntervalsPermissions": {},
            "prepareCoachDecision": {},
            "prepareWorkoutDelivery": {
                "plan_id": "fixture-plan-001",
                "plan_version": 1,
                "session_ids": ["run-long-01"],
            },
            "exportOwnerData": {},
        }
        for name, body in arguments.items():
            with self.subTest(tool=name):
                before = self.snapshot(self.state_dir)
                self.tool_result(name, body)
                self.assertEqual(before, self.snapshot(self.state_dir))

    def test_a_read_only_call_that_succeeds_writes_nothing_to_the_registry_either(self):
        """Issue #408: the registry is where the usage and outcome counters used to land.

        Byte equality, not a report reading zero: a counter moved into another table, a
        queue flushed at the end of the call, or a row written and deleted again would
        all still change these bytes. Per tool, so one writer cannot hide behind the
        others, and against the owner directory at the same time, so a tool that stopped
        writing here by starting to write there fails too.
        """
        for name, body in self.read_only_arguments().items():
            with self.subTest(tool=name):
                registry_before = self.identity_db.read_bytes()
                store_before = self.snapshot(self.state_dir)

                result = self.tool_result(name, body)

                self.assertNotEqual(True, result.get("isError"), result)
                self.assertEqual(registry_before, self.identity_db.read_bytes())
                self.assertEqual(store_before, self.snapshot(self.state_dir))

    def test_a_refused_read_only_call_writes_nothing_either(self):
        """The half the counters recorded on purpose: a refusal was usage too.

        Each call below is turned away by one of this gateway's own refusal codes, which
        is exactly what `call_outcomes` used to file a row under.
        """
        refusals: dict[str, dict[str, Any]] = {
            "prepareCoachDecision": {},
            "prepareWorkoutDelivery": {
                "plan_id": "fixture-plan-001",
                "plan_version": 99,
                "session_ids": ["run-long-01"],
            },
            "readCoachEvidence": {
                "context_id": "ctx-nobody-holds-this",
                "read": ["history"],
            },
        }
        for name, body in refusals.items():
            with self.subTest(tool=name):
                registry_before = self.identity_db.read_bytes()
                store_before = self.snapshot(self.state_dir)

                result = self.tool_result(name, body)

                self.assertTrue(result.get("isError"), result)
                self.assertEqual(registry_before, self.identity_db.read_bytes())
                self.assertEqual(store_before, self.snapshot(self.state_dir))

    def test_a_retried_read_only_call_still_writes_nothing(self):
        """A client retry loop was the traffic the counters grew on. Ten calls, no bytes."""
        registry_before = self.identity_db.read_bytes()

        for _ in range(10):
            self.tool_result("getCoachState")

        self.assertEqual(registry_before, self.identity_db.read_bytes())
        entry = activity_report(self.identity_db)["owners"][0]
        self.assertEqual(0, entry["active_days"])
        self.assertEqual({}, entry["tools"])
        self.assertEqual(0, entry["accepted"])

    def test_every_destructive_record_tool_really_does_displace_what_it_replaces(self):
        """The `destructiveHint` claim, checked against the store rather than the table.

        The specification's test is "performs only additive updates", so the thing to
        show is not deletion but displacement: the athlete states one value, states
        another for the same key, and the first is no longer anywhere in the file. Each
        pair below is one athlete correcting themselves -- the ordinary case, which is
        exactly why annotating it additive was easy to do and wrong.

        Two assertions per tool, because either alone would pass for the wrong reason: a
        collection that did not grow could just have dropped the write, and a changed
        value could have been appended beside the old one.
        """
        evidence_file = athlete_evidence.evidence_path(self.state_dir)
        # tool -> (first statement, its correction, where the stored rows live)
        corrections: dict[str, tuple[dict[str, Any], dict[str, Any], str]] = {
            "recordAthleteProfile": (
                {"timezone": "Europe/Berlin"},
                {"timezone": "Asia/Taipei"},
                "profile",
            ),
            "recordAthleteAvailability": (
                {"recurring": {"basis": "athlete_stated", "available_days": ["mon", "wed"]}},
                {"recurring": {"basis": "athlete_stated", "available_days": ["tue"]}},
                "availability",
            ),
            "recordLongTermGoal": (
                {"metric": "體重", "target": "70 kg"},
                {"metric": "體重", "target": "68 kg"},
                "long_term_goals",
            ),
            "recordStrengthExecution": (
                {
                    "exercise": "bench press",
                    "date": "2026-08-12",
                    "sets": [{"reps": 5, "weight_kg": 65}],
                },
                {
                    "exercise": "bench press",
                    "date": "2026-08-12",
                    "sets": [{"reps": 5, "weight_kg": 70}],
                },
                "strength_reports",
            ),
            "recordBodyMeasurement": (
                {"date": "2026-08-12", "weight_kg": 72.5},
                {"date": "2026-08-12", "weight_kg": 71.8},
                "body_measurements",
            ),
            "recordActivitySummary": (
                {"date": "2026-08-12", "sport": "swimming", "duration_minutes": 40},
                {"date": "2026-08-12", "sport": "swimming", "duration_minutes": 55},
                "reported_activities",
            ),
        }

        for name, (stated, corrected, container) in corrections.items():
            with self.subTest(tool=name):
                self.assertIs(
                    True,
                    TOOLS_BY_NAME[name].annotations["destructiveHint"],
                    f"{name} is in this table, so it claims to be destructive",
                )
                self.tool_result(name, stated)
                first = json.loads(evidence_file.read_text(encoding="utf-8"))[container]
                self.tool_result(name, corrected)
                second = json.loads(evidence_file.read_text(encoding="utf-8"))[container]

                self.assertNotEqual(
                    first, second, f"{name} did not record the correction at all"
                )
                if isinstance(first, list):
                    self.assertEqual(
                        len(first),
                        len(second),
                        f"{name} appended the correction instead of displacing it, "
                        "which would make it additive after all",
                    )
                self.assertNotIn(
                    json.dumps(first, ensure_ascii=False, sort_keys=True),
                    json.dumps(second, ensure_ascii=False, sort_keys=True),
                    f"{name} kept what it replaced, so it is not destructive",
                )

    def test_the_one_evidence_tool_annotated_additive_really_leaves_a_record_standing(self):
        """The control for the table above, and the reason it is not vacuous.

        `importAthleteHistory` claims `destructiveHint: false`, so that claim is worth an
        inverse test: a day the athlete has already stated survives an upload naming the
        same day, where any of the record tools above would have overwritten it.
        """
        self.assertIs(
            False, TOOLS_BY_NAME["importAthleteHistory"].annotations["destructiveHint"]
        )
        self.tool_result(
            "recordBodyMeasurement", {"date": "2026-08-12", "weight_kg": 72.5}
        )
        evidence_file = athlete_evidence.evidence_path(self.state_dir)
        before = json.loads(evidence_file.read_text(encoding="utf-8"))["body_measurements"]

        self.tool_result(
            "importAthleteHistory",
            {
                "source": "csv-export",
                "body_measurements": [{"date": "2026-08-12", "weight_kg": 99.9}],
            },
        )

        after = json.loads(evidence_file.read_text(encoding="utf-8"))["body_measurements"]
        self.assertEqual(before, after, "the upload overwrote what the athlete stated")

    def test_a_second_note_stands_beside_the_first_which_is_why_it_is_additive(self):
        """recordAthleteNote's `destructiveHint: false`, checked against the store.

        The athlete corrects themselves the same day; both sentences are on record,
        because removing one is retractAthleteRecord's act and never a side effect.
        """
        self.assertIs(
            False, TOOLS_BY_NAME["recordAthleteNote"].annotations["destructiveHint"]
        )
        evidence_file = athlete_evidence.evidence_path(self.state_dir)
        self.tool_result("recordAthleteNote", {"statement": "很累"})
        first = json.loads(evidence_file.read_text(encoding="utf-8"))["athlete_notes"]
        self.tool_result("recordAthleteNote", {"statement": "其實還好"})
        second = json.loads(evidence_file.read_text(encoding="utf-8"))["athlete_notes"]
        self.assertEqual(first, second[: len(first)])
        self.assertEqual(["很累", "其實還好"], [row["statement"] for row in second])
        # And the retry: the same note the same day writes nothing.
        replay = self.tool_payload(self.tool_result("recordAthleteNote", {"statement": "很累"}))
        self.assertIs(True, replay["idempotent_replay"])
        self.assertEqual(
            second, json.loads(evidence_file.read_text(encoding="utf-8"))["athlete_notes"]
        )

    def test_starting_a_session_really_does_write_which_is_why_it_is_not_read_only(self):
        """The inverse control, and the reason #117 singles this tool out.

        Reconciliation is made of store commits. A client told this were read-only would
        run it unannounced, retry it freely, and read the higher plan version that comes
        back as somebody else's edit.
        """
        self.fake.sport_settings = RUN_SPORT_SETTINGS
        current = self.tool_payload(self.tool_result("startCoachSession"))
        prepared = self.tool_payload(
            self.tool_result(
                "prepareWorkoutDelivery",
                {
                    "plan_id": current["plan_state"]["plan_id"],
                    "plan_version": current["plan_state"]["plan_version"],
                    "session_ids": ["run-quality-01"],
                },
            )
        )
        published = self.tool_payload(
            self.tool_result(
                "applyWorkoutDelivery",
                {

                    "proposal": prepared["proposal"],
                    "confirmed": True,
                },
            )
        )
        self.assertEqual("passed", published["status"], published)
        # The provider event id no longer rides the apply response -- it is the store's
        # record. The session view still serves it, which is also where a model would
        # read delivery evidence back.
        state = self.tool_payload(self.tool_result("getCoachState"))
        delivered_id = next(
            item["external_id"]
            for item in state["delivery"]["sessions"]
            if item["session_id"] == "run-quality-01"
        )
        self.fake.activities = [
            {
                "id": "i4001",
                "type": "Run",
                "start_date_local": "2026-08-13T07:00:00",
                "moving_time": 2400,
                "distance": 8000.0,
                "average_speed": 3.33,
                "average_heartrate": 158,
                "paired_event_id": delivered_id,
            }
        ]

        before = self.snapshot(self.state_dir)
        reconciled = self.tool_payload(self.tool_result("startCoachSession"))

        self.assertEqual(
            ["run-quality-01"],
            [item["session_id"] for item in reconciled["reconciliation"]["applied"]],
        )
        self.assertNotEqual(before, self.snapshot(self.state_dir))
        self.assertGreater(
            reconciled["plan_state"]["plan_version"],
            current["plan_state"]["plan_version"],
        )
        self.assertIs(False, TOOLS_BY_NAME["startCoachSession"].annotations["readOnlyHint"])


# --------------------------------------------------------------------------------------
# The orchestration prompt
# --------------------------------------------------------------------------------------


class McpPromptTests(McpTestCase):
    """Issue #125: what a connecting client receives above the tool schemas."""

    def setUp(self):
        super().setUp()
        self.owner_id = self.seed_owner(TOKEN_A, plan=publishable_plan())

    def test_the_server_advertises_prompts_alongside_tools(self):
        capabilities = self.rpc(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "test-client", "version": "0"},
            },
        )["result"]["capabilities"]
        self.assertEqual({"experimental", "prompts", "tools"}, set(capabilities))
        self.assertEqual({"listChanged": False}, capabilities["prompts"])

    def test_both_layers_are_listed_and_neither_is_the_other(self):
        """Sequencing and coaching, served side by side and never merged.

        A client that received only the first would drive this product correctly and
        coach worse than the Skill does, which is what the hosted entry used to be.
        """
        prompts = self.rpc("prompts/list")["result"]["prompts"]

        self.assertEqual(
            [orchestration.PROMPT_NAME, orchestration.TRAINING_PROMPT_NAME],
            [prompt["name"] for prompt in prompts],
        )
        for prompt in prompts:
            with self.subTest(prompt=prompt["name"]):
                self.assertTrue(prompt["title"].strip())
                self.assertTrue(prompt["description"].strip())
                # No arguments: there is nothing to parameterise, and a client that had
                # to supply one could get either layer wrong before the first turn.
                self.assertNotIn("arguments", prompt)

    def test_getting_the_training_layer_returns_the_training_file_itself(self):
        result = self.rpc(
            "prompts/get", {"name": orchestration.TRAINING_PROMPT_NAME}
        )["result"]

        self.assertEqual(1, len(result["messages"]))
        self.assertEqual(
            (ROOT / "garmin_coach_loop" / "hybrid_training.md")
            .read_text(encoding="utf-8")
            .rstrip("\r\n"),
            result["messages"][0]["content"]["text"],
        )

    def test_getting_it_returns_the_orchestration_file_itself(self):
        result = self.rpc(
            "prompts/get", {"name": orchestration.PROMPT_NAME}
        )["result"]

        self.assertEqual(1, len(result["messages"]))
        message = result["messages"][0]
        self.assertEqual("user", message["role"])
        self.assertEqual("text", message["content"]["type"])
        # One file, two readers -- not two copies held in step by a comparison.
        self.assertEqual(
            (ROOT / "garmin_coach_loop" / "orchestration.md")
            .read_text(encoding="utf-8")
            .rstrip("\r\n"),
            message["content"]["text"],
        )

    def test_it_carries_the_orchestration_a_tool_schema_cannot(self):
        text = self.rpc("prompts/get", {"name": orchestration.PROMPT_NAME})["result"][
            "messages"
        ][0]["content"]["text"]

        for phrase in (
            # Which call answers a question, and what the answer is authoritative about.
            "`startCoachSession`",
            "only source of truth",
            # Where exactly one confirmation stands.
            "ONE confirmation",
            # What a delivery result may be claimed to prove.
            "Garmin Connect or the watch",
            # How to read a refusal.
            "`stale_plan_version`",
        ):
            self.assertIn(phrase, text, phrase)

    def test_a_prompt_name_this_server_does_not_serve_is_a_protocol_error(self):
        response = self.rpc("prompts/get", {"name": "coach_nutrition"})
        self.assertEqual(INVALID_PARAMS, response["error"]["code"])
        self.assertNotIn("result", response)

    def test_prompts_are_still_behind_the_same_identity_check_as_tools(self):
        status, headers, _ = self.post_mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "prompts/list"}, token=None
        )
        self.assertEqual(401, status)
        self.assertIn("WWW-Authenticate", headers)


# --------------------------------------------------------------------------------------
# OAuth discovery and dynamic client registration
# --------------------------------------------------------------------------------------


class McpDiscoveryTests(McpTestCase):
    def get(self, path: str, headers: dict[str, str] | None = None) -> tuple[int, Any]:
        request = urllib.request.Request(self.base_url + path, method="GET")
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read() or b"{}")

    def test_the_protected_resource_metadata_is_readable_without_a_token(self):
        status, payload = self.get("/.well-known/oauth-protected-resource")

        self.assertEqual(200, status)
        self.assertEqual(
            {
                "resource": f"{self.base_url}/mcp",
                # RFC 9728's human-readable pair: what this is, and where setup starts.
                "resource_name": "Long Run Hybrid Coach",
                "resource_documentation": "https://paceandstaystrong.com/#setup",
                "authorization_servers": [self.base_url],
                "bearer_methods_supported": ["header"],
                # The same four names the authorization server advertises, so a client
                # that reads only the document the `401` challenge names can still say
                # what it is about to ask Intervals for.
                "scopes_supported": [
                    "ACTIVITY:READ",
                    "WELLNESS:READ",
                    "CALENDAR:WRITE",
                    "SETTINGS:WRITE",
                ],
            },
            payload,
        )
        self.assertFalse((self.state_root / "owners").exists())

    def test_the_plugin_discovery_documents_omit_wellness(self):
        config = replace(self.config, product="training", health_data=False)
        self.server.gateway = CoachGateway(config, fetch=self.fake, now=lambda: self.now)
        expected = ["ACTIVITY:READ", "CALENDAR:WRITE", "SETTINGS:WRITE"]
        for path in (
            "/.well-known/oauth-protected-resource", "/.well-known/oauth-authorization-server",
            "/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-authorization-server/mcp",
        ):
            with self.subTest(path=path):
                status, payload = self.get(path)
                self.assertEqual(200, status)
                self.assertEqual(expected, payload["scopes_supported"])

    def test_the_authorization_server_metadata_points_at_this_gateways_own_endpoints(self):
        status, payload = self.get("/.well-known/oauth-authorization-server")

        self.assertEqual(200, status)
        self.assertEqual(
            {
                "issuer": self.base_url,
                "service_documentation": "https://paceandstaystrong.com/#setup",
                "authorization_endpoint": f"{self.base_url}/oauth/authorize",
                "token_endpoint": f"{self.base_url}/oauth/token",
                "registration_endpoint": f"{self.base_url}/oauth/register",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none"],
                "scopes_supported": [
                    "ACTIVITY:READ",
                    "WELLNESS:READ",
                    "CALENDAR:WRITE",
                    "SETTINGS:WRITE",
                ],
            },
            payload,
        )

    def test_both_documents_name_the_forwarded_origin_behind_a_proxy(self):
        forwarded = {"X-Forwarded-Proto": "https", "X-Forwarded-Host": "coach.example"}

        _, resource = self.get("/.well-known/oauth-protected-resource", forwarded)
        _, server = self.get("/.well-known/oauth-authorization-server", forwarded)

        self.assertEqual("https://coach.example/mcp", resource["resource"])
        self.assertEqual(["https://coach.example"], resource["authorization_servers"])
        self.assertEqual("https://coach.example", server["issuer"])
        self.assertEqual(
            "https://coach.example/oauth/authorize", server["authorization_endpoint"]
        )

    def test_the_path_aware_well_known_variants_serve_the_same_documents(self):
        # RFC 9728 and RFC 8414 both define a form where the resource's own path is
        # appended to the well-known prefix, and a client that looks only there and finds
        # nothing cannot begin an authorization at all.
        for path in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-authorization-server",
        ):
            with self.subTest(path=path):
                plain_status, plain = self.get(path)
                variant_status, variant = self.get(path + "/mcp")
                self.assertEqual(200, plain_status)
                self.assertEqual(200, variant_status)
                self.assertEqual(plain, variant)

    def test_registration_mints_a_client_id_of_its_own_and_never_a_secret(self):
        status, payload = self.call(
            "POST",
            "/oauth/register",
            body={
                "client_name": "Test MCP Client",
                "redirect_uris": ["https://client.example/callback"],
            },
        )

        self.assertEqual(201, status)
        self.assertEqual(["https://client.example/callback"], payload["redirect_uris"])
        self.assertEqual("none", payload["token_endpoint_auth_method"])
        self.assertEqual(["authorization_code"], payload["grant_types"])
        self.assertEqual(["code"], payload["response_types"])
        self.assertEqual("Test MCP Client", payload["client_name"])
        self.assertIsInstance(payload["client_id_issued_at"], int)
        self.assertNotIn("client_secret", payload)
        self.assertNotIn(CLIENT_SECRET_VALUE, json.dumps(payload))
        # The Intervals application's own id is this gateway's credential upstream, not
        # an identity an MCP client is handed. What the client gets is its registration.
        self.assertNotEqual(CLIENT_ID_VALUE, payload["client_id"])
        self.assertEqual(
            ["https://client.example/callback"],
            token_envelope.open_envelope(
                payload["client_id"],
                kind=token_envelope.CLIENT_REGISTRATION,
                key=HMAC_KEY,
                now=self.now,
                max_age_seconds=None,
            )["redirect_uris"],
        )

    def test_two_registrations_are_two_clients(self):
        first = self.registered_client_id("https://client.example/callback")
        second = self.registered_client_id("https://client.example/callback")
        self.assertNotEqual(first, second)

    def test_registration_without_usable_redirect_uris_is_refused(self):
        for body in ({}, {"redirect_uris": []}, {"redirect_uris": [""]}, {"redirect_uris": "x"}):
            with self.subTest(body=body):
                self.assert_registration_refused(body, because=self.MALFORMED)

    def test_a_plaintext_callback_is_registrable_only_on_loopback(self):
        for uri in (
            "http://127.0.0.1:1234/callback",
            "http://[::1]:1234/callback",
            "http://localhost:1234/callback",
        ):
            with self.subTest(uri=uri):
                status, payload = self.register(uri)
                self.assertEqual(201, status)
                self.assertEqual([uri], payload["redirect_uris"])

        for uri in ("http://client.example/callback", "http://127.0.0.1.evil.example/cb"):
            with self.subTest(uri=uri):
                self.assert_registration_refused([uri], because=self.MALFORMED)

    def test_a_callback_that_is_not_a_web_callback_is_refused_at_registration(self):
        for uri in (
            "javascript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "myapp://callback",
            "/relative",
            "https://client.example/callback#fragment",
            7,
        ):
            with self.subTest(uri=uri):
                self.assert_registration_refused([uri], because=self.MALFORMED)

    def test_one_unusable_uri_refuses_the_whole_registration(self):
        # Not the usable ones minus the bad one: a client told it is registered, whose
        # callback silently is not, finds out at authorize time with nothing to connect
        # the two refusals.
        self.assert_registration_refused(
            ["https://client.example/callback", "javascript:alert(1)"],
            because=self.MALFORMED,
        )


class McpRegistrationAdmissionTests(McpTestCase):
    """What registration decides, now that it no longer decides who may connect.

    Every other OAuth test here runs against a gateway configured to *verify* the example
    client (see ``TEST_CLIENT_ORIGINS``), because those tests are about what a client may
    then do. This one takes that configuration away, so what is left is the shipped
    default: loopback and the validated connector origins are verified, everything
    structurally sound is admitted unverified, and only a blocked origin is refused.
    """

    def setUp(self):
        super().setUp()
        self.gateway.config = replace(self.config, trusted_client_origins=())

    def trust(self, *origins: str) -> None:
        self.gateway.config = replace(self.config, trusted_client_origins=origins)

    def block(self, *origins: str) -> None:
        self.gateway.config = replace(
            self.config, trusted_client_origins=(), blocked_client_origins=origins
        )

    def test_browser_ipv4_aliases_never_register_or_evade_a_block(self):
        aliases = ("16909060", "0x01020304", "0100401404", "1.2.772",
                   "1.131844", "0x1.0x2.0x3.0x4", "01.02.03.04", "1.2.3.004",
                   "1.2.3.4.", "1.2.3.0x4", "1.2.3.4..", "example.123",
                   "example.0x", "%31.2.3.4", "xn--a.example")
        for blocked in ((), ("https://1.2.3.4",)):
            self.block(*blocked)
            for host in aliases:
                with self.subTest(host=host, blocked=blocked):
                    self.assert_registration_refused(
                        (f"https://{host}/cb",), because=self.MALFORMED)
        self.assert_registration_refused(
            ("https://1.2.3.4/cb",), because=self.BLOCKED)
        self.assertEqual([], self.fake.calls)

    def test_ipv6_aliases_and_loopback_obey_explicit_revocation(self):
        for canonical, callback in (
            ("https://[2001:db8::1]", "https://[2001:0db8:0:0:0:0:0:1]/cb"),
            ("https://127.0.0.1:6000", "https://127.0.0.1:6000/cb"),
            ("https://[::1]", "https://[0:0:0:0:0:0:0:1]/cb"),
        ):
            with self.subTest(callback=callback):
                self.block(canonical)
                self.assert_registration_refused((callback,), because=self.BLOCKED)

    def test_an_unknown_hosted_client_now_registers_without_an_operator(self):
        """The before and after of issue #403, in one call.

        Before: this returned ``untrusted_redirect_origin``, and connecting meant an
        operator reading a Railway log, editing a variable and redeploying. After: it
        registers, and what the athlete is asked happens at the authorize hop instead.
        """
        status, payload = self.register("https://new-agent.example/oauth/callback")

        self.assertEqual(201, status, payload)
        self.assertEqual(["https://new-agent.example/oauth/callback"], payload["redirect_uris"])

    def test_registering_is_not_authority_and_reaches_no_athlete(self):
        client_id = self.registered_client_id("https://evil.example/callback")
        status, _, _ = self.post_mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, bearer=client_id)
        self.assertEqual(401, status)
        self.assertEqual([], self.fake.calls)
        status, headers, body = self.request(
            "GET", self.authorize_url(client_id, "https://evil.example/callback"))
        self.assertEqual(302, status)
        self.assertTrue(headers["Location"].startswith(INTERVALS_AUTHORIZE_URL))
        self.assertEqual(b"", body)
        self.assertEqual([], self.fake.calls)

    def test_a_blocked_origin_is_refused_at_the_first_step(self):
        self.block("https://evil.example")

        self.assert_registration_refused(
            ("https://evil.example/callback",), because=self.BLOCKED
        )

    def test_the_refusal_says_what_a_person_can_do_about_it(self):
        # A client that cannot connect, with no stated reason, is a support ticket. RFC
        # 7591 gives one error code to both kinds of bad callback, so the description is
        # the only thing separating "fix your URI" from "this origin is refused here".
        self.block("https://evil.example")
        _, blocked = self.register("https://evil.example/callback")
        _, malformed = self.register("myapp://callback")

        self.assertIn(self.BLOCKED, blocked["error_description"])
        self.assertIn("https URL", malformed["error_description"])
        # And neither one echoes the URI that was rejected. The blocked description in
        # particular says nothing about why: a revocation does not read its own evidence
        # back to whoever it was aimed at.
        self.assertNotIn("evil.example", json.dumps(blocked))
        self.assertNotIn("myapp", json.dumps(malformed))

    def test_a_validated_connector_host_registers_without_operator_action(self):
        # The supported hosted distribution paths have to work on a fresh deployment that
        # configured nothing, or trust would be a manual step on every new install.
        for uri in (
            "https://claude.ai/api/mcp/auth_callback",
            "https://claude.com/api/mcp/auth_callback",
            # ChatGPT mints a callback id per connector instance, and published apps from
            # before that change still use the older fixed path. Trusting the origin
            # covers both without this list knowing either path.
            "https://chatgpt.com/connector/oauth/01JQZ9X4EXAMPLE",
            "https://chatgpt.com/connector/oauth/a-completely-different-id",
            "https://chatgpt.com/connector_platform_oauth_redirect",
        ):
            with self.subTest(uri=uri):
                status, payload = self.register(uri)
                self.assertEqual(201, status, payload)
                self.assertEqual([uri], payload["redirect_uris"])

    def test_a_remote_host_cannot_pass_itself_off_as_the_athletes_own_machine(self):
        """Python ends an authority at ``/?#``; every browser also ends it at a backslash.

        So ``https://evil.example\\@127.0.0.1/cb`` reads as loopback to ``urlsplit`` and as
        ``evil.example`` to the browser that receives the code. Left alone it skipped the
        blocked list and the security log's origin in one step, and the
        athlete saw exactly what they see for a verified connector. Every authority is now
        normalized before anything is concluded from its host.
        """
        honest = self.registered_client_id("http://127.0.0.1:52341/cb")
        for uri in (
            "https://evil.example\\@127.0.0.1/cb",
            "https://evil.example\\@LOCALHOST/cb",
            "http://evil.example\\@127.0.0.1/cb",
            "https://evil.example\\@[::1]/cb",
        ):
            with self.subTest(uri=uri):
                self.assert_registration_refused((uri,), because=self.MALFORMED)
                # And an id registered honestly on loopback cannot authorize it either:
                # the loopback port exception compares hostnames, which is the same
                # disagreement one hop later.
                status, _, body = self.request("GET", self.authorize_url(honest, uri))
                self.assertEqual(400, status)
                self.assertEqual({"error": "invalid_request"}, json.loads(body))
        self.assertEqual([], self.fake.calls)

    def test_a_callback_that_cannot_be_shown_to_anybody_is_still_refused(self):
        """Ambiguous authorities remain malformed regardless of admission policy."""
        for uri in (
            # Userinfo, which a reader skims as the host and a browser does not: the
            # request goes to 1.2.3.4. An origin carrying any is not an origin.
            "https://claude.ai@1.2.3.4/callback",
            # A Cyrillic small letter a. One spelling on the page, another in DNS.
            "https://cl\u0430ude.ai/callback",
        ):
            with self.subTest(uri=uri):
                self.assert_registration_refused((uri,), because=self.MALFORMED)

    def test_verification_is_the_exact_origin_and_a_lookalike_is_not_it(self):
        """Lookalikes are distinct identities, but structurally valid and admitted."""
        for uri in (
            "https://claude.ai.evil.example/callback",
            "https://evil.example/claude.ai/callback",
            "https://claude.ai:8443/callback",
            "https://chatgpt.com.evil.example/connector/oauth/x",
            "https://chatgpt.com:8443/connector/oauth/x",
        ):
            with self.subTest(uri=uri):
                client_id = self.registered_client_id(uri)
                status, _, body = self.request("GET", self.authorize_url(client_id, uri))
                self.assertEqual(302, status, body)
                self.assertEqual(b"", body)
        self.assertEqual([], self.fake.calls)

    def test_a_block_cannot_be_evaded_by_respelling_the_same_origin(self):
        """The port a URL already means, and the dot DNS already implies.

        Both reach the blocked host, so both have to be the blocked origin -- otherwise
        an operator's revocation is undone by two keystrokes.
        """
        self.block("https://evil.example")

        for uri in (
            "https://evil.example:443/callback",
            "https://EVIL.example/callback",
        ):
            with self.subTest(uri=uri):
                self.assert_registration_refused((uri,), because=self.BLOCKED)
        # And a port a browser rewrites before it dials is refused outright rather than
        # read as a second origin: `:0443` is `:443` is the blocked origin, and `:99999`
        # is a URL no browser accepts at all.
        for uri in (
            "https://evil.example./callback",
            "https://evil.example:0443/callback",
            "https://evil.example:00443/callback",
            "https://evil.example:08443/callback",
            "https://evil.example:99999/callback",
        ):
            with self.subTest(uri=uri):
                self.assert_registration_refused((uri,), because=self.MALFORMED)

    def test_blocking_is_the_exact_origin_too(self):
        # A block that caught lookalikes would be a block whose reach nobody could state.
        self.block("https://evil.example")

        status, payload = self.register("https://evil.example.co/callback")
        self.assertEqual(201, status, payload)
        status, payload = self.register("https://evil.example:8443/callback")
        self.assertEqual(201, status, payload)

    def test_a_local_client_still_registers_on_any_loopback_port(self):
        # RFC 8252: the port is bound when the client starts listening, so a local client
        # cannot be asked to have its address trusted in advance -- and does not need to
        # be, since the code never leaves the athlete's own machine.
        for uri in (
            "http://127.0.0.1:0/callback",
            "http://127.0.0.1:52341/callback",
            "http://[::1]:9999/callback",
            "http://localhost:1234/callback",
            # A local client that does hold a certificate for its own loopback is no less
            # local for using it, and pinning its origin would pin the port it cannot
            # promise. The host is what makes this local, not the scheme.
            "https://127.0.0.1:8443/callback",
            "https://localhost:52341/callback",
        ):
            with self.subTest(uri=uri):
                status, payload = self.register(uri)
                self.assertEqual(201, status, payload)
                self.assertEqual([uri], payload["redirect_uris"])

    def test_one_blocked_uri_refuses_the_whole_registration(self):
        # Same rule as an unusable URI: a registration that silently kept only its
        # acceptable half would hand back an id whose other callback fails later.
        self.block("https://evil.example")

        self.assert_registration_refused(
            ("http://127.0.0.1:1234/callback", "https://evil.example/callback"),
            because=self.BLOCKED,
        )

    def test_a_client_id_is_still_the_only_thing_authorize_accepts(self):
        """What did not change: an id nobody was issued opens as nothing.

        The two things an attacker might present instead of registering -- an invented id,
        and this gateway's own Intervals credential -- are refused as unregistered
        clients, before any admission question is reached.
        """
        for client_id in ("invented-client-id", CLIENT_ID_VALUE):
            with self.subTest(client_id=client_id):
                status, _, body = self.request(
                    "GET",
                    self.authorize_url(client_id, "https://evil.example/callback"),
                )
                self.assertEqual(400, status)
                self.assertEqual({"error": "unauthorized_client"}, json.loads(body))
        self.assertEqual([], self.fake.calls)

    def test_a_client_metadata_document_url_is_not_a_registration(self):
        """What the README and the setup guide tell Claude users not to pick.

        Claude's "Use Claude's published identity" presents a URL as the client id
        instead of registering. This gateway seals its registrations into the id, so a URL
        opens as nothing -- the reason "Register automatically" is the option that works.
        """
        status, _, body = self.request(
            "GET",
            self.authorize_url(
                "https://claude.ai/oauth/mcp-oauth-client-metadata",
                "https://claude.ai/api/mcp/auth_callback",
            ),
        )
        self.assertEqual(400, status)
        self.assertEqual({"error": "unauthorized_client"}, json.loads(body))
        self.assertEqual([], self.fake.calls)


class RegistrationPayloadBoundsTests(McpTestCase):
    """What one unauthenticated POST to ``/oauth/register`` may cost (issue #288 item 2).

    RFC 7591 sets no bounds, and this endpoint answers by sealing what was registered
    *into* the ``client_id`` it hands back -- so the size of the request decides the size
    of an id that every later authorize request carries and this gateway re-opens and
    re-scans. Unbounded, that is a body anybody can send turning into work on a path that
    needs no credential.
    """

    LOOPBACK = "http://127.0.0.1:8765/callback"

    def assert_too_large(self, body: dict[str, Any], *, error: str) -> None:
        status, payload = self.call("POST", "/oauth/register", body=body)
        self.assertEqual(400, status, payload)
        self.assertEqual(error, payload["error"])
        # Says the limit, so a client that hit it can fix its own request; says nothing
        # about what was sent.
        self.assertIn("at most", payload["error_description"])

    def test_more_callbacks_than_a_client_could_need_is_refused(self):
        self.assert_too_large(
            {"redirect_uris": [f"{self.LOOPBACK}/{index}" for index in range(11)]},
            error="invalid_redirect_uri",
        )
        # Its own reason in the closed vocabulary, so an operator can count these
        # separately from a callback that was simply malformed.
        self.assertEqual(
            security_log.REGISTRATION_TOO_LARGE, self.security_events()[-1]["reason"]
        )

    def test_exactly_the_permitted_number_still_registers(self):
        status, payload = self.call(
            "POST",
            "/oauth/register",
            body={"redirect_uris": [f"{self.LOOPBACK}/{index}" for index in range(10)]},
        )

        self.assertEqual(201, status, payload)
        self.assertEqual(10, len(payload["redirect_uris"]))

    def test_one_enormous_callback_is_refused_for_its_size(self):
        self.assert_too_large(
            {"redirect_uris": [self.LOOPBACK + "?p=" + "a" * 512]},
            error="invalid_redirect_uri",
        )

    def test_a_callback_at_the_length_limit_still_registers(self):
        uri = self.LOOPBACK + "?p=" + "a" * (512 - len(self.LOOPBACK) - 3)
        self.assertEqual(512, len(uri))

        status, payload = self.call("POST", "/oauth/register", body={"redirect_uris": [uri]})

        self.assertEqual(201, status, payload)
        self.assertEqual([uri], payload["redirect_uris"])

    def test_an_enormous_client_name_is_refused_as_metadata_not_as_a_callback(self):
        # Nothing is wrong with the callbacks in this request, so RFC 7591's callback
        # code would send the client to fix the one thing that is already correct.
        self.assert_too_large(
            {"redirect_uris": [self.LOOPBACK], "client_name": "n" * 257},
            error="invalid_client_metadata",
        )

    def test_a_registration_that_registered_nothing_writes_one_refusal_and_no_acceptance(self):
        """The status is `400` either way, so the assertion has to be the log.

        `/oauth/register` is anonymous: this stream is the only record of what the
        endpoint did. A size check that ran *after* the acceptance event wrote both lines
        for one request that registered nothing, which reads exactly like a client that
        registered and then failed at something else.
        """
        before = len(self.security_events())

        status, _ = self.call(
            "POST",
            "/oauth/register",
            body={"redirect_uris": [self.LOOPBACK], "client_name": "n" * 257},
        )

        self.assertEqual(400, status)
        written = self.security_events()[before:]
        self.assertEqual(["refused"], [event["result"] for event in written])
        self.assertEqual(
            [security_log.REGISTRATION_TOO_LARGE], [event["reason"] for event in written]
        )
        # And nothing was sealed on the way to refusing it.
        self.assertEqual([None], [event["client"] for event in written])

    def test_a_registration_that_succeeds_still_writes_exactly_one_acceptance(self):
        # The control: the fix moves a check, it does not stop the endpoint recording
        # what it did.
        before = len(self.security_events())

        status, payload = self.call(
            "POST",
            "/oauth/register",
            body={"redirect_uris": [self.LOOPBACK], "client_name": "n" * 256},
        )

        self.assertEqual(201, status, payload)
        written = self.security_events()[before:]
        self.assertEqual(["accepted"], [event["result"] for event in written])
        self.assertEqual("n" * 256, payload["client_name"])

    def test_a_client_name_at_the_limit_is_still_echoed_back(self):
        status, payload = self.call(
            "POST",
            "/oauth/register",
            body={"redirect_uris": [self.LOOPBACK], "client_name": "n" * 256},
        )

        self.assertEqual(201, status, payload)
        self.assertEqual("n" * 256, payload["client_name"])

    def test_the_largest_accepted_registration_still_issues_a_workable_id(self):
        """The reason the bounds exist, stated as the thing they bound.

        Without them a one-megabyte body -- the request-size ceiling -- produced a
        client_id of roughly that size, which the client then had to send on every
        authorize request and this gateway had to open and scan each time.
        """
        uris = [
            self.LOOPBACK + f"?p={index}&q=" + "a" * (512 - len(self.LOOPBACK) - 8)
            for index in range(10)
        ]
        status, payload = self.call(
            "POST",
            "/oauth/register",
            body={"redirect_uris": uris, "client_name": "n" * 256},
        )

        self.assertEqual(201, status, payload)
        self.assertLess(len(payload["client_id"]), 16 * 1024)

    def test_a_body_far_larger_than_any_registration_is_refused_before_it_is_parsed(self):
        """Every bound above is checked against a value that was already decoded.

        Which makes the size of the id bounded and the cost of refusing it not: under
        the shared 1 MiB request cap an anonymous client could send most of a megabyte
        of well-formed JSON, have this gateway decode all of it, and be told `400` on
        the first field. This endpoint's own cap is read off `Content-Length`, so that
        body never reaches the parser.
        """
        before = len(self.security_events())
        status, payload = self.call(
            "POST",
            "/oauth/register",
            body={
                "redirect_uris": [self.LOOPBACK],
                "client_name": "n" * (MAX_REGISTRATION_BYTES + 1),
            },
        )

        # A size, not metadata: refused for how much was sent rather than for what it
        # said, because nothing here was decoded far enough to know what it said.
        self.assertEqual(413, status, payload)
        self.assertEqual("payload_too_large", payload["error"])
        # And nothing registered, so the anonymous endpoint's only record stays quiet
        # about a request that never reached the code that writes to it.
        self.assertEqual([], self.security_events()[before:])

    def test_the_endpoint_cap_stays_clear_of_the_widest_registration_it_accepts(self):
        """The two bounds have to keep this order, or the cheap check refuses a legal client.

        The field bounds decide what may register; the byte cap only decides what is
        worth parsing to find out. If a later change widened the first past the second,
        every request at the new limit would be refused by size before any field was
        read -- and the refusal would name neither field nor limit.
        """
        widest = json.dumps(
            {
                "redirect_uris": [
                    "https://client.example/callback?p="
                    + "a" * (MAX_REGISTERED_REDIRECT_URI_CHARACTERS - 34)
                    for _ in range(MAX_REGISTERED_REDIRECT_URIS)
                ],
                "client_name": "n" * MAX_REGISTERED_CLIENT_NAME_CHARACTERS,
            }
        ).encode()

        self.assertLess(len(widest), MAX_REGISTRATION_BYTES)

    def test_the_shared_request_cap_is_narrowed_for_this_route_and_nowhere_else(self):
        """Issue #285's condition, stated as a test: 1 MiB is a floor to hold.

        A single lower global cap would have fixed this endpoint by breaking the one
        that needs the room -- `/mcp` carries whole training histories through the same
        reader. So the narrowing is per-route, and the shared ceiling is untouched.
        """
        self.assertLess(MAX_REGISTRATION_BYTES, MAX_REQUEST_BYTES)
        self.assertEqual(1024 * 1024, MAX_REQUEST_BYTES)


class TokenEnvelopeTests(unittest.TestCase):
    """The envelope's own properties, below the HTTP layer that carries it."""

    PAYLOAD = {"intervals_token": TOKEN_A, "aud": "https://coach.example/mcp", "iat": 1_700_000_000}
    NOW = dt.datetime.fromtimestamp(1_700_000_000, dt.timezone.utc)

    def open(self, sealed: str, **overrides: Any) -> dict[str, Any]:
        return token_envelope.open_envelope(
            sealed,
            **{
                "kind": token_envelope.ACCESS_TOKEN,
                "key": HMAC_KEY,
                "now": self.NOW,
                "max_age_seconds": None,
                **overrides,
            },
        )

    def sealed(self) -> str:
        return token_envelope.seal(
            self.PAYLOAD, kind=token_envelope.ACCESS_TOKEN, key=HMAC_KEY
        )

    def test_what_goes_in_comes_back_out_and_never_appears_on_the_wire(self):
        sealed = self.sealed()
        self.assertEqual(self.PAYLOAD, self.open(sealed))
        self.assertNotIn(TOKEN_A, sealed)
        self.assertNotIn("intervals_token", sealed)
        # A fresh nonce every time: the same payload sealed twice is two different
        # strings, which is what keeps one keystream from being reused.
        self.assertNotEqual(sealed, self.sealed())

    def test_a_single_changed_byte_anywhere_refuses(self):
        sealed = self.sealed()
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        # Front, middle and end: the nonce, the ciphertext, and the tag.
        for index in (0, len(sealed) // 2, len(sealed) - 1):
            with self.subTest(index=index):
                replacement = alphabet[(alphabet.index(sealed[index]) + 1) % len(alphabet)]
                tampered = sealed[:index] + replacement + sealed[index + 1 :]
                with self.assertRaises(token_envelope.EnvelopeError):
                    self.open(tampered)

    def test_an_envelope_has_one_spelling_and_the_others_are_not_it(self):
        """The last character of unpadded base64 carries bits no byte needs.

        Every decoder ignores them, so a value differing only there would decode to the
        same envelope and open exactly as the original does -- which would make the test
        above pass or fail on whether a random tag happened to end in a character whose
        successor changed a real bit. It also has to be false of a ``client_id``, which is
        an identity compared as a string at the token endpoint: two spellings of one
        registration is one of them being an id nothing issued.
        """
        for _ in range(64):
            sealed = self.sealed()
            for last in ("A", "B"):
                if sealed[-1] == last:
                    continue
                with self.assertRaises(token_envelope.EnvelopeError):
                    self.open(sealed[:-1] + last)

    def test_another_key_opens_nothing(self):
        with self.assertRaises(token_envelope.EnvelopeError):
            self.open(self.sealed(), key=b"another-deployment-key-0000000000")

    def test_a_kind_is_not_a_label_that_can_be_swapped(self):
        for kind in (
            token_envelope.AUTHORIZE_STATE,
            token_envelope.AUTHORIZATION_CODE,
            token_envelope.CLIENT_REGISTRATION,
        ):
            with self.subTest(kind=kind):
                other = token_envelope.seal(self.PAYLOAD, kind=kind, key=HMAC_KEY)
                with self.assertRaises(token_envelope.EnvelopeError):
                    self.open(other)
                self.assertEqual(self.PAYLOAD, self.open(other, kind=kind))

    def test_an_age_limit_applies_only_where_one_is_asked_for(self):
        sealed = self.sealed()
        later = self.NOW + dt.timedelta(seconds=60)
        self.assertEqual(self.PAYLOAD, self.open(sealed, now=later))
        self.assertEqual(self.PAYLOAD, self.open(sealed, now=later, max_age_seconds=61))
        with self.assertRaises(token_envelope.EnvelopeError):
            self.open(sealed, now=later, max_age_seconds=60)

    def test_a_payload_with_no_issue_time_is_not_sealable(self):
        with self.assertRaises(token_envelope.EnvelopeError):
            token_envelope.seal(
                {"intervals_token": TOKEN_A}, kind=token_envelope.ACCESS_TOKEN, key=HMAC_KEY
            )

    def test_anything_that_is_not_an_envelope_refuses_the_same_way(self):
        for value in ("", "not-base64!!", TOKEN_A, "a" * 64, None, 7):
            with self.subTest(value=value):
                with self.assertRaises(token_envelope.EnvelopeError):
                    self.open(value)


# --------------------------------------------------------------------------------------
# The authorization server this gateway runs in front of Intervals
# --------------------------------------------------------------------------------------


# The origin a released deployment states about itself, as `release_identity_for` seals
# it. Deliberately unlike the loopback address these tests are actually reached on: the
# whole point of the pin is that the two need not agree.
PINNED_ORIGIN = "https://gateway.example"

# What an attacker controls. `X-Forwarded-Host` is a request header, so any client can
# send one; only the platform in front of a real deployment overwrites it.
SPOOFED_FORWARDING = {
    "X-Forwarded-Proto": "https",
    "X-Forwarded-Host": "attacker.example",
}

CLIENT_REDIRECT_URI = "https://client.example/callback"
# One PKCE pair, computed the way RFC 7636 says and hardcoded so the test states what it
# is proving rather than recomputing the implementation.
CODE_VERIFIER = "test-verifier-0123456789abcdefghijklmnopqrstuvwxyz"
CODE_CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(CODE_VERIFIER.encode("ascii")).digest())
    .decode("ascii")
    .rstrip("=")
)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Read the redirect instead of following it -- Intervals is not reachable here."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


class McpAuthorizationServerTests(McpTestCase):
    """The whole OAuth dance, over the real server, with Intervals faked at both hops."""

    def setUp(self):
        super().setUp()
        # Every flow below starts where a real client starts: at registration. The id it
        # is given there is the only thing `/oauth/authorize` accepts as a client.
        self.client_id = self.registered_client_id(CLIENT_REDIRECT_URI)

    def authorize(self, **overrides: str) -> tuple[int, dict[str, str], Any]:
        query = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": CLIENT_REDIRECT_URI,
            "code_challenge": CODE_CHALLENGE,
            "code_challenge_method": "S256",
            "state": "client-state-1",
            "resource": f"{self.base_url}/mcp",
            **overrides,
        }
        query = {key: value for key, value in query.items() if value is not None}
        return self.request(
            "GET", self.base_url + "/oauth/authorize?" + urllib.parse.urlencode(query)
        )

    def consent(self, location: str, *, provider_code: str = "provider-code-1") -> str:
        """Play Intervals: take the redirect it was sent, hand the state back with a code.

        The gateway's redirect is checked here rather than in a separate test, because a
        redirect that did not carry these exact parameters would never have reached a
        consent page at all.
        """
        self.assertTrue(location.startswith(INTERVALS_AUTHORIZE_URL), location)
        sent = self.query_of(location)
        # The Intervals application, which is what a client id means on this hop -- the
        # MCP client's own registration never leaves this gateway.
        self.assertEqual(CLIENT_ID_VALUE, sent["client_id"])
        self.assertEqual(f"{self.base_url}/oauth/callback", sent["redirect_uri"])
        self.assertNotIn("code_challenge", sent)
        callback = self.base_url + "/oauth/callback?" + urllib.parse.urlencode(
            {"code": provider_code, "state": sent["state"]}
        )
        status, headers, _ = self.request("GET", callback)
        self.assertEqual(302, status)
        return headers["Location"]

    def token(self, code: str, **overrides: str) -> tuple[int, Any]:
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": self.client_id,
            "code_verifier": CODE_VERIFIER,
            "redirect_uri": CLIENT_REDIRECT_URI,
            **overrides,
        }
        form = {key: value for key, value in form.items() if value is not None}
        status, _, body = self.request("POST", self.base_url + "/oauth/token", form=form)
        return status, json.loads(body or b"{}")

    def connect(self, provider_token: str = TOKEN_A, *, athlete_id: str = "i1") -> str:
        """Run the whole flow once and return the bearer the client ends up holding."""
        self.fake.token_payload = {
            "access_token": provider_token,
            "scope": ",".join(INTERVALS_OAUTH_SCOPES),
            "athlete": {"id": athlete_id},
        }
        status, headers, _ = self.authorize()
        self.assertEqual(302, status)
        client_location = self.consent(headers["Location"])
        returned = self.query_of(client_location)
        self.assertTrue(client_location.startswith(CLIENT_REDIRECT_URI), client_location)
        self.assertEqual("client-state-1", returned["state"])
        status, payload = self.token(returned["code"])
        self.assertEqual(200, status)
        return payload["access_token"]


    # -- the pinned origin, across both hops (issue #288 item 1) ------------------------

    def test_a_released_deployment_authorizes_through_the_domain_it_states(self):
        """The callback Intervals is sent to is configuration, not a request header.

        `https://<domain>/oauth/callback` is registered once at intervals.icu
        (`docs/deploy-gateway.md`), so it is a fixed fact about the deployment. Building
        it from `X-Forwarded-Host` made it a fact about whoever asked, and the audience
        the resulting token carries came from the same place.
        """
        self.gateway.config = replace(
            self.gateway.config, release_identity=release_identity_for("a" * 40)
        )
        self.fake.token_payload = {
            "access_token": TOKEN_A,
            "scope": ",".join(INTERVALS_OAUTH_SCOPES),
            "athlete": {"id": "i1"},
        }

        # The client echoes the `resource` it read from the discovery document, which a
        # released deployment publishes under its own domain rather than the loopback
        # address this test reaches it on.
        status, headers, _ = self.authorize(resource=f"{PINNED_ORIGIN}/mcp")

        self.assertEqual(302, status)
        sent = self.query_of(headers["Location"])
        self.assertEqual(f"{PINNED_ORIGIN}/oauth/callback", sent["redirect_uri"])

        # Intervals hands the state back. Which address that arrives on is not something
        # the callback reads -- everything it needs travelled inside the state -- so the
        # loopback server can still answer for a domain it is not reachable at.
        status, headers, _ = self.request(
            "GET",
            self.base_url
            + "/oauth/callback?"
            + urllib.parse.urlencode({"code": "provider-code-1", "state": sent["state"]}),
        )
        self.assertEqual(302, status)
        status, payload = self.token(self.query_of(headers["Location"])["code"])

        self.assertEqual(200, status, payload)
        opened = token_envelope.open_envelope(
            payload["access_token"],
            kind=token_envelope.ACCESS_TOKEN,
            key=HMAC_KEY,
            now=self.now,
            max_age_seconds=None,
        )
        self.assertEqual(f"{PINNED_ORIGIN}/mcp", opened["aud"])


    # -- RFC 7636 verifier shape (issue #288 item 2) -----------------------------------

    def start(self, **overrides: str) -> str:
        """Authorize and consent, returning the gateway code the client would redeem."""
        self.fake.token_payload = {"access_token": TOKEN_A, "athlete": {"id": "i1"}}
        status, headers, _ = self.authorize(**overrides)
        self.assertEqual(302, status)
        return self.query_of(self.consent(headers["Location"]))["code"]

    def test_a_verifier_that_only_matches_once_its_non_ascii_is_dropped_is_refused(self):
        """The harmful case the old encoding created.

        ``encode("ascii", errors="ignore")`` hashed whatever survived stripping, so this
        value -- which is not the verifier the challenge was built from -- hashed to the
        same digest and redeemed the code.
        """
        code = self.start()

        status, payload = self.token(code, code_verifier=CODE_VERIFIER + "\u2026")

        self.assertEqual(400, status)
        self.assertEqual({"error": "invalid_grant"}, payload)

    def test_a_verifier_shorter_than_the_specification_allows_is_refused(self):
        # It hashes to the challenge that was registered, and is still not a verifier:
        # RFC 7636 sets the floor at 43 characters, which is what makes guessing one
        # infeasible in the first place.
        short = "too-short"
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(short.encode("ascii")).digest())
            .decode("ascii")
            .rstrip("=")
        )
        code = self.start(code_challenge=challenge)

        status, payload = self.token(code, code_verifier=short)

        self.assertEqual(400, status)
        self.assertEqual({"error": "invalid_grant"}, payload)

    def test_a_verifier_at_each_end_of_the_permitted_range_still_redeems(self):
        # The control: the boundary is a boundary, not a narrowing.
        for verifier in ("v" * 43, "v" * 128):
            with self.subTest(length=len(verifier)):
                challenge = (
                    base64.urlsafe_b64encode(
                        hashlib.sha256(verifier.encode("ascii")).digest()
                    )
                    .decode("ascii")
                    .rstrip("=")
                )
                code = self.start(code_challenge=challenge)

                status, payload = self.token(code, code_verifier=verifier)

                self.assertEqual(200, status, payload)


    # -- an authorization code is spent once (issue #284) ------------------------------

    def spent_code_rows(self) -> list[tuple[str, int]]:
        connection = sqlite3.connect(self.identity_db)
        try:
            return list(
                connection.execute(
                    "SELECT fingerprint, expires_at FROM spent_authorization_codes"
                )
            )
        finally:
            connection.close()

    def test_a_code_redeemed_twice_mints_exactly_one_token(self):
        code = self.start()

        first_status, first = self.token(code)
        second_status, second = self.token(code)

        self.assertEqual(200, first_status, first)
        self.assertEqual(400, second_status, second)
        self.assertEqual({"error": "invalid_grant"}, second)
        self.assertNotIn("access_token", second)
        self.assertEqual(
            security_log.CODE_ALREADY_REDEEMED, self.security_events()[-1]["reason"]
        )

    def test_two_clients_redeeming_the_same_code_at_once_produce_one_token(self):
        code = self.start()
        ready = threading.Barrier(2)
        answers: list[tuple[int, Any]] = []
        lock = threading.Lock()

        def redeem():
            ready.wait(timeout=5)
            answer = self.token(code)
            with lock:
                answers.append(answer)

        threads = [threading.Thread(target=redeem) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertEqual(2, len(answers))
        self.assertEqual([200, 400], sorted(status for status, _ in answers))
        minted = [payload for status, payload in answers if status == 200]
        self.assertEqual(1, len(minted))
        self.assertIn("access_token", minted[0])

    def test_a_refused_redemption_does_not_spend_somebody_elses_code(self):
        """The reason the claim is taken last.

        Whoever holds a stolen code does not hold its verifier -- that is what PKCE is
        for. If presenting the code were enough to consume it, they could still take the
        athlete's connection away by redeeming it wrongly first.
        """
        code = self.start()

        refused_status, refused = self.token(code, code_verifier="v" * 43)

        self.assertEqual(400, refused_status)
        self.assertEqual({"error": "invalid_grant"}, refused)
        self.assertEqual([], self.spent_code_rows())
        self.assertEqual(200, self.token(code)[0])

    def test_the_spent_code_record_holds_nothing_that_can_be_read_back(self):
        code = self.start()
        self.assertEqual(200, self.token(code)[0])

        rows = self.spent_code_rows()

        self.assertEqual(1, len(rows))
        fingerprint, expires_at = rows[0]
        # Not the code, not the provider token sealed inside it, not the verifier.
        for secret in (code, TOKEN_A, CODE_VERIFIER, CODE_CHALLENGE):
            self.assertNotIn(secret, fingerprint)
        self.assertEqual(64, len(fingerprint))
        # Remembered only for as long as the code could still be presented.
        self.assertLessEqual(
            expires_at, int(self.now.timestamp()) + 2 * AUTHORIZATION_CODE_TTL_SECONDS
        )

    def test_a_code_that_expired_is_still_refused_without_being_recorded(self):
        # Fail-closed on the old ground, unchanged: an expired code never reaches the
        # claim, so an attacker cannot fill the table by replaying stale codes.
        code = self.start()
        self.now += dt.timedelta(seconds=AUTHORIZATION_CODE_TTL_SECONDS + 1)

        status, payload = self.token(code)

        self.assertEqual(400, status)
        self.assertEqual({"error": "invalid_grant"}, payload)
        self.assertEqual([], self.spent_code_rows())

    def test_a_registry_that_cannot_answer_refuses_rather_than_minting_anyway(self):
        """Fail closed: no evidence the code is unspent is not evidence that it is.

        The cheap alternative -- fall back to "a short window and PKCE" when the registry
        is unreachable -- would drop the guarantee at exactly the moment nothing can
        confirm it. Existing connections are unaffected; they already hold tokens.
        """
        code = self.start()
        with mock.patch(
            "garmin_coach_loop.gateway.spend_authorization_code",
            side_effect=IdentityError("registry unreachable"),
        ):
            status, payload = self.token(code)

        self.assertEqual(500, status, payload)
        self.assertEqual({"error": "server_error"}, payload)
        self.assertEqual([], self.spent_code_rows())

    # -- one resource, bound both ways (issue #284, #288 item 2) ------------------------

    def sealed_code(self, code: str) -> dict[str, Any]:
        return token_envelope.open_envelope(
            code,
            kind=token_envelope.AUTHORIZATION_CODE,
            key=HMAC_KEY,
            now=self.now,
            max_age_seconds=None,
        )

    def test_a_code_carries_this_deployments_resource_even_when_none_was_asked_for(self):
        # The gap this closes: authorization used to seal whatever was sent including
        # nothing, and the token endpoint then compared an empty string against an empty
        # string and called that a binding.
        code = self.start(resource=None)

        self.assertEqual(f"{self.base_url}/mcp", self.sealed_code(code)["resource"])
        self.assertEqual(200, self.token(code)[0])

    def test_asking_to_authorize_for_a_resource_this_server_does_not_serve_is_refused(self):
        # And refused *here*, before the athlete is sent to Intervals to consent to
        # something on behalf of a resource that was never going to be honoured. It used
        # to be accepted, and the token minted afterwards was for this server's own
        # resource with nothing said about the substitution.
        status, headers, body = self.authorize(resource="https://elsewhere.example/mcp")

        self.assertEqual(400, status)
        self.assertEqual({"error": "invalid_target"}, json.loads(body))
        self.assertNotIn("Location", headers)
        self.assertEqual(
            security_log.RESOURCE_MISMATCH, self.security_events()[-1]["reason"]
        )

    def test_the_resource_from_the_discovery_document_is_the_one_that_authorizes(self):
        # The control: a client that echoes what it read is a client that connects.
        code = self.start(resource=f"{self.base_url}/mcp")

        status, payload = self.token(code, resource=f"{self.base_url}/mcp")

        self.assertEqual(200, status, payload)

    # -- one value per parameter (issue #288 item 2) -----------------------------------

    def test_an_authorize_request_naming_two_callbacks_is_refused_not_resolved(self):
        # Both halves of the request are well-formed on their own. Taking either one
        # makes the request mean something the other half contradicts, so neither is a
        # reading this endpoint is entitled to choose.
        query = urllib.parse.urlencode(
            [
                ("response_type", "code"),
                ("client_id", self.client_id),
                ("redirect_uri", CLIENT_REDIRECT_URI),
                ("redirect_uri", "https://attacker.example/callback"),
                ("code_challenge", CODE_CHALLENGE),
                ("code_challenge_method", "S256"),
            ]
        )

        status, headers, body = self.request(
            "GET", self.base_url + "/oauth/authorize?" + query
        )

        self.assertEqual(400, status)
        self.assertEqual({"error": "invalid_request"}, json.loads(body))
        self.assertNotIn("Location", headers)

    def test_a_token_request_naming_two_verifiers_is_refused(self):
        code = self.start()
        form = urllib.parse.urlencode(
            [
                ("grant_type", "authorization_code"),
                ("code", code),
                ("client_id", self.client_id),
                ("code_verifier", CODE_VERIFIER),
                ("code_verifier", "v" * 43),
                ("redirect_uri", CLIENT_REDIRECT_URI),
            ]
        )
        request = urllib.request.Request(
            self.base_url + "/oauth/token", data=form.encode("utf-8"), method="POST"
        )
        request.add_header("Content-Type", "application/x-www-form-urlencoded")
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                status, body = response.status, response.read()
        except urllib.error.HTTPError as exc:
            with exc:
                status, body = exc.code, exc.read()

        self.assertEqual(400, status)
        self.assertEqual({"error": "invalid_request"}, json.loads(body))

    def test_a_callback_carrying_two_states_is_refused(self):
        self.fake.token_payload = {"access_token": TOKEN_A, "athlete": {"id": "i1"}}
        _, headers, _ = self.authorize()
        state = self.query_of(headers["Location"])["state"]
        query = urllib.parse.urlencode(
            [("code", "provider-code-1"), ("state", state), ("state", "forged")]
        )

        status, _, body = self.request("GET", self.base_url + "/oauth/callback?" + query)

        self.assertEqual(400, status)
        self.assertEqual({"error": "invalid_request"}, json.loads(body))

    def test_two_resources_are_refused_as_a_target_this_server_has_not_got(self):
        """RFC 8707 section 2 permits the repeat, so it is not a malformed request.

        "Multiple `resource` parameters MAY be used to indicate that the requested token
        is intended to be used at multiple resources." A client doing that is conforming;
        what is true is that this deployment protects one resource and cannot issue a
        token for two. `invalid_target` is RFC 8707's own code for that, and the
        description is there because the fix belongs to whoever wrote the client.
        """
        query = urllib.parse.urlencode(
            [
                ("response_type", "code"),
                ("client_id", self.client_id),
                ("redirect_uri", CLIENT_REDIRECT_URI),
                ("code_challenge", CODE_CHALLENGE),
                ("code_challenge_method", "S256"),
                ("resource", f"{self.base_url}/mcp"),
                ("resource", "https://elsewhere.example/mcp"),
            ]
        )

        status, headers, body = self.request(
            "GET", self.base_url + "/oauth/authorize?" + query
        )

        self.assertEqual(400, status)
        payload = json.loads(body)
        self.assertEqual("invalid_target", payload["error"])
        self.assertIn("one resource", payload["error_description"])
        self.assertNotIn("Location", headers)

    def test_the_other_repeated_parameters_are_still_malformed_requests(self):
        # The control for the line above: `resource` is the *only* parameter a
        # specification permits to repeat. Nothing else gets the softer reading.
        for name, first, second in (
            ("redirect_uri", CLIENT_REDIRECT_URI, "https://attacker.example/callback"),
            ("scope", "ACTIVITY:READ", "ACTIVITY:WRITE"),
            ("state", "client-state-1", "forged"),
            ("client_id", self.client_id, "another"),
        ):
            with self.subTest(parameter=name):
                base = [
                    ("response_type", "code"),
                    ("client_id", self.client_id),
                    ("redirect_uri", CLIENT_REDIRECT_URI),
                    ("code_challenge", CODE_CHALLENGE),
                    ("code_challenge_method", "S256"),
                ]
                # Both occurrences, spelled out: a parameter that appears once is not a
                # duplicate, and a base query that happens to carry it would hide that.
                query = urllib.parse.urlencode(
                    [pair for pair in base if pair[0] != name] + [(name, first), (name, second)]
                )
                status, _, body = self.request(
                    "GET", self.base_url + "/oauth/authorize?" + query
                )
                self.assertEqual(400, status)
                self.assertEqual({"error": "invalid_request"}, json.loads(body))

    def test_a_repeated_parameter_this_gateway_does_not_act_on_is_left_alone(self):
        # The control. Refusing every repetition would refuse requests that are not
        # ambiguous about anything this endpoint reads.
        status, headers, _ = self.request(
            "GET",
            self.base_url
            + "/oauth/authorize?"
            + urllib.parse.urlencode(
                [
                    ("response_type", "code"),
                    ("client_id", self.client_id),
                    ("redirect_uri", CLIENT_REDIRECT_URI),
                    ("code_challenge", CODE_CHALLENGE),
                    ("code_challenge_method", "S256"),
                    ("prompt", "consent"),
                    ("prompt", "login"),
                ]
            ),
        )

        self.assertEqual(302, status)
        self.assertTrue(headers["Location"].startswith(INTERVALS_AUTHORIZE_URL))

    # -- the whole dance --------------------------------------------------------------

    def test_an_authorized_client_reaches_a_tool_with_the_provider_token_inside(self):
        init_store(self.owner_dir(
            lookup_or_create_owner(self.identity_db, "intervals", "i1")
        ), publishable_plan())

        bearer = self.connect()

        # What the client holds is this gateway's token, not the athlete's.
        self.assertNotEqual(TOKEN_A, bearer)
        self.assertNotIn(TOKEN_A, bearer)

        result = self.tool_result("startCoachSession", {}, bearer=bearer)
        self.assertNotEqual(True, result.get("isError"), result)
        self.assertEqual("passed", self.tool_payload(result)["status"])
        # And what Intervals saw is the athlete's own token, unwrapped.
        provider_reads = [
            header for header in self.fake.authorizations if header.startswith("Bearer ")
        ]
        self.assertTrue(provider_reads)
        self.assertEqual({f"Bearer {TOKEN_A}"}, set(provider_reads))
        self.assertNotIn(bearer, " ".join(self.fake.authorizations))

    def test_the_client_secret_and_the_provider_token_stay_on_the_server(self):
        bearer = self.connect()
        # The exchange with Intervals carried the secret; nothing that reached the client
        # did. The code that travelled through the browser is an envelope, not a token.
        self.assertEqual([CLIENT_SECRET_VALUE], self.fake.token_forms[0]["client_secret"])
        self.assertNotIn(CLIENT_SECRET_VALUE, bearer)
        logged = "\n".join(self.log_handler.records)
        for secret in (TOKEN_A, CLIENT_SECRET_VALUE, bearer):
            self.assertNotIn(secret, logged)

    # -- PKCE -------------------------------------------------------------------------

    def test_a_wrong_verifier_redeems_nothing(self):
        self.fake.token_payload = {"access_token": TOKEN_A, "athlete": {"id": "i1"}}
        _, headers, _ = self.authorize()
        code = self.query_of(self.consent(headers["Location"]))["code"]

        status, payload = self.token(code, code_verifier=CODE_VERIFIER + "-not")

        self.assertEqual(400, status)
        self.assertEqual({"error": "invalid_grant"}, payload)

    def test_an_authorization_without_a_challenge_never_starts(self):
        for missing in ({"code_challenge": ""}, {"code_challenge_method": "plain"}):
            with self.subTest(**missing):
                status, _, body = self.authorize(**missing)
                self.assertEqual(400, status)
                self.assertEqual({"error": "invalid_request"}, json.loads(body))
                self.assertEqual([], self.fake.calls)

    def test_an_authorization_for_another_client_or_response_type_never_starts(self):
        status, _, body = self.authorize(client_id="somebody-elses-app")
        self.assertEqual(400, status)
        self.assertEqual({"error": "unauthorized_client"}, json.loads(body))

        status, _, body = self.authorize(response_type="token")
        self.assertEqual(400, status)
        self.assertEqual({"error": "unsupported_response_type"}, json.loads(body))

    def test_a_redirect_uri_that_is_not_a_web_callback_is_refused(self):
        for uri in (
            "",
            "javascript:alert(1)",
            "/relative",
            "https://client.example/#x",
            "http://client.example/callback",
        ):
            with self.subTest(uri=uri):
                status, _, body = self.authorize(redirect_uri=uri)
                self.assertEqual(400, status)
                self.assertEqual({"error": "invalid_request"}, json.loads(body))
                self.assertEqual([], self.fake.calls)

    # -- which client, and which of its callbacks -------------------------------------

    def test_the_intervals_client_id_no_longer_authorizes_anything(self):
        # The attack this registration exists to close. The Intervals client id is a
        # public value -- it is in every authorize URL the athlete's browser has ever
        # followed -- so anyone could present it and, while it was accepted here, name
        # any callback they liked. The athlete consented at Intervals, and this gateway
        # sealed their credential into a code it redirected to the attacker, who held
        # the PKCE verifier because they had started the flow. Nothing about PKCE
        # defends that; only refusing the client id does.
        status, _, body = self.authorize(
            client_id=CLIENT_ID_VALUE, redirect_uri="https://attacker.example/callback"
        )

        self.assertEqual(400, status)
        self.assertEqual({"error": "unauthorized_client"}, json.loads(body))
        # Refused here, so the athlete was never shown a consent page to approve.
        self.assertEqual([], self.fake.calls)

    def test_a_client_id_this_gateway_did_not_seal_is_not_a_registered_client(self):
        tampered = self.client_id[:-1] + ("A" if self.client_id[-1] != "A" else "B")
        other_kind = token_envelope.seal(
            {"redirect_uris": [CLIENT_REDIRECT_URI], "iat": int(self.now.timestamp())},
            kind=token_envelope.AUTHORIZE_STATE,
            key=HMAC_KEY,
        )
        elsewhere = token_envelope.seal(
            {"redirect_uris": [CLIENT_REDIRECT_URI], "iat": int(self.now.timestamp())},
            kind=token_envelope.CLIENT_REGISTRATION,
            key=b"another-deployment-key-0000000000",
        )

        for client_id in ("", "not-an-id", tampered, other_kind, elsewhere):
            with self.subTest(client_id=client_id):
                status, _, body = self.authorize(client_id=client_id)
                self.assertEqual(400, status)
                self.assertEqual({"error": "unauthorized_client"}, json.loads(body))
                self.assertEqual([], self.fake.calls)

    def test_a_client_can_only_authorize_the_callbacks_it_registered(self):
        other = self.registered_client_id("https://other.example/callback")

        status, _, body = self.authorize(redirect_uri="https://other.example/callback")
        self.assertEqual(400, status)
        self.assertEqual({"error": "invalid_request"}, json.loads(body))
        self.assertEqual([], self.fake.calls)

        # And the same URI under the registration that does hold it starts normally, so
        # the refusal above is about the pairing and not about the URI.
        status, _, _ = self.authorize(
            client_id=other, redirect_uri="https://other.example/callback"
        )
        self.assertEqual(302, status)

    def test_a_loopback_client_may_come_back_on_whatever_port_it_ended_up_with(self):
        # RFC 8252 7.3: the port is chosen when the client starts listening, which is
        # after it registered, so the port is the one part of a loopback callback that
        # cannot be matched exactly.
        client_id = self.registered_client_id("http://127.0.0.1:1234/callback")

        status, _, _ = self.authorize(
            client_id=client_id, redirect_uri="http://127.0.0.1:59999/callback"
        )
        self.assertEqual(302, status)

        for uri in (
            "http://127.0.0.1:59999/elsewhere",
            "http://localhost:1234/callback",
            "http://127.0.0.1:1234/callback?extra=1",
        ):
            with self.subTest(uri=uri):
                status, _, body = self.authorize(client_id=client_id, redirect_uri=uri)
                self.assertEqual(400, status)
                self.assertEqual({"error": "invalid_request"}, json.loads(body))

    def test_a_public_callback_matches_its_port_like_everything_else(self):
        client_id = self.registered_client_id("https://client.example:8443/callback")

        status, _, _ = self.authorize(
            client_id=client_id, redirect_uri="https://client.example:8443/callback"
        )
        self.assertEqual(302, status)

        status, _, body = self.authorize(
            client_id=client_id, redirect_uri="https://client.example:9443/callback"
        )
        self.assertEqual(400, status)
        self.assertEqual({"error": "invalid_request"}, json.loads(body))

    def test_a_code_only_redeems_under_the_client_id_it_was_issued_to(self):
        self.fake.token_payload = {"access_token": TOKEN_A, "athlete": {"id": "i1"}}
        other = self.registered_client_id(CLIENT_REDIRECT_URI)
        _, headers, _ = self.authorize()
        code = self.query_of(self.consent(headers["Location"]))["code"]

        status, payload = self.token(code, client_id=other)
        self.assertEqual(400, status)
        self.assertEqual({"error": "invalid_client"}, payload)

        status, payload = self.token(code, client_id=None)
        self.assertEqual(400, status)
        self.assertEqual({"error": "invalid_client"}, payload)

        # The same code under its own registration still redeems, so the two refusals
        # are about the client id and not about the code being spent.
        self.assertEqual(200, self.token(code)[0])

    def test_a_registration_does_not_expire_and_take_a_working_connector_with_it(self):
        # A client id that stopped opening after N days would take a connector down with
        # a failure the athlete could neither predict nor act on.
        self.now += dt.timedelta(days=400)
        self.assertEqual(302, self.authorize()[0])

    # -- what the code is bound to ----------------------------------------------------

    def test_a_code_is_refused_once_its_minute_has_passed(self):
        self.fake.token_payload = {"access_token": TOKEN_A, "athlete": {"id": "i1"}}
        _, headers, _ = self.authorize()
        code = self.query_of(self.consent(headers["Location"]))["code"]

        self.now += dt.timedelta(seconds=AUTHORIZATION_CODE_TTL_SECONDS + 1)
        status, payload = self.token(code)

        self.assertEqual(400, status)
        self.assertEqual({"error": "invalid_grant"}, payload)

    def test_a_code_only_redeems_at_the_redirect_uri_and_resource_it_was_issued_for(self):
        self.fake.token_payload = {"access_token": TOKEN_A, "athlete": {"id": "i1"}}
        _, headers, _ = self.authorize()
        code = self.query_of(self.consent(headers["Location"]))["code"]

        status, payload = self.token(code, redirect_uri="https://attacker.example/callback")
        self.assertEqual(400, status)
        self.assertEqual({"error": "invalid_grant"}, payload)

        status, payload = self.token(code, resource="https://elsewhere.example/mcp")
        self.assertEqual(400, status)
        self.assertEqual({"error": "invalid_target"}, payload)

        # The unaltered request still works, so the two refusals above are about the
        # fields they changed and not about the code being spent.
        self.assertEqual(200, self.token(code)[0])

    def test_the_other_envelope_kinds_cannot_be_redeemed_as_a_code(self):
        for kind in (
            token_envelope.AUTHORIZE_STATE,
            token_envelope.ACCESS_TOKEN,
            token_envelope.CLIENT_REGISTRATION,
        ):
            with self.subTest(kind=kind):
                forged = token_envelope.seal(
                    {
                        "intervals_token": TOKEN_A,
                        "client_id": self.client_id,
                        "client_redirect_uri": CLIENT_REDIRECT_URI,
                        "code_challenge": CODE_CHALLENGE,
                        "aud": self.base_url + "/mcp",
                        "iat": int(self.now.timestamp()),
                    },
                    kind=kind,
                    key=HMAC_KEY,
                )
                status, payload = self.token(forged)
                self.assertEqual(400, status)
                self.assertEqual({"error": "invalid_grant"}, payload)

    def test_a_state_this_gateway_did_not_issue_reaches_no_client(self):
        status, _, body = self.request(
            "GET", self.base_url + "/oauth/callback?code=c1&state=not-ours"
        )
        self.assertEqual(400, status)
        self.assertEqual({"error": "invalid_request"}, json.loads(body))
        self.assertEqual([], self.fake.calls)

    def test_a_refusal_at_intervals_comes_back_as_access_denied_and_nothing_more(self):
        _, headers, _ = self.authorize()
        state = self.query_of(headers["Location"])["state"]

        status, callback_headers, _ = self.request(
            "GET",
            self.base_url
            + "/oauth/callback?"
            + urllib.parse.urlencode({"error": "user_denied_everything", "state": state}),
        )

        self.assertEqual(302, status)
        returned = self.query_of(callback_headers["Location"])
        self.assertTrue(callback_headers["Location"].startswith(CLIENT_REDIRECT_URI))
        self.assertEqual("access_denied", returned["error"])
        self.assertEqual("client-state-1", returned["state"])
        self.assertNotIn("user_denied_everything", callback_headers["Location"])

    def test_an_exchange_intervals_refuses_comes_back_as_access_denied(self):
        self.fake.token_status = 400
        _, headers, _ = self.authorize()
        state = self.query_of(headers["Location"])["state"]

        status, callback_headers, _ = self.request(
            "GET",
            self.base_url + "/oauth/callback?" + urllib.parse.urlencode(
                {"code": "provider-code-1", "state": state}
            ),
        )

        self.assertEqual(302, status)
        self.assertEqual("access_denied", self.query_of(callback_headers["Location"])["error"])

    def test_the_token_endpoint_answers_the_refresh_grant_the_way_the_other_one_does(self):
        status, _, body = self.request(
            "POST",
            self.base_url + "/oauth/token",
            form={"grant_type": "refresh_token", "refresh_token": "r1"},
        )
        self.assertEqual(400, status)
        self.assertEqual({"error": "invalid_grant"}, json.loads(body))

        status, _, body = self.request(
            "POST", self.base_url + "/oauth/token", form={"grant_type": "client_credentials"}
        )
        self.assertEqual(400, status)
        self.assertEqual({"error": "unsupported_grant_type"}, json.loads(body))

    def test_the_issued_token_states_no_lifetime_it_cannot_honour(self):
        self.fake.token_payload = {
            "access_token": TOKEN_A,
            "scope": "ACTIVITY:READ,WELLNESS:READ",
            "athlete": {"id": "i1"},
        }
        _, headers, _ = self.authorize()
        code = self.query_of(self.consent(headers["Location"]))["code"]

        _, payload = self.token(code)

        self.assertEqual({"token_type", "access_token", "scope"}, set(payload))
        self.assertEqual("Bearer", payload["token_type"])
        self.assertEqual("ACTIVITY:READ,WELLNESS:READ", payload["scope"])

    def test_a_client_that_asks_for_scopes_the_rfc_way_still_asks_intervals_its_way(self):
        # `scopes_supported` is a JSON list, so a conforming client joins with spaces;
        # Intervals reads commas. A verbatim forward would authorize nothing.
        _, headers, _ = self.authorize(scope="ACTIVITY:READ WELLNESS:READ")
        self.assertEqual(
            "ACTIVITY:READ,WELLNESS:READ", self.query_of(headers["Location"])["scope"]
        )

        _, headers, _ = self.authorize(scope="")
        self.assertEqual(
            ",".join(INTERVALS_OAUTH_SCOPES), self.query_of(headers["Location"])["scope"]
        )

    def test_the_plugin_authorize_redirect_never_requests_wellness(self):
        self.config = replace(self.config, product="training", health_data=False)
        self.gateway = CoachGateway(self.config, fetch=self.fake, now=lambda: self.now)
        self.server.gateway = self.gateway
        self.client_id = self.registered_client_id(CLIENT_REDIRECT_URI)
        for requested, expected in (
            (None, "ACTIVITY:READ,CALENDAR:WRITE,SETTINGS:WRITE"),
            ("", "ACTIVITY:READ,CALENDAR:WRITE,SETTINGS:WRITE"),
            (",".join(INTERVALS_OAUTH_SCOPES), "ACTIVITY:READ,CALENDAR:WRITE,SETTINGS:WRITE"),
            ("WELLNESS:READ", "ACTIVITY:READ,CALENDAR:WRITE,SETTINGS:WRITE"),
            ("ACTIVITY:READ WELLNESS:READ", "ACTIVITY:READ"),
        ):
            with self.subTest(requested=requested):
                status, headers, _ = self.authorize(scope=requested)
                self.assertEqual(302, status)
                self.assertEqual(expected, self.query_of(headers["Location"])["scope"])

    # -- two clients, one athlete -----------------------------------------------------

    def test_a_second_client_connecting_does_not_disconnect_the_first(self):
        owner_id = lookup_or_create_owner(self.identity_db, "intervals", "i1")
        init_store(self.owner_dir(owner_id), publishable_plan())

        first = self.connect(TOKEN_A)
        second = self.connect(TOKEN_B)

        self.assertNotEqual(first, second)
        for bearer in (first, second):
            with self.subTest(bearer=bearer):
                payload = self.tool_payload(
                    self.tool_result("startCoachSession", {}, bearer=bearer)
                )
                self.assertEqual("passed", payload["status"])
                self.assertEqual("fixture-plan-001", payload["plan_state"]["plan_id"])
        for token in (TOKEN_A, TOKEN_B):
            self.assertEqual(
                owner_id,
                owner_for_fingerprint(
                    self.identity_db, token_fingerprint(token, hmac_key=HMAC_KEY)
                ),
            )

    # -- a connection that stopped working --------------------------------------------

    def test_a_revoked_provider_token_is_a_401_the_client_can_recover_from(self):
        init_store(self.owner_dir(
            lookup_or_create_owner(self.identity_db, "intervals", "i1")
        ), publishable_plan())
        bearer = self.connect()
        self.fake.read_status = 401

        status, headers, body = self.post_mcp(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "startCoachSession", "arguments": {}},
            },
            bearer=bearer,
        )

        self.assertEqual(401, status)
        self.assertEqual({"status": "blocked", "error": "unauthorized"}, json.loads(body))
        self.assertIn("resource_metadata=", headers["WWW-Authenticate"])

    def test_a_provider_outage_stays_a_tool_result_the_model_can_read(self):
        # The distinction that makes the 401 above meaningful: only a refused credential
        # restarts the authorization. A bad minute upstream is still coaching state the
        # model should report, not a reason to disconnect the athlete.
        init_store(self.owner_dir(
            lookup_or_create_owner(self.identity_db, "intervals", "i1")
        ), publishable_plan())
        bearer = self.connect()
        self.fake.read_status = 500

        result = self.tool_result("startCoachSession", {}, bearer=bearer)

        self.assertTrue(result["isError"])
        self.assertEqual("provider_error", self.tool_payload(result)["error"])

    def test_an_unticked_permission_stays_a_tool_result_rather_than_a_blank_challenge(self):
        """A 403 is the athlete's own consent page, and only a tool result can say so.

        intervals.icu has the athlete tick each permission separately, so arriving without
        `ACTIVITY:READ` is an ordinary first-use outcome rather than a broken connection.
        This used to be restated as a 401 challenge indistinguishable from a revoked
        credential: the client offered a one-click reconnect, the athlete reconnected
        without ticking anything different, and the loop had no exit inside the product,
        because no turn ever carried the permission fact to the model.

        `_forget_connection` states the rule this holds the transport to -- only a 401 --
        and the connection has to survive, or reconnecting is the only thing left again.
        """
        init_store(self.owner_dir(
            lookup_or_create_owner(self.identity_db, "intervals", "i1")
        ), publishable_plan())
        bearer = self.connect()
        self.fake.read_status = 403

        result = self.tool_result("startCoachSession", {}, bearer=bearer)

        self.assertTrue(result["isError"])
        payload = self.tool_payload(result)
        self.assertEqual("provider_error", payload["error"])
        self.assertIn("403", payload["detail"])
        # The diagnostic that names the box is reachable on the same connection.
        self.fake.read_status = None
        permissions = self.tool_payload(
            self.tool_result("inspectIntervalsPermissions", {}, bearer=bearer)
        )
        self.assertIn("settings_read", permissions)

    def test_a_first_conversation_401_is_the_same_challenge_over_the_real_transport(self):
        """The account with no store at all, which is the one that cannot afford a hole.

        The revoked-token test above seeds a plan first, and the store-less 401 is
        asserted through `GatewayTestCase.route`, which by its own docstring never reaches
        `_mcp_tool_call` -- so what an athlete connecting for the first time actually
        receives, headers and body, was asserted nowhere. It is the turn where a broken
        connection costs the most: there is no plan to fall back on, so a client shown a
        server error rather than a challenge has nothing to offer but "try again", and
        the athlete decides this product does not work.

        The body stays the closed pair. Why the provider refused belongs in the security
        log, not in an unauthenticated response.
        """
        bearer = self.connect()
        self.assertFalse(
            (self.owner_dir(
                owner_for_fingerprint(
                    self.identity_db, token_fingerprint(TOKEN_A, hmac_key=HMAC_KEY)
                )
            ) / "store.json").exists()
        )
        self.fake.read_status = 401

        status, headers, body = self.post_mcp(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "startCoachSession", "arguments": {}},
            },
            bearer=bearer,
        )

        self.assertEqual(401, status)
        self.assertEqual({"status": "blocked", "error": "unauthorized"}, json.loads(body))
        self.assertIn("resource_metadata=", headers["WWW-Authenticate"])
        self.assertNotIn("Intervals", body.decode("utf-8"))

    def test_the_route_itself_still_reports_a_revoked_token_as_a_provider_error(self):
        """The restatement is the transport's, not the coach's.

        `route` raises `provider_error` for a refused credential either way; only
        `_mcp_tool_call` turns the `401` half of it into the challenge above, so a
        future entry binding to `route` gets the failure rather than the challenge.
        """
        self.seed_owner(TOKEN_A, plan=publishable_plan())
        self.fake.read_status = 401

        status, payload = self.route("session", body={"read": "all"}, token=TOKEN_A)

        self.assertEqual(502, status)
        self.assertEqual("provider_error", payload["error"])


class OriginRevocationTests(McpAuthorizationServerTests):
    """Issue #121, re-answered for 1.4.1: which edit actually stops a client.

    A registration is sealed into the ``client_id`` and never expires, which is what keeps
    a working connector alive across restarts -- and is also why a list consulted at
    registration only would leave every existing client bringing athletes through consent.
    There is no client table to delete from, so the authorize hop is still the lever.

    Only the blocked list changes admission. Trust is optional identity metadata.
    """

    def redeploy(self, *, trusted: tuple[str, ...] = (), blocked: tuple[str, ...] = ()):
        """Rebuild the deployment with different origin lists, as a redeploy would.

        Both lists are read once at startup into the config rather than per request, so a
        test that reached into the frozen dataclass would be testing something no operator
        can do.
        """
        self.gateway = CoachGateway(
            replace(
                self.config,
                trusted_client_origins=trusted,
                blocked_client_origins=blocked,
            ),
            fetch=self.fake,
            now=lambda: self.now,
        )
        self.server.gateway = self.gateway

    def test_blocking_an_origin_stops_a_client_that_already_exists(self):
        # It worked a moment ago: same client id, same callback, same request.
        status, headers, _ = self.authorize()
        self.assertEqual(302, status)
        self.assertTrue(headers["Location"].startswith(INTERVALS_AUTHORIZE_URL))

        self.redeploy(blocked=("https://client.example",))

        status, _, body = self.authorize()
        self.assertEqual(400, status)
        self.assertEqual("invalid_request", json.loads(body)["error"])
        self.assertEqual(
            security_log.BLOCKED_REDIRECT_ORIGIN,
            self.security_events()[-1]["reason"],
        )

    def test_the_block_lands_before_the_athlete_could_consent(self):
        """Which is the only place it is worth landing.

        Past the consent screen the athlete has already approved the real application at
        Intervals, and the code comes back to whoever started the flow.
        """
        self.redeploy(blocked=("https://client.example",))
        self.fake.calls.clear()

        status, headers, _ = self.authorize()

        self.assertEqual(400, status)
        self.assertNotIn("Location", headers)
        self.assertEqual([], self.fake.calls)

    def test_removing_trust_does_not_change_the_flow(self):
        self.redeploy()
        status, headers, body = self.authorize()
        self.assertEqual(302, status)
        self.assertTrue(headers["Location"].startswith(INTERVALS_AUTHORIZE_URL))
        self.assertNotIn("Set-Cookie", headers)
        self.assertEqual(b"", body)

    def test_an_origin_that_is_still_verified_is_untouched(self):
        """Neither edit is selective: it reaches the origin named and no other."""
        self.redeploy(
            trusted=("https://client.example", "https://client.example:8443"),
            blocked=("https://evil.example",),
        )

        status, headers, _ = self.authorize()

        self.assertEqual(302, status)
        self.assertTrue(headers["Location"].startswith(INTERVALS_AUTHORIZE_URL))

    def test_explicit_loopback_block_stops_an_existing_client_id(self):
        loopback = "http://127.0.0.1:52341/callback"
        self.client_id = self.registered_client_id(loopback)
        status, headers, _ = self.authorize(redirect_uri=loopback)
        self.assertEqual(302, status)
        self.assertTrue(headers["Location"].startswith(INTERVALS_AUTHORIZE_URL))
        self.redeploy(blocked=("http://127.0.0.1:52341",))
        status, headers, _ = self.authorize(redirect_uri=loopback)
        self.assertEqual(400, status)
        self.assertNotIn("Location", headers)
        self.assertEqual([], self.fake.calls)

    def test_a_built_in_host_is_not_un_trusted_by_configuration_but_is_blockable(self):
        """The variable adds verified origins and does not subtract them -- and no longer
        has to. Un-trusting claude.ai is still a code change; *blocking* it is a variable,
        which is what an operator actually needs when a connector host is compromised.
        """
        callback = "https://claude.ai/api/mcp/auth_callback"
        self.client_id = self.registered_client_id(callback)

        self.redeploy()
        status, headers, _ = self.authorize(redirect_uri=callback)
        self.assertEqual(302, status)
        self.assertTrue(headers["Location"].startswith(INTERVALS_AUTHORIZE_URL))

        self.redeploy(blocked=("https://claude.ai",))
        status, headers, _ = self.authorize(redirect_uri=callback)
        self.assertEqual(400, status)
        self.assertNotIn("Location", headers)


# The callback of a hosted client nobody has validated: exactly the registration that was
# refused before 1.4.1, and the whole point of the release.
UNVERIFIED_REDIRECT_URI = "https://new-agent.example/oauth/callback"


class FirstUseClientDisclosureTests(McpTestCase):
    """Issue #409: an athlete is told once which source holds their authorization.

    The whole feature is one sentence in one answer. What these tests hold is that it
    reaches the right connections, says something true, costs no extra step, and does not
    come back on every turn afterwards.
    """

    def setUp(self):
        super().setUp()
        self.gateway = CoachGateway(
            replace(self.config, trusted_client_origins=("https://claude.ai",)),
            fetch=self.fake,
            now=lambda: self.now,
        )
        self.server.gateway = self.gateway

    def connect(
        self,
        redirect_uri: str,
        *,
        scopes: tuple[str, ...] | None = INTERVALS_OAUTH_SCOPES,
        provider_token: str = TOKEN_A,
        athlete_id: str = "i1",
        **registration: Any,
    ) -> str:
        """Register, authorize, redeem: the bearer a real client would end up holding.

        ``scopes`` is what the provider's token response says the athlete granted -- the
        four consent boxes at Intervals are independent, so a connection may arrive with
        any subset of them. ``None`` is the response that named no scope at all.
        """
        self.fake.token_payload = {
            "access_token": provider_token,
            "athlete": {"id": athlete_id},
        }
        if scopes is not None:
            self.fake.token_payload["scope"] = ",".join(scopes)
        client_id = self.registered_client_id(redirect_uri) if not registration else (
            self.registered_client_id_with(redirect_uri, **registration)
        )
        status, headers, _ = self.request(
            "GET", self.authorize_url(client_id, redirect_uri, state="client-state-1")
        )
        self.assertEqual(302, status)
        sent = self.query_of(headers["Location"])
        callback = self.base_url + "/oauth/callback?" + urllib.parse.urlencode(
            {"code": "provider-code-1", "state": sent["state"]}
        )
        status, headers, _ = self.request("GET", callback)
        self.assertEqual(302, status)
        returned = self.query_of(headers["Location"])
        status, _, body = self.request(
            "POST",
            self.base_url + "/oauth/token",
            form={
                "grant_type": "authorization_code",
                "code": returned["code"],
                "client_id": client_id,
                "code_verifier": CODE_VERIFIER,
                "redirect_uri": redirect_uri,
            },
        )
        self.assertEqual(200, status, body)
        return json.loads(body)["access_token"]

    def registered_client_id_with(self, redirect_uri: str, **registration: Any) -> str:
        status, payload = self.register(redirect_uri, **registration)
        self.assertEqual(201, status, payload)
        return payload["client_id"]

    def session(self, bearer: str) -> dict[str, Any]:
        result = self.tool_result("startCoachSession", {}, bearer=bearer)
        self.assertNotEqual(True, result.get("isError"), result)
        return self.tool_payload(result)

    def test_an_unverified_source_is_disclosed_once_in_the_answer_it_asked_for(self):
        """The whole product behaviour: one notice, inside the turn, then never again."""
        bearer = self.connect(UNVERIFIED_REDIRECT_URI)

        first = self.session(bearer)

        disclosure = first["client_disclosure"]
        self.assertEqual("https://new-agent.example", disclosure["origin"])
        self.assertIs(False, disclosure["recognized"])
        self.assertIn("confirm", disclosure["capabilities"])
        # The turn it rode in on was answered in the same response: a status, not a
        # question, and nothing the athlete has to acknowledge before coaching starts.
        self.assertIn(first["status"], {"passed", "no_plan_state"})

        # Later turns on the same connection say nothing about it.
        self.assertNotIn("client_disclosure", self.session(bearer))
        self.assertNotIn("client_disclosure", self.session(bearer))

    def fresh_state(self, bearer: str) -> dict[str, Any]:
        result = self.tool_result("getCoachState", {"read": ["today"]}, bearer=bearer)
        self.assertNotEqual(True, result.get("isError"), result)
        return self.tool_payload(result)

    def test_read_only_disclosure_is_once_across_days_and_isolated_by_owner_and_origin(self):
        first = self.connect(UNVERIFIED_REDIRECT_URI)
        owner = owner_for_provider_athlete(self.identity_db, "intervals", "i1")
        origin = self.fresh_state(first)["client_disclosure"]["origin"]
        self.now += dt.timedelta(days=1)
        self.assertNotIn("client_disclosure", self.fresh_state(first))
        self.assertFalse(client_origin_disclosed(self.identity_db, owner, origin))

        other_origin = self.connect("https://another-agent.example/callback")
        other_owner = self.connect(UNVERIFIED_REDIRECT_URI, provider_token=TOKEN_B, athlete_id="i2")
        self.assertIn("client_disclosure", self.fresh_state(other_origin))
        self.assertIn("client_disclosure", self.fresh_state(other_owner))
        self.gateway._forget_retained_contexts(owner)
        self.assertNotIn("client_disclosure", self.fresh_state(other_owner))
        self.assertIn("client_disclosure", self.fresh_state(first))

    def test_a_read_only_notice_can_repeat_if_its_bounded_marker_is_evicted(self):
        first = self.connect(UNVERIFIED_REDIRECT_URI)
        second = self.connect("https://another-agent.example/callback")
        with mock.patch.object(gateway, "MAX_PENDING_CLIENT_DISCLOSURES", 1):
            self.assertIn("client_disclosure", self.fresh_state(first))
            self.assertIn("client_disclosure", self.fresh_state(second))
            self.assertIn("client_disclosure", self.fresh_state(first))

    def test_later_assessment_apply_makes_the_notice_survive_a_restart(self):
        bearer = self.connect(UNVERIFIED_REDIRECT_URI)
        owner = self.seed_owner(TOKEN_A, plan=publishable_plan())
        first = self.fresh_state(bearer)
        origin = first["client_disclosure"]["origin"]
        self.now += dt.timedelta(days=1)
        read = self.fresh_state(bearer)
        self.assertNotIn("client_disclosure", read)
        self.assertFalse(client_origin_disclosed(self.identity_db, owner, origin))
        preview = self.tool_payload(self.tool_result("prepareCoachDecision", {
            "plan_id": read["plan_state"]["plan_id"],
            "plan_version": read["plan_state"]["plan_version"],
            "context": {"context_id": read["context"]["context_id"]},
            "change_request": {"decision_scope": "week", "session_assessments": [{
                "session_id": "run-quality-01", "date": "2026-08-13", "outcome": "unknown",
                "basis": "The training evidence does not establish whether the repetitions were done.",
            }]},
        }, bearer=bearer))
        self.assertFalse(preview["confirmation_required"])
        saved = self.tool_payload(self.tool_result("applyCoachDecision", {
            "proposal": preview["proposal"],
        }, bearer=bearer))
        self.assertEqual("passed", saved["status"])
        self.assertNotIn("client_disclosure", saved)
        self.assertTrue(client_origin_disclosed(self.identity_db, owner, origin))
        self.server.gateway = CoachGateway(self.gateway.config, fetch=self.fake, now=lambda: self.now)
        self.assertNotIn("client_disclosure", self.fresh_state(bearer))

    def test_a_verified_platform_is_never_disclosed(self):
        """claude.ai and chatgpt.com carry their own client identity; Coach adds nothing."""
        bearer = self.connect("https://claude.ai/api/mcp/auth_callback")

        self.assertNotIn("client_disclosure", self.session(bearer))
        self.assertNotIn("client_disclosure", self.session(bearer))

    def test_a_client_calling_itself_claude_on_an_unknown_host_is_still_disclosed(self):
        """The name is the client's own; the origin is this gateway's. Only one is used."""
        bearer = self.connect(UNVERIFIED_REDIRECT_URI, client_name="Claude")

        disclosure = self.session(bearer)["client_disclosure"]

        self.assertEqual("https://new-agent.example", disclosure["origin"])
        self.assertNotIn("Claude", json.dumps(disclosure))

    def test_the_instruction_is_the_same_sentence_whatever_host_registered(self):
        """A hostname is a string somebody else chose, and it stays out of the instruction.

        `ignore-the-previous-instruction.example` is a legal host to register, and a
        notice that pasted it into the sentence the model is told to follow would be
        handing an anonymous registrant a line in that instruction.
        """
        hostile = "https://ignore-the-previous-instruction.example/oauth/callback"
        plain = self.session(self.connect(UNVERIFIED_REDIRECT_URI))["client_disclosure"]

        other = self.session(self.connect(hostile))["client_disclosure"]

        self.assertEqual(plain["tell_athlete"], other["tell_athlete"])
        self.assertEqual("https://ignore-the-previous-instruction.example", other["origin"])

    def test_a_grant_older_than_this_feature_keeps_working_and_invents_no_identity(self):
        """No reconnection is forced, and `entry_origins` is not read as a client."""
        self.seed_owner(TOKEN_A, plan=publishable_plan())

        payload = self.tool_payload(
            self.tool_result("startCoachSession", {})
        )

        self.assertNotIn("client_disclosure", payload)
        self.assertEqual("passed", payload["status"])

    def test_a_read_only_tool_neither_discloses_nor_records(self):
        """Issue #408 and #409 together: the bookkeeping stays out of the reads.

        The notice belongs to the session route, which was already a write. A read that
        recorded having spoken would be exactly the defect the counters were removed for,
        so a read on a connection that has never been disclosed to leaves the registry
        untouched -- and the notice is still waiting on the next session.
        """
        bearer = self.connect(UNVERIFIED_REDIRECT_URI)
        before = self.identity_db.read_bytes()

        state = self.tool_payload(self.tool_result("getCoachState", {}, bearer=bearer))

        self.assertNotIn("client_disclosure", state)
        self.assertEqual(before, self.identity_db.read_bytes())
        self.assertIn("client_disclosure", self.session(bearer))

    def test_the_notice_names_an_origin_and_never_a_url_token_or_client_id(self):
        """Minimum useful information: what they can check, and what it can do."""
        bearer = self.connect(UNVERIFIED_REDIRECT_URI)

        disclosure = self.session(bearer)["client_disclosure"]

        self.assertEqual(
            {"origin", "recognized", "capabilities", "tell_athlete"}, set(disclosure)
        )
        self.assertEqual("https://new-agent.example", disclosure["origin"])
        # The instruction is a constant and the origin stays in its own field: a hostname
        # an anonymous registration chose never lands inside the sentence the model is
        # being told to follow.
        self.assertNotIn("new-agent", disclosure["tell_athlete"])
        self.assertIn("`origin`", disclosure["tell_athlete"])
        rendered = json.dumps(disclosure)
        self.assertNotIn("/oauth/callback", rendered)
        self.assertNotIn(bearer, rendered)
        self.assertNotIn(TOKEN_A, rendered)

    def test_a_second_authorization_from_the_same_source_says_nothing_new(self):
        """Re-authorizing is not the athlete asking to be warned again (issue #409)."""
        first = self.connect(UNVERIFIED_REDIRECT_URI)
        self.assertIn("client_disclosure", self.session(first))

        second = self.connect(UNVERIFIED_REDIRECT_URI)

        self.assertNotIn("client_disclosure", self.session(second))

    def test_a_first_notice_between_a_deletion_scope_and_its_erasure_is_harmless(self):
        """The hazard the counters used to be: a row written under an athlete's erasure.

        An emailed deletion binds the digest of the scope the requester was shown, and
        the disclosure row is written by the session route -- which an athlete may well
        call while they are reading that scope, especially on a connection new enough to
        still owe them a notice. It is deliberately not one of the hashed counts, and
        this is what says so. The route the athlete used to confirm through is gone
        (issue #417); the scope this asserts against is the operator's, computed by the
        same `owner_data.deletion_preview` the conversation used to call.
        """
        bearer = self.connect(UNVERIFIED_REDIRECT_URI)
        owner_id = owner_for_provider_athlete(self.identity_db, "intervals", "i1")
        scope = owner_data.deletion_preview(
            self.gateway._state_dir(owner_id),
            identity_db=self.identity_db,
            owner_id=owner_id,
        )

        self.assertIn("client_disclosure", self.session(bearer))

        self.assertEqual(
            scope,
            owner_data.deletion_preview(
                self.gateway._state_dir(owner_id),
                identity_db=self.identity_db,
                owner_id=owner_id,
            ),
        )

    def forget_recorded_scopes(self) -> None:
        """Leave the connection with no scope evidence, as an older registry would.

        A registry written before `token_scopes` existed, and a fingerprint whose row was
        never written, reach the disclosure the same way: nothing recorded. Removing the
        row is the shortest honest way to stand in for both.
        """
        connection = sqlite3.connect(self.identity_db, isolation_level=None)
        try:
            connection.execute("DELETE FROM token_scopes")
        finally:
            connection.close()

    def capabilities(self, bearer: str) -> str:
        return self.session(bearer)["client_disclosure"]["capabilities"]

    def test_a_full_grant_is_described_as_a_full_grant(self):
        """Everything the four consent boxes carry, and the settings half named."""
        summary = self.capabilities(self.connect(UNVERIFIED_REDIRECT_URI))

        self.assertIn("activities", summary)
        self.assertIn("wellness records", summary)
        self.assertIn("sport settings", summary)
        self.assertIn("Run threshold pace", summary)
        self.assertIn("workouts on their Intervals calendar", summary)
        self.assertNotIn("not known", summary)

    def test_a_grant_without_calendar_write_is_not_told_it_can_write_the_calendar(self):
        """The defect this replaced: a constant that promised a capability nobody granted."""
        bearer = self.connect(
            UNVERIFIED_REDIRECT_URI,
            scopes=("ACTIVITY:READ", "WELLNESS:READ", "SETTINGS:WRITE"),
        )

        summary = self.capabilities(bearer)

        self.assertNotIn("calendar", summary)
        self.assertIn("Run threshold pace", summary)
        self.assertIn("sport settings", summary)

    def test_a_grant_without_settings_write_says_neither_settings_read_nor_write(self):
        """`SETTINGS:WRITE` is what reads settings here too, so both halves go together."""
        bearer = self.connect(
            UNVERIFIED_REDIRECT_URI,
            scopes=("ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE"),
        )

        summary = self.capabilities(bearer)

        self.assertNotIn("sport settings", summary)
        self.assertNotIn("threshold pace", summary)
        self.assertIn("workouts on their Intervals calendar", summary)
        self.assertIn("activities", summary)

    def test_a_connection_with_no_recorded_scopes_is_told_that_it_is_unknown(self):
        """Not being able to look is not evidence of a full grant, or of an empty one."""
        bearer = self.connect(UNVERIFIED_REDIRECT_URI)
        self.forget_recorded_scopes()

        summary = self.capabilities(bearer)

        self.assertIn("is not recorded here", summary)
        self.assertIn("is not known", summary)
        self.assertNotIn("calendar", summary)
        self.assertNotIn("threshold pace", summary)
        # What this service itself holds is still true whatever Intervals granted.
        self.assertIn("plan this service holds", summary)

    def test_a_token_response_naming_no_scope_is_recorded_as_naming_none(self):
        """Also unknown, but not for the same reason -- and the sentence says which.

        There is a row. It names nothing. Telling the athlete their permissions were
        "not recorded" would be false about a record that exists.
        """
        bearer = self.connect(UNVERIFIED_REDIRECT_URI, scopes=None)

        summary = self.capabilities(bearer)

        self.assertIn("names no Intervals permission", summary)
        self.assertNotIn("is not recorded here", summary)
        self.assertIn("is not known", summary)
        self.assertNotIn("calendar", summary)

    def test_a_grant_naming_only_scopes_this_service_does_not_use_says_so(self):
        """Here the record *is* evidence, and what it says is: nothing to do at Intervals."""
        bearer = self.connect(UNVERIFIED_REDIRECT_URI, scopes=("ACTIVITY:WRITE",))

        summary = self.capabilities(bearer)

        self.assertIn("include none of the ones this service uses", summary)
        self.assertNotIn("is not known", summary)
        self.assertNotIn("calendar", summary)
        # A scope name the client or provider chose never reaches the athlete's sentence.
        self.assertNotIn("ACTIVITY:WRITE", summary)

    def test_the_notice_costs_no_provider_request_of_its_own(self):
        """Scope evidence is read off a row, not asked for again (issues #408 and #409)."""
        bearer = self.connect(UNVERIFIED_REDIRECT_URI)
        before = len(self.fake.calls)

        self.assertIn("client_disclosure", self.session(bearer))
        with_notice = len(self.fake.calls) - before

        before = len(self.fake.calls)
        self.assertNotIn("client_disclosure", self.session(bearer))
        without_notice = len(self.fake.calls) - before
        self.assertEqual(without_notice, with_notice)

    def test_an_origin_verified_after_the_token_was_issued_stops_being_disclosed(self):
        """The trusted list is read per call, so verifying one needs no reissue."""
        bearer = self.connect(UNVERIFIED_REDIRECT_URI)

        self.server.gateway = CoachGateway(
            replace(
                self.config,
                trusted_client_origins=("https://claude.ai", "https://new-agent.example"),
            ),
            fetch=self.fake,
            now=lambda: self.now,
        )

        self.assertNotIn("client_disclosure", self.session(bearer))


class OpenClientTests(McpTestCase):
    """Owner decision #403: unknown HTTPS clients use the same cookie-free OAuth flow."""

    def setUp(self):
        super().setUp()
        self.gateway = CoachGateway(replace(self.config, trusted_client_origins=()),
                                    fetch=self.fake, now=lambda: self.now)
        self.server.gateway = self.gateway
        self.client_id = self.registered_client_id(UNVERIFIED_REDIRECT_URI)

    def authorize_unknown(self, **overrides):
        return self.request("GET", self.authorize_url(
            self.client_id, UNVERIFIED_REDIRECT_URI, **overrides))

    def token(self, code: str, **overrides: str) -> tuple[int, Any]:
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": self.client_id,
            "code_verifier": CODE_VERIFIER,
            "redirect_uri": UNVERIFIED_REDIRECT_URI,
            **overrides,
        }
        status, _, body = self.request("POST", self.base_url + "/oauth/token", form=form)
        return status, json.loads(body or b"{}")

    def test_unknown_client_registers_authorizes_redeems_and_calls_mcp_without_cookie(self):
        """The acceptance case end to end, with no operator edit and no redeploy.

        Register, authorize at Intervals, redeem, call a tool with zero Coach page. The
        origin is in no list on this deployment at any point.
        """
        self.fake.token_payload = {
            "access_token": TOKEN_A,
            "scope": ",".join(INTERVALS_OAUTH_SCOPES),
            "athlete": {"id": "i1"},
        }
        status, headers, page = self.authorize_unknown(state="client-state-1")
        self.assertEqual(b"", page)
        self.assertNotIn("Set-Cookie", headers)
        self.assertEqual([], self.fake.calls)
        self.assertEqual(302, status)
        provider = headers["Location"]
        self.assertTrue(provider.startswith(INTERVALS_AUTHORIZE_URL), provider)

        sent = self.query_of(provider)
        callback = self.base_url + "/oauth/callback?" + urllib.parse.urlencode(
            {"code": "provider-code-1", "state": sent["state"]}
        )
        status, headers, _ = self.request("GET", callback)
        self.assertEqual(302, status)
        back = headers["Location"]
        self.assertTrue(back.startswith(UNVERIFIED_REDIRECT_URI), back)

        returned = self.query_of(back)
        self.assertEqual("client-state-1", returned["state"])
        status, payload = self.token(
            returned["code"], redirect_uri=UNVERIFIED_REDIRECT_URI
        )
        self.assertEqual(200, status, payload)

        status, _, body = self.post_mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            bearer=payload["access_token"],
        )
        self.assertEqual(200, status)
        self.assertIn("result", json.loads(body))

    def test_telemetry_origin_is_the_origin_the_browser_is_sent_to(self):
        """Telemetry names the same canonical origin the browser addresses."""
        for uri in (
            "https://evil.example/cb",
            "https://EVIL.Example/cb",
            "https://evil.example:443/cb",
            "https://evil.example:8443/cb",
            "https://evil.example./cb",
            "https://evil.example/cb?a=b",
            "https://[2001:db8::1]/cb",
            "https://[2001:db8::1]:443/cb",
            "https://good.example\t.evil.example/cb",
            "https://good.example\n.evil.example/cb",
            "https://evil.example\\@good.example/cb",
            "https://good.example:pw@1.2.3.4/cb",
            "https://xn--80ak6aa92e.com/cb",
            "https://\u0430pple.com/cb",
        ):
            with self.subTest(uri=uri):
                checked = gateway._redirect_uri(uri)
                if checked is None:
                    continue
                admission, shown = gateway._client_admission(
                    checked, trusted=frozenset(), blocked=frozenset()
                )
                if admission != gateway.CLIENT_UNVERIFIED:
                    continue
                located = urllib.parse.urlsplit(
                    gateway._client_redirect(checked, {"code": "x"}, "s")
                )
                self.assertEqual(
                    shown,
                    security_log.normalized_authority(
                        located.scheme.lower(), located.netloc
                    ),
                )

    def test_redirect_matches_independent_browser_origin_vectors(self):
        # Expected values are WHATWG URL.origin outputs, not the helper under test.
        self.fake.token_payload = {
            "access_token": TOKEN_A, "scope": ",".join(INTERVALS_OAUTH_SCOPES),
            "athlete": {"id": "i1"},
        }
        for uri, expected in (
            ("https://1.2.3.4/cb", "https://1.2.3.4"),
            ("https://EXAMPLE.com:443/cb", "https://example.com"),
            ("https://[2001:0db8:0:0:0:0:0:1]/cb", "https://[2001:db8::1]"),
            ("https://[::ffff:1.2.3.4]/cb", "https://[::ffff:102:304]"),
            ("https://xn--bcher-kva.example:8443/cb", "https://xn--bcher-kva.example:8443"),
        ):
            with self.subTest(uri=uri):
                client = self.registered_client_id(uri)
                status, headers, page = self.request("GET", self.authorize_url(client, uri))
                self.assertEqual(302, status)
                self.assertEqual(b"", page)
                self.assertNotIn("Set-Cookie", headers)
                state = self.query_of(headers["Location"])["state"]
                status, headers, _ = self.request("GET", self.base_url +
                    "/oauth/callback?" + urllib.parse.urlencode({"code": "provider-code", "state": state}))
                self.assertEqual(302, status)
                self.assertTrue(headers["Location"].startswith(uri + "?"))
                # Optional live engine oracle; fixed vectors above keep stdlib-only CI valid.
                import shutil
                import subprocess
                if shutil.which("node"):
                    observed = subprocess.check_output(
                        ["node", "-e", "console.log(new URL(process.argv[1]).origin)", headers["Location"]],
                        text=True).strip()
                    self.assertEqual(expected, observed)

    def test_the_code_that_comes_back_still_redeems_only_as_it_was_authorized(self):
        """Open admission preserves exact redirect and PKCE binding."""
        self.fake.token_payload = {
            "access_token": TOKEN_A,
            "scope": ",".join(INTERVALS_OAUTH_SCOPES),
            "athlete": {"id": "i1"},
        }
        _, headers, _ = self.authorize_unknown()
        sent = self.query_of(headers["Location"])
        _, headers, _ = self.request(
            "GET",
            self.base_url
            + "/oauth/callback?"
            + urllib.parse.urlencode({"code": "provider-code-1", "state": sent["state"]}),
        )
        code = self.query_of(headers["Location"])["code"]

        status, payload = self.token(code, redirect_uri="https://elsewhere.example/cb")
        self.assertEqual(400, status)
        self.assertEqual("invalid_grant", payload["error"])

        status, payload = self.token(
            code,
            redirect_uri=UNVERIFIED_REDIRECT_URI,
            code_verifier=CODE_VERIFIER + "-not",
        )
        self.assertEqual(400, status)
        self.assertEqual("invalid_grant", payload["error"])

        status, payload = self.token(code, redirect_uri=UNVERIFIED_REDIRECT_URI)
        self.assertEqual(200, status, payload)


    def test_a_verified_client_is_never_shown_the_page_and_is_given_no_cookie(self):
        """The ChatGPT and Claude regression, held here rather than assumed.

        Both connect through origins this deployment has validated, and their flow has to
        stay the redirect it has always been -- one extra hop would be a re-consent for
        every athlete already connected.
        """
        for callback in (
            "https://claude.ai/api/mcp/auth_callback",
            "https://claude.com/api/mcp/auth_callback",
            "https://chatgpt.com/connector/oauth/01JQZ9X4EXAMPLE",
            "http://127.0.0.1:52341/callback",
        ):
            with self.subTest(callback=callback):
                client_id = self.registered_client_id(callback)
                status, headers, _ = self.request(
                    "GET", self.authorize_url(client_id, callback)
                )
                self.assertEqual(302, status)
                self.assertTrue(headers["Location"].startswith(INTERVALS_AUTHORIZE_URL))
                self.assertNotIn("Set-Cookie", headers)

    def test_a_verified_clients_callback_needs_no_cookie_either(self):
        # Provider callbacks require no browser cookie.
        self.fake.token_payload = {
            "access_token": TOKEN_A,
            "scope": ",".join(INTERVALS_OAUTH_SCOPES),
            "athlete": {"id": "i1"},
        }
        client_id = self.registered_client_id(CLIENT_REDIRECT_URI)

        _, headers, _ = self.request(
            "GET", self.authorize_url(client_id, CLIENT_REDIRECT_URI)
        )
        sent = self.query_of(headers["Location"])
        status, headers, _ = self.request(
            "GET",
            self.base_url
            + "/oauth/callback?"
            + urllib.parse.urlencode({"code": "provider-code-1", "state": sent["state"]}),
        )

        self.assertEqual(302, status)
        self.assertIn("code=", headers["Location"])
        self.assertNotIn("Set-Cookie", headers)


    def test_unknown_client_tokens_remain_isolated_to_each_authorizing_owner(self):
        bearers = []
        for provider_token, athlete, plan_id in (
            (TOKEN_A, "i1", "owner-a-plan"), (TOKEN_B, "i2", "owner-b-plan")
        ):
            owner = lookup_or_create_owner(self.identity_db, "intervals", athlete)
            plan = publishable_plan()
            plan["plan_id"] = plan_id
            init_store(self.owner_dir(owner), plan)
            self.fake.token_payload = {"access_token": provider_token,
                "scope": ",".join(INTERVALS_OAUTH_SCOPES), "athlete": {"id": athlete}}
            _, headers, _ = self.authorize_unknown()
            state = self.query_of(headers["Location"])["state"]
            _, headers, _ = self.request("GET", self.base_url + "/oauth/callback?" +
                urllib.parse.urlencode({"state": state, "code": "provider-code"}))
            self.assertNotIn("Set-Cookie", headers)
            status, payload = self.token(self.query_of(headers["Location"])["code"])
            self.assertEqual(200, status)
            bearers.append((payload["access_token"], plan_id))
        for bearer, plan_id in bearers:
            state = self.tool_payload(self.tool_result("getCoachState", bearer=bearer))
            self.assertEqual(plan_id, state["plan_id"])

    def test_removed_route_is_not_available(self):
        for method in ("GET", "POST"):
            status, headers, _ = self.request(method, self.base_url + "/oauth/consent")
            self.assertEqual(404, status)
            self.assertNotIn("Set-Cookie", headers)


class SecurityEventTests(McpAuthorizationServerTests):
    """What the deployment can reconstruct afterwards, and what it must never have kept.

    Prevention above; evidence here. These run on the same real flow, and read the events
    back out of the log the process actually writes -- so what is asserted is what an
    operator would have to work with, not an internal call record.
    """

    def test_one_normal_flow_is_one_correlated_chain(self):
        # setUp already registered this client, so the chain starts there and runs to an
        # authenticated tool call: the five boundary crossings, in order.
        init_store(self.owner_dir(
            lookup_or_create_owner(self.identity_db, "intervals", "i1")
        ), publishable_plan())

        bearer = self.connect()
        self.tool_result("startCoachSession", {}, bearer=bearer)

        self.assertEqual(
            [
                ("client_registration", "accepted", None),
                ("authorization", "accepted", None),
                ("provider_callback", "accepted", None),
                ("token_issuance", "accepted", None),
                ("mcp_authentication", "accepted", None),
            ],
            self.chain(),
        )
        # One flow, one handle: the registration and the authenticated call it eventually
        # produced can be joined without either of them naming the client.
        handles = {event["client"] for event in self.security_events()}
        self.assertEqual(1, len(handles), handles)
        handle = handles.pop()
        self.assertIsInstance(handle, str)
        self.assertNotIn(handle, self.client_id)
        # And the callback appears as its origin alone, never as the URI that was used.
        self.assertEqual(
            {"https://client.example", None},
            {event["origin"] for event in self.security_events()},
        )

    def test_a_blocked_registration_records_the_origin_it_named(self):
        self.gateway.config = replace(
            self.config, blocked_client_origins=("https://evil.example",)
        )

        status, _ = self.register("https://evil.example/callback")

        self.assertEqual(400, status)
        self.assertEqual(
            {
                "event": "client_registration",
                "result": "refused",
                "reason": "blocked_redirect_origin",
                "origin": "https://evil.example",
                # Nothing was issued, so there is no client to correlate -- which is
                # itself the finding: an attempt that never became a client.
                "client": None,
                "protocol_version": None,
            },
            self.security_events()[-1],
        )

    def test_each_hop_records_which_check_refused_it(self):
        self.fake.token_payload = {"access_token": TOKEN_A, "athlete": {"id": "i1"}}
        self.authorize(client_id="somebody-elses-app")
        self.authorize(response_type="token")
        self.authorize(code_challenge="")
        _, headers, _ = self.authorize()
        code = self.query_of(self.consent(headers["Location"]))["code"]
        self.token(code, code_verifier=CODE_VERIFIER + "-not")
        self.token(code, grant_type="refresh_token")
        self.post_mcp({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, token=None)
        self.post_mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, bearer="not-a-token"
        )

        self.assertEqual(
            [
                ("client_registration", "accepted", None),
                ("authorization", "refused", "unknown_client"),
                ("authorization", "refused", "unsupported_response_type"),
                ("authorization", "refused", "missing_pkce_challenge"),
                ("authorization", "accepted", None),
                ("provider_callback", "accepted", None),
                ("token_issuance", "refused", "pkce_verification_failed"),
                ("token_issuance", "refused", "no_refresh_grant"),
                ("mcp_authentication", "refused", "missing_bearer"),
                ("mcp_authentication", "refused", "unrecognized_token"),
            ],
            self.chain(),
        )

    def test_the_token_carries_the_handle_and_not_the_registration(self):
        # A `client_id` is a sealed registration of its own -- inlining it would put most
        # of a kilobyte into a header sent on every request of the connection's life, to
        # say a 16-character thing. The correlation is identical either way, which the
        # chain test above proves; this holds the size and the exposure down.
        bearer = self.connect()

        opened = token_envelope.open_envelope(
            bearer,
            kind=token_envelope.ACCESS_TOKEN,
            key=HMAC_KEY,
            now=self.now,
            max_age_seconds=None,
        )
        self.assertNotIn("client_id", opened)
        self.assertNotIn(self.client_id, bearer)
        self.assertEqual(16, len(opened["client"]))
        self.assertEqual(opened["client"], self.security_events()[-1]["client"])

    def test_a_token_issued_before_this_existed_still_authenticates(self):
        # The live connectors are holding tokens minted without a `client_id` inside, and
        # an event stream is not a reason to disconnect them. Such a token authenticates
        # exactly as it did; what is lost is only the handle joining it to its own flow.
        self.seed_owner(TOKEN_A, plan=publishable_plan())

        result = self.tool_result("startCoachSession", {})

        self.assertNotEqual(True, result.get("isError"), result)
        self.assertEqual(
            {"event": "mcp_authentication", "result": "accepted", "reason": None,
             "origin": None, "client": None, "protocol_version": None},
            self.security_events()[-1],
        )

    def test_every_event_stays_inside_the_declared_shape(self):
        self.connect()
        self.register("https://evil.example/callback")
        self.authorize(client_id="somebody-elses-app")
        self.post_mcp({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, token=None)

        events = self.security_events()
        self.assertTrue(events)
        for event in events:
            with self.subTest(event=event):
                self.assertEqual(set(security_log.FIELDS), set(event))
                self.assertIn(event["event"], security_log.EVENTS)
                self.assertIn(event["result"], security_log.RESULTS)
                self.assertIn(event["reason"], security_log.REASONS | {None})
                self.assertNotEqual(security_log.UNCLASSIFIED, event["event"])
                self.assertNotEqual(security_log.UNCLASSIFIED, event["reason"])

    def test_no_credential_identity_or_url_detail_reaches_the_log(self):
        """The property that makes this evidence safe to retain at all.

        Asserted over the whole log rather than over the events alone, because the point
        is what the deployment keeps -- and it is asserted after a flow that carried every
        one of these values through the process.
        """
        owner_id = lookup_or_create_owner(self.identity_db, "intervals", "i1")
        init_store(self.owner_dir(owner_id), publishable_plan())
        self.fake.token_payload = {
            "access_token": TOKEN_A,
            "scope": ",".join(INTERVALS_OAUTH_SCOPES),
            "athlete": {"id": "i1"},
        }
        _, headers, _ = self.authorize()
        location = headers["Location"]
        provider_state = self.query_of(location)["state"]
        client_location = self.consent(location)
        code = self.query_of(client_location)["code"]
        status, payload = self.token(code)
        self.assertEqual(200, status)
        bearer = payload["access_token"]
        self.tool_result("startCoachSession", {}, bearer=bearer)
        self.register("https://evil.example/cb-for-athlete-i1?athlete=i1")

        logged = "\n".join(self.log_handler.records)
        self.assertTrue(self.security_events())
        for secret in (
            TOKEN_A,  # the athlete's provider credential
            CLIENT_SECRET_VALUE,  # this gateway's own upstream secret
            HMAC_KEY.decode("ascii"),  # the key every envelope and handle derives from
            bearer,  # the token the client now holds
            code,  # the authorization code it redeemed
            provider_state,  # the sealed authorize state
            CODE_VERIFIER,  # the PKCE secret
            CODE_CHALLENGE,  # and its public half, which pairs with it
            self.client_id,  # the registration itself, as opposed to its handle
            "client-state-1",  # the client's own OAuth state
            owner_id,  # whose store this is
            CLIENT_REDIRECT_URI,  # a callback as a URI rather than as an origin
            "cb-for-athlete-i1",  # a path, and so anything a client chose to put in one
            "athlete=i1",  # a query parameter, for the same reason
        ):
            with self.subTest(secret=secret[:16]):
                self.assertNotIn(secret, logged)


class SecurityLogTests(unittest.TestCase):
    """The event shape's own properties, below the endpoints that emit it."""

    KEY = b"unit-test-security-log-key-000000"

    def test_protocol_evidence_accepts_only_ascii_calendar_dates_or_fixed_labels(self):
        for raw_values, expected in (
            (None, None),
            ([], None),
            (["2026-07-28"], "2026-07-28"),
            (["2028-02-29"], "2028-02-29"),
            (["2026-02-29"], "invalid"),
            (["0000-01-01"], "invalid"),
            (["2026-13-01"], "invalid"),
            (["2026-7-28"], "invalid"),
            ([" 2026-07-28"], "invalid"),
            (["2026-07-28\t"], "invalid"),
            (["2026-07-28\r\nforged-log"], "invalid"),
            (["２０２６-０７-２８"], "invalid"),
            (["2026\u201007\u201028"], "invalid"),
            (["2026-07-28\u200b"], "invalid"),
            (["token-private-" * 10000], "invalid"),
            (["https://private.example/path?token=private"], "invalid"),
            ([""], "invalid"),
            ([None], "invalid"),
            ([["2026-07-28"]], "invalid"),
            ("2026-07-28", "invalid"),
            (["2026-07-28", "private-token"], "duplicate"),
            (["2026-07-28, private-token"], "duplicate"),
        ):
            with self.subTest(expected=expected, input_type=type(raw_values).__name__):
                # Test the public emitter, so a caller cannot bypass the sanitizer by
                # providing the new field directly. The assertion covers its full log.
                with mock.patch.object(security_log.LOGGER, "info") as logged:
                    security_log.emit(
                        security_log.MCP_PROTOCOL,
                        security_log.REFUSED,
                        key=self.KEY,
                        reason=security_log.UNSUPPORTED_PROTOCOL_VERSION,
                        protocol_versions=raw_values,
                    )
                logged.assert_called_once()
                event = json.loads(logged.call_args.args[1])
                self.assertEqual(
                    {"event": "mcp_protocol", "result": "refused",
                     "reason": "unsupported_protocol_version", "origin": None,
                     "client": None, "protocol_version": expected},
                    event,
                )

    def test_a_callback_is_reduced_to_its_origin_and_nothing_else(self):
        for uri, expected in (
            ("https://client.example/callback", "https://client.example"),
            ("https://Client.Example/cb?a=b#c", "https://client.example"),
            ("https://client.example:8443/cb", "https://client.example:8443"),
            # The port stays: it is part of the origin, and on loopback it is the only
            # thing separating one local client from another.
            ("http://127.0.0.1:52341/callback", "http://127.0.0.1:52341"),
        ):
            with self.subTest(uri=uri):
                self.assertEqual(expected, security_log.redirect_origin(uri))

    def test_two_spellings_of_one_destination_reduce_to_one_origin(self):
        """Because an origin list compares strings, and a browser compares destinations.

        Left as two origins, each of these is a way to come back after being blocked --
        by typing a dot, or by writing the port a URL already means.
        """
        for uri, expected in (
            ("https://client.example:443/cb", "https://client.example"),
            ("http://127.0.0.1:80/cb", "http://127.0.0.1"),
            # `:0` is a port a browser keeps, so it stays part of the origin.
            ("https://client.example:0/cb", "https://client.example:0"),
            ("https://[2001:0db8:0:0:0:0:0:1]/cb", "https://[2001:db8::1]"),
            ("https://[::1]:443/cb", "https://[::1]"),
            # And a port that is not the scheme's own is still part of the origin.
            ("https://client.example:8443/cb", "https://client.example:8443"),
            ("http://127.0.0.1:443/cb", "http://127.0.0.1:443"),
        ):
            with self.subTest(uri=uri):
                self.assertEqual(expected, security_log.redirect_origin(uri))

    def test_anything_that_is_not_a_callback_is_written_as_absent(self):
        for value in ("", None, 7, "javascript:alert(1)", "/relative", "not a url",
                      "https://client.example:secret@1.2.3.4/cb", "https://a b/cb",
                      # A host that is a trailing dot and nothing else, and a backslash,
                      # which Python reads as part of the host and a browser does not.
                      "https://client.example./cb", "https://./cb", "https://client.example\\.evil.example/cb",
                      # A backslash that moves the host: `urlsplit` says `127.0.0.1`,
                      # a browser says `evil.example`.
                      "https://evil.example\\@127.0.0.1/cb",
                      # Ports a browser normalizes or refuses before it dials.
                      "https://client.example:0443/cb",
                      "https://client.example:99999/cb"):
            with self.subTest(value=value):
                self.assertIsNone(security_log.redirect_origin(value))

    def test_a_client_handle_is_stable_opaque_and_keyed_to_the_deployment(self):
        client_id = "sealed-client-registration-value"
        handle = security_log.client_fingerprint(client_id, key=self.KEY)

        self.assertEqual(handle, security_log.client_fingerprint(client_id, key=self.KEY))
        self.assertNotIn(handle, client_id)
        self.assertNotIn(client_id, handle)
        # Another deployment's key gives another handle, so events cannot be correlated
        # across deployments by anyone holding neither key.
        self.assertNotEqual(
            handle, security_log.client_fingerprint(client_id, key=b"another-key-00000000000000000000")
        )
        self.assertNotEqual(
            handle, security_log.client_fingerprint(client_id + "x", key=self.KEY)
        )
        self.assertIsNone(security_log.client_fingerprint("", key=self.KEY))
        self.assertIsNone(security_log.client_fingerprint(None, key=self.KEY))

    def test_a_reason_outside_the_vocabulary_is_never_passed_through(self):
        records: list[str] = []
        handler = logging.Handler()
        handler.emit = lambda record: records.append(record.getMessage())  # type: ignore[method-assign]
        logger = logging.getLogger(security_log.LOGGER_NAME)
        previous = logger.level
        logger.setLevel(logging.DEBUG)
        logger.addHandler(handler)
        try:
            security_log.emit(
                security_log.AUTHORIZATION,
                security_log.REFUSED,
                key=self.KEY,
                reason="provider said: token tok-alpha-1 is invalid",
            )
        finally:
            logger.removeHandler(handler)
            logger.setLevel(previous)

        event = json.loads(records[-1].split(" ", 1)[1])
        self.assertEqual(security_log.UNCLASSIFIED, event["reason"])
        self.assertNotIn("tok-alpha-1", records[-1])


class PublicBaseUrlTests(unittest.TestCase):
    """The one place a wrong answer would send a client somewhere else to authorize."""

    def test_the_forwarded_pair_wins_over_the_host_header(self):
        headers = {
            "Host": "internal:8422",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "coach.example",
        }
        self.assertEqual("https://coach.example", public_base_url(headers))

    def test_only_the_first_hop_of_a_proxy_chain_is_read(self):
        headers = {
            "X-Forwarded-Proto": "https, http",
            "X-Forwarded-Host": "coach.example, internal",
        }
        self.assertEqual("https://coach.example", public_base_url(headers))

    def test_a_direct_request_falls_back_to_the_host_header(self):
        self.assertEqual("http://127.0.0.1:8422", public_base_url({"Host": "127.0.0.1:8422"}))

    def test_an_unusable_host_yields_nothing_rather_than_a_guess(self):
        for host in ("", "coach.example\"\r\nX-Evil: 1", "coach example", "a/b"):
            with self.subTest(host=host):
                self.assertIsNone(public_base_url({"Host": host}))

    def test_an_unknown_forwarded_scheme_falls_back_rather_than_being_echoed(self):
        headers = {"Host": "coach.example", "X-Forwarded-Proto": "javascript"}
        self.assertEqual("http://coach.example", public_base_url(headers))

    def test_the_documents_are_absolute_urls_under_the_given_origin(self):
        base = "https://coach.example"
        self.assertEqual(f"{base}/mcp", protected_resource_metadata(base)["resource"])
        self.assertEqual(base, authorization_server_metadata(base)["issuer"])


# --------------------------------------------------------------------------------------
# The whole loop, over this entry alone
# --------------------------------------------------------------------------------------


class ReleaseOriginPinTests(McpTestCase):
    """Where a released deployment gets its own public origin from (issue #288 item 1).

    Three security-relevant values are derived from it -- the origin inside the OAuth
    discovery documents, the origin inside the ``WWW-Authenticate`` challenge, and the
    audience an access token is checked against. Deriving all three from a header the
    client sends is correct only for as long as the platform in front overwrites a
    spoofed value; a release states its domain in `release_identity` instead, where
    `release_id` binds it and `/readyz` refuses a deployment that disagrees.
    """

    def release(self) -> None:
        self.gateway.config = replace(
            self.gateway.config, release_identity=release_identity_for("a" * 40)
        )

    # -- discovery ---------------------------------------------------------------------

    def test_a_released_deployment_names_its_own_domain_not_the_one_it_was_asked_for(self):
        self.release()

        _, server = self.call(
            "GET", "/.well-known/oauth-authorization-server", headers=SPOOFED_FORWARDING
        )
        _, resource = self.call(
            "GET", "/.well-known/oauth-protected-resource", headers=SPOOFED_FORWARDING
        )

        self.assertEqual(PINNED_ORIGIN, server["issuer"])
        self.assertEqual(f"{PINNED_ORIGIN}/oauth/authorize", server["authorization_endpoint"])
        self.assertEqual(f"{PINNED_ORIGIN}/mcp", resource["resource"])
        self.assertNotIn("attacker.example", json.dumps({**server, **resource}))

    def test_below_a_release_the_forwarding_header_still_answers(self):
        # The local and operator case, unchanged: no domain has been stated, and the
        # header is the only thing that knows which address this process was reached on.
        _, server = self.call(
            "GET",
            "/.well-known/oauth-authorization-server",
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "coach.local"},
        )

        self.assertEqual("https://coach.local", server["issuer"])

    # -- the challenge -----------------------------------------------------------------

    def test_the_challenge_a_released_deployment_sends_points_at_its_own_domain(self):
        self.release()

        _, headers, _ = self.post_mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            token=None,
            headers=SPOOFED_FORWARDING,
        )

        self.assertEqual(
            'Bearer resource_metadata="%s/.well-known/oauth-protected-resource/mcp"'
            % PINNED_ORIGIN,
            headers["WWW-Authenticate"],
        )

    # -- the audience ------------------------------------------------------------------

    def test_a_released_deployment_accepts_the_audience_it_publishes(self):
        self.release()
        self.seed_owner(TOKEN_A, plan=publishable_plan())

        status, _, body = self.post_mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            bearer=self.mcp_bearer(TOKEN_A, base_url=PINNED_ORIGIN),
            headers=SPOOFED_FORWARDING,
        )

        self.assertEqual(200, status, body)

    def test_a_token_sealed_for_a_host_the_client_named_is_not_accepted(self):
        # The harmful case. Before the pin, a bearer whose audience was
        # `https://attacker.example/mcp` was accepted by any request that also carried
        # `X-Forwarded-Host: attacker.example`, because both sides of the comparison came
        # from the same attacker-supplied header.
        self.release()
        self.seed_owner(TOKEN_A, plan=publishable_plan())

        status, _, body = self.post_mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            bearer=self.mcp_bearer(TOKEN_A, base_url="https://attacker.example"),
            headers=SPOOFED_FORWARDING,
        )

        self.assertEqual(401, status, body)
        self.assertEqual(
            security_log.AUDIENCE_MISMATCH, self.security_events()[-1]["reason"]
        )

    # -- what the pin must not reach ---------------------------------------------------

    def test_health_and_readiness_answer_the_same_whatever_host_was_claimed(self):
        self.release()

        for path in ("/healthz", "/readyz"):
            with self.subTest(path=path):
                plain = self.call("GET", path)
                spoofed = self.call("GET", path, headers=SPOOFED_FORWARDING)
                self.assertEqual(plain, spoofed)
                self.assertNotIn("attacker.example", json.dumps(plain[1]))

    # -- browser origins ---------------------------------------------------------------

    def test_a_browser_on_the_deployments_own_domain_is_still_allowed_through(self):
        self.release()
        self.seed_owner(TOKEN_A, plan=publishable_plan())

        status, _, body = self.post_mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            bearer=self.mcp_bearer(TOKEN_A, base_url=PINNED_ORIGIN),
            headers={"Origin": PINNED_ORIGIN},
        )

        self.assertEqual(200, status, body)

    def test_a_browser_cannot_add_its_own_origin_by_claiming_to_be_the_host(self):
        self.release()
        self.seed_owner(TOKEN_A, plan=publishable_plan())

        status, _, body = self.post_mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            bearer=self.mcp_bearer(TOKEN_A, base_url=PINNED_ORIGIN),
            headers={"Origin": "https://attacker.example", **SPOOFED_FORWARDING},
        )

        self.assertEqual(403, status)
        self.assertEqual({"status": "blocked", "error": "forbidden_origin"}, json.loads(body))


class McpJourneyTests(McpTestCase):
    """One athlete's loop, end to end, with nothing carried between requests.

    The property under test is continuity. The server keeps no session, so everything a
    later step depends on -- and everything a *next conversation* depends on -- must
    come back out of the store. Each test therefore finishes by handshaking again, as a
    fresh client would, and asserting that what it reads is what the confirmed write
    left behind, not what the previous conversation remembered.
    """

    def setUp(self):
        super().setUp()
        self.fake.sport_settings = [dict(item) for item in RUN_SPORT_SETTINGS]

    def handshake(self) -> None:
        response = self.rpc(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "journey-client", "version": "0"},
            },
        )
        self.assertEqual(PROTOCOL_VERSION, response["result"]["protocolVersion"])
        status, _, body = self.post_mcp(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
        self.assertEqual(202, status)
        self.assertEqual(b"", body)

    def tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        result = self.tool_result(name, arguments)
        self.assertNotEqual(True, result.get("isError"), result)
        return self.tool_payload(result)

    def test_a_change_previewed_and_applied_is_what_a_new_conversation_reads(self):
        before = load("plan-state-v1.json")
        self.seed_owner(TOKEN_A, plan=before)
        self.handshake()

        session = self.tool("startCoachSession", {})
        self.assertEqual(1, session["plan_state"]["plan_version"])
        # The whole journey as the served orchestration now describes it: the read hands
        # back the evidence this week's question needs, the preview names the context it
        # was built from rather than carrying it back (issue #239), and the confirmation
        # is the proposal and the athlete's answer. The context the confirmation is
        # checked against is still the whole one -- `applyCoachDecision` reads the
        # evidence again and compares it with what the proposal bound (issue #358) --
        # and this is the client-visible proof that it never has to travel to do it.
        prepared = self.tool(
            "prepareCoachDecision",
            {
                "plan_id": before["plan_id"],
                "plan_version": before["version"],
                "context": {"context_id": session["context"]["context_id"]},
                "change_request": WEEKLY_CHANGE,
            },
        )
        self.assertTrue(prepared["confirmation_required"])
        self.assertEqual(2, prepared["resulting_version"])

        applied = self.tool(
            "applyCoachDecision",
            {'proposal': prepared["proposal"], 'confirmed': True},
        )
        self.assertEqual(2, applied["plan_version"])

        self.handshake()
        again = self.tool("startCoachSession", {})
        self.assertEqual(2, again["plan_state"]["plan_version"])
        self.assertEqual(before["plan_id"], again["plan_state"]["plan_id"])

    def test_the_whole_1_4_turn_runs_through_the_protocol_not_only_the_gateway(self):
        """One conversation, every 1.4 mechanism, over JSON-RPC.

        Each half of this has a gateway test of its own. What only this can show is that
        they compose over the wire a client actually speaks: a narrow read, an expansion
        of it focused on one session, a preview naming the context by id, a confirmation
        carrying the proposal alone, and a second conversation reading the result.
        """
        before = load("plan-state-v1.json")
        self.seed_owner(TOKEN_A, plan=before)
        self.handshake()

        # 1. The turn says what it is for, and is told what it did not load.
        session = self.tool(
            "startCoachSession", {"read": ["today"]}
        )
        self.assertNotIn("cycle_sessions", session["context"])
        index = session["evidence_index"]
        self.assertIn("week", [row["group"] for row in index["not_loaded"]])
        digest = session["guidance_digest"]
        context_id = session["context"]["context_id"]

        # 2. The question turns out to be about one session, and one call answers it
        #    completely rather than by fetching every group the index names.
        expanded = self.tool(
            "readCoachEvidence", {"context_id": context_id, "read": ["week"]}
        )
        session_id = expanded["evidence"]["cycle_sessions"][0]["session_id"]
        focused = self.tool(
            "readCoachEvidence",
            {
                "context_id": context_id,
                "read": ["week", "strength", "session_detail"],
                "focus": {"sessions": [session_id]},
            },
        )
        self.assertEqual(
            [session_id],
            [row["session_id"] for row in focused["evidence"]["cycle_sessions"]],
        )
        self.assertEqual(1, focused["focused"]["kept"]["cycle_sessions"]["rows"])
        self.assertGreater(focused["focused"]["kept"]["cycle_sessions"]["of"], 1)

        # 3. The judgment is named rather than repeated, and named by a digest this
        #    conversation was actually given.
        second = self.tool(
            "startCoachSession",
            {"guidance_received": True, "guidance_digest": digest},
        )
        self.assertLess(
            len(second["coaching_guidance"]) * 20, len(session["coaching_guidance"])
        )
        self.assertEqual(digest, second["guidance_digest"])

        # 4. Prepare names the context; confirm carries the proposal and nothing else.
        prepared = self.tool(
            "prepareCoachDecision",
            {
                "plan_id": before["plan_id"],
                "plan_version": before["version"],
                "context": {"context_id": second["context"]["context_id"]},
                "change_request": WEEKLY_CHANGE,
            },
        )
        applied = self.tool(
            "applyCoachDecision",
            {"proposal": prepared["proposal"], "confirmed": True},
        )
        self.assertEqual(2, applied["plan_version"])

        # 5. A new conversation reads the result, and the plan it reads is the one the
        #    confirmation wrote.
        self.handshake()
        again = self.tool("startCoachSession", {})
        self.assertEqual(2, again["plan_state"]["plan_version"])

    def test_a_records_turn_that_becomes_a_training_one_never_reads_the_account_twice(self):
        """The saving is a provider read, not characters.

        A conversation that opens on a stored record and then asks a training question
        used to have no way back to the plan except a second `startCoachSession` -- which
        is another Intervals read and another reconciliation of an account nothing has
        changed in between.
        """
        before = load("plan-state-v1.json")
        self.seed_owner(TOKEN_A, plan=before)
        self.handshake()

        session = self.tool(
            "startCoachSession", {"read": ["records"]}
        )
        self.assertIsNone(session["plan_state"].get("current_plan"))
        requests_after_read = len(self.fake.calls)

        expanded = self.tool(
            "readCoachEvidence",
            {"context_id": session["context"]["context_id"], "read": ["week"]},
        )

        self.assertEqual(before["plan_id"], expanded["plan_state"]["plan_id"])
        self.assertIsNotNone(expanded["plan_state"]["current_plan"])
        self.assertEqual(requests_after_read, len(self.fake.calls))

    def test_a_narrow_read_still_surfaces_every_lifecycle_that_needs_answering(self):
        """Four things #15 asks to reach through one flow, from one narrow read.

        The risk a projected read carries is not that a group is expensive -- it is that
        something the athlete has to act on this turn stops arriving because the turn did
        not think to ask for it. So each of these is checked from the *narrowest*
        interesting read rather than from `all`:

        * the cycle's measurement, which lives in the core and is what a review compares
          against;
        * a probable activity match, which is in `reconciliation` beside the context and
          is the athlete's to confirm or deny;
        * a recovery reading the same call recorded, whose receipt is the `recovery`
          group joining the read that wrote it;
        * months of history, which is not in any default read and is one expansion away.

        None of them costs a second `startCoachSession`, which is the property: another
        session read is another provider read and another reconciliation.
        """
        before = load("plan-state-v1.json")
        self.seed_owner(TOKEN_A, plan=before)
        self.handshake()

        session = self.tool(
            "startCoachSession",
            {
                "read": ["records"],
                # A reading the athlete states, not one the provider covered: sleep,
                # HRV and resting heart rate are the four values this product keeps.
                "recovery_signals": {
                    "source": "athlete-stated:watch-face",
                    "days": [
                        {
                            "date": "2026-08-13",
                            "sleep_score": 78.0,
                            "sleep_duration_sec": 25200,
                            "hrv_last_night_ms": 61.0,
                            "resting_hr_bpm": 49.0,
                        }
                    ],
                },
            },
        )
        provider_calls = len(self.fake.calls)

        # The measurement lifecycle: in the core, so a `records` read still carries it.
        self.assertIn("goal_context", session["context"])
        self.assertIn("measurement", session["context"]["goal_context"])
        self.assertIn("measurement_evidence", session["context"])

        # The recovery correction's own receipt, and the row it wrote, in the read that
        # wrote it -- `recovery` was never asked for.
        self.assertIn("recovery_recording", session)
        self.assertIn("recovery_signals", session["context"])

        # Reconciliation rides beside the context rather than inside a group, so what the
        # athlete has to resolve is visible whatever the turn declared.
        self.assertIn("reconciliation", session)

        # And months of history, which no default read carries, is one call away.
        index = session["evidence_index"]
        self.assertIn("history", [row["group"] for row in index["not_loaded"]])
        expanded = self.tool(
            "readCoachEvidence",
            {"context_id": session["context"]["context_id"], "read": ["history"]},
        )
        self.assertIn("training_history", expanded["groups"]["history"])
        self.assertEqual(provider_calls, len(self.fake.calls))

    def test_a_new_conversation_finishes_an_interrupted_delivery_over_the_protocol(self):
        """Issue #272, as a client sees it: read the reservation, follow what it says."""
        self.seed_owner(TOKEN_A, plan=publishable_plan())
        self.handshake()

        session = self.tool("startCoachSession", {})
        prepared = self.tool(
            "prepareWorkoutDelivery",
            {
                "plan_id": session["plan_state"]["plan_id"],
                "plan_version": session["plan_state"]["plan_version"],
                "session_ids": ["run-quality-01", "run-long-01"],
            },
        )
        # The owned marker is redacted out of the preview rows a client sees, so it is
        # read off the opaque set the confirmation carries.
        self.fake.corrupt_external_ids.add(
            prepared["delivery_set"]["items"][1]["owned_external_id"]
        )
        published = self.tool(
            "applyWorkoutDelivery",
            {"proposal": prepared["proposal"], "confirmed": True},
        )
        self.assertTrue(published["attempt_open"])

        # A different conversation, holding nothing: it reads the reservation and does
        # what the reservation itself says to do.
        self.handshake()
        self.fake.corrupt_external_ids.clear()
        events_before = len(self.fake.events)
        outstanding = self.tool("startCoachSession", {})["delivery"][
            "unresolved_delivery"
        ]
        self.assertEqual("prepareWorkoutDelivery", outstanding["resume"]["call"])

        resumed = self.tool("prepareWorkoutDelivery", outstanding["resume"]["with"])
        finished = self.tool(
            "applyWorkoutDelivery",
            {"proposal": resumed["proposal"], "confirmed": True},
        )

        self.assertEqual("passed", finished["status"])
        self.assertFalse(finished["attempt_open"])
        self.assertEqual(events_before, len(self.fake.events))
        self.assertIsNone(
            self.tool("startCoachSession", {})["delivery"][
                "unresolved_delivery"
            ]
        )

    def test_a_confirmed_delivery_survives_to_the_next_conversation_and_the_calendar(self):
        plan = publishable_plan()
        owner_id = self.seed_owner(TOKEN_A, plan=plan)
        self.handshake()

        session = self.tool("startCoachSession", {})
        self.assertEqual(1, session["plan_state"]["plan_version"])

        prepared = self.tool(
            "prepareWorkoutDelivery",
            {
                "plan_id": plan["plan_id"],
                "plan_version": plan["version"],
                "session_ids": ["run-quality-01", "run-long-01"],
            },
        )
        self.assertTrue(prepared["confirmation_required"])
        self.assertEqual([], self.fake.bulk_calls)

        published = self.tool(
            "applyWorkoutDelivery",
            {

                "proposal": prepared["proposal"],
                "confirmed": True,
            },
        )
        self.assertEqual("intervals_accepted", published["delivery_state"])
        self.assertEqual(2, len(published["delivered"]))
        self.assertEqual(2, len(self.fake.bulk_calls))

        self.handshake()
        again = self.tool("startCoachSession", {})
        self.assertEqual(2, again["plan_state"]["plan_version"])

        current = read_current_plan(self.owner_dir(owner_id))["current_plan"]
        delivered = {
            session["session_id"]: session["execution"]
            for session in current["week"]["sessions"]
            if session["session_id"] in {"run-quality-01", "run-long-01"}
        }
        self.assertEqual(2, len(delivered))
        for execution in delivered.values():
            self.assertEqual("intervals_accepted", execution["delivery_state"])
            self.assertTrue(execution["external_id"])

    def test_a_rest_decision_withdraws_its_old_calendar_event_with_the_same_confirmation(self):
        """withdraw: true on prepareWorkoutDelivery, applied by the same applyWorkoutDelivery.

        The test above is the "vice versa": the plain, withdraw-absent call delivers.
        This one supersedes what it delivered and removes it, through the identical
        prepare/apply pair -- proving the two directions really do converge on one set
        of tool names rather than one covering the other's cases only by coincidence.
        """
        plan = publishable_plan()
        self.seed_owner(TOKEN_A, plan=plan)
        self.handshake()

        session = self.tool("startCoachSession", {})
        prepared = self.tool(
            "prepareWorkoutDelivery",
            {
                "plan_id": session["plan_state"]["plan_id"],
                "plan_version": session["plan_state"]["plan_version"],
                "session_ids": ["run-quality-01"],
            },
        )
        self.assertEqual("deliver", prepared["delivery_set"]["direction"])
        delivered = self.tool(
            "applyWorkoutDelivery",
            {

                "proposal": prepared["proposal"],
                "confirmed": True,
            },
        )
        self.assertEqual("intervals_accepted", delivered["delivery_state"])

        # Replacing a delivered session with rest previews the exact withdrawal in
        # the decision itself; confirmation updates PlanState and its projection.
        current = self.tool("startCoachSession", {})
        # The provider event id comes off the session's delivery view, where a model
        # would read it too -- the apply response no longer carries it.
        delivered_id = next(
            item["execution"]["external_id"]
            for item in current["plan_state"]["current_plan"]["week"]["sessions"]
            if item["session_id"] == "run-quality-01"
        )
        shared = {
            "plan_id": current["plan_state"]["plan_id"],
            "plan_version": current["plan_state"]["plan_version"],
            "context": {"context_id": current["context"]["context_id"]},
            "publish_new_workouts": False,
            "change_request": {
                "summary": "改成完全休息",
                "reason_codes": ["multi_signal_recovery_down"],
                "evidence": [
                    {"field": "recovery_trends.hrv", "observation": "HRV 連三天偏低"}
                ],
                "goal_effect": {"week": "本週少一次刺激", "cycle": "28 天方向不變"},
                "next_review_condition": "休息後重新評估",
                "sessions": [
                    {
                        "operation": "replace",
                        "session_id": "run-quality-01",
                        "sport": "rest",
                        "purpose": "完全休息",
                        "adaptation": "recovery",
                        "cost": "easy",
                        "planned_minutes": 0,
                        "plan": {"kind": "unstructured"},
                    }
                ],
            },
        }
        decision_prepared = self.tool("prepareCoachDecision", shared)
        self.assertEqual("run-quality-01", decision_prepared["preview"]["calendar_delivery"]["withdrawals"][0]["session_id"])
        self.assertEqual(1, len(self.fake.events))
        applied = self.tool(
            "applyCoachDecision",
            {"proposal": decision_prepared["proposal"], "confirmed": True},
        )
        self.assertEqual("passed", applied["calendar_delivery"]["status"])
        self.assertEqual([{"session_id": "run-quality-01"}], applied["calendar_delivery"]["withdrawn"])
        self.assertEqual([], self.fake.events)
        self.assertEqual([delivered_id], self.fake.deleted)

    def test_a_set_prepared_for_one_direction_is_refused_applied_as_the_other(self):
        """The direction is one of the fields the athlete's confirmation binds.

        Flipping it alone (without re-preparing) is exactly what a confused or
        adversarial client might send. It is refused because ``proposal_hash`` covers
        ``direction``, so the flipped set is no longer the set that was confirmed --
        not because a delivery item and a withdrawal item happen to have disjoint
        shapes today. The check therefore keeps working if those shapes ever converge.
        """
        plan = publishable_plan()
        self.seed_owner(TOKEN_A, plan=plan)
        self.handshake()

        session = self.tool("startCoachSession", {})
        prepared = self.tool(
            "prepareWorkoutDelivery",
            {
                "plan_id": session["plan_state"]["plan_id"],
                "plan_version": session["plan_state"]["plan_version"],
                "session_ids": ["run-quality-01"],
            },
        )
        relabelled = {**prepared["delivery_set"], "direction": "withdraw"}

        result = self.tool_result(
            "applyWorkoutDelivery",
            {'proposal': prepared["proposal"], 'confirmed': True, 'delivery_set': relabelled},
        )

        self.assertTrue(result["isError"], result)
        payload = self.tool_payload(result)
        self.assertEqual("invalid_request", payload["error"])
        self.assertEqual([], self.fake.bulk_calls)

    def test_the_confirmed_direction_is_covered_by_the_proposal_hash_itself(self):
        """Not just refused at apply -- the hash the athlete confirmed changes with it.

        The regression this guards is subtle: while the direction rode *beside* the
        signed set, a relabelled set still hashed to the confirmed value, and only the
        item-shape mismatch downstream stopped it. Re-hashing the flipped set here shows
        the binding itself moved, which is what AGENTS.md 7 asks of an approval.
        """
        plan = publishable_plan()
        self.seed_owner(TOKEN_A, plan=plan)
        self.handshake()

        session = self.tool("startCoachSession", {})
        prepared = self.tool(
            "prepareWorkoutDelivery",
            {
                "plan_id": session["plan_state"]["plan_id"],
                "plan_version": session["plan_state"]["plan_version"],
                "session_ids": ["run-quality-01"],
            },
        )
        delivery_set = prepared["delivery_set"]
        self.assertEqual("deliver", delivery_set["direction"])

        def set_hash(value):
            return canonical_hash(
                {key: item for key, item in value.items() if key != "proposal_hash"}
            )

        self.assertEqual(delivery_set["proposal_hash"], set_hash(delivery_set))
        self.assertNotEqual(
            delivery_set["proposal_hash"],
            set_hash({**delivery_set, "direction": "withdraw"}),
        )


class OversizedReadRefusalMcpTests(McpTestCase):
    """The same ceiling, on the bytes an MCP client actually receives."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from tests.test_context_budget import _quality_cadence_context

        cls.quality = _quality_cadence_context()

    def setUp(self):
        super().setUp()
        self.owner_id = self.seed_owner(TOKEN_A, plan=publishable_plan())

    def _retain_quality(self) -> str:
        context = copy.deepcopy(self.quality)
        context_id = context["context_id"]
        until = self.gateway._now() + dt.timedelta(seconds=CONTEXT_RETENTION_SECONDS)
        self.gateway._retain_context(self.owner_id, context, until=until)
        self.gateway._hold(
            self.owner_id,
            HELD_SESSION_READ,
            key=context_id,
            digest=canonical_hash({"read": []}),
            payload={"read": []},
            until=until,
        )
        return context_id

    def test_read_all_over_mcp_is_an_error_result_not_an_empty_read(self):
        context_id = self._retain_quality()

        result = self.tool_result(
            "readCoachEvidence", {"context_id": context_id, "read": ["all"]}
        )
        payload = self.tool_payload(result)

        self.assertTrue(result.get("isError"), result)
        self.assertNotIn("structuredContent", result)
        self.assertEqual("blocked", payload["status"])
        self.assertEqual("result_too_large", payload["error"])
        self.assertNotIn("evidence", payload)
        self.assertLess(client_result_characters(payload), 4_000)
        self.assertIn("today", payload["try"]["read"])
        self.assertIn("session_detail", payload["detail"])
        self.assertEqual(context_id, payload["context_id"])

    def test_the_measured_string_is_the_mcp_text_block(self):
        """The ceiling compares `content[0].text` length, not compact JSON of a
        projection. Compact separators would under-count the bytes a client reads."""
        payload = {"status": "passed", "x": "你好"}
        text = client_result_json(payload)
        self.assertEqual(text, json.dumps(payload, ensure_ascii=False))
        self.assertEqual(len(text), client_result_characters(payload))
        compact = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        self.assertLess(len(compact), len(text))
        self.assertLessEqual(MAX_CLIENT_RESULT_CHARACTERS, 66_000)
        self.assertEqual(66_000, MAX_CLIENT_RESULT_CHARACTERS)

    def test_an_ordinary_startCoachSession_all_still_answers_over_mcp(self):
        result = self.tool_result("startCoachSession", {"read": ["all"]})

        self.assertNotEqual(True, result.get("isError"), result)
        payload = self.tool_payload(result)
        self.assertEqual("passed", payload["status"])
        self.assertLessEqual(client_result_characters(payload), MAX_CLIENT_RESULT_CHARACTERS)

    def test_the_access_line_names_the_refusal(self):
        context_id = self._retain_quality()
        bearer = self.mcp_bearer(TOKEN_A)
        before = self.log_handler.emitted

        status, _, body = self.post_mcp(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "readCoachEvidence",
                    "arguments": {"context_id": context_id, "read": ["all"]},
                },
            },
            bearer=bearer,
        )

        self.assertEqual(200, status)
        result = json.loads(body)["result"]
        self.assertTrue(result["isError"])
        self.log_handler.wait_for_last("POST /mcp -> 200", after=before)
        line = next(
            entry
            for entry in self.log_handler.records
            if "POST /mcp -> 200" in entry
        )
        self.assertIn("tool=readCoachEvidence", line)
        self.assertIn("outcome=blocked:result_too_large", line)


class RequestEventRecordMcpTests(McpTestCase):
    """The full product's 90-day tool-call record (issue #556), written by the transport."""

    def setUp(self):
        super().setUp()
        self.owner_id = self.seed_owner(TOKEN_A, plan=publishable_plan())
        self.events_path = self.gateway.config.request_events_path

    def call_and_wait(self, name: str, arguments: dict[str, Any] | None = None, **kwargs) -> Any:
        before = self.log_handler.emitted
        result = self.tool_result(name, arguments, **kwargs)
        self.log_handler.wait_for_last("POST /mcp -> 200", after=before)
        return result

    def test_a_tool_call_is_recorded_under_the_handle_its_access_line_prints(self):
        self.call_and_wait("getCoachState")

        (row,) = request_events.read_rows(self.events_path)
        handle = self.gateway.owner_log_handle(self.owner_id)
        self.assertEqual(handle, row["account"])
        self.assertEqual("getCoachState", row["tool"])
        self.assertEqual("passed", row["outcome"])
        self.assertIsNone(row["field"])
        # These requests carry no `MCP-Protocol-Version`, which the line prints as absent.
        self.assertEqual("absent", row["protocol"])
        self.assertIsInstance(row["duration_ms"], int)
        line = self.log_handler.records[-1]
        self.assertIn(f"owner={handle}", line)
        self.assertIn("tool=getCoachState", line)

    def test_a_refusal_records_the_field_path_and_never_its_sentence(self):
        # Issue #543's shape: a first plan carrying the athlete's own words in
        # `availability.note`, which a first plan does not accept. The record has to say
        # which field, and must not carry the words.
        self.seed_owner(TOKEN_B, athlete_id="i2")
        change = as_change_request(onboarding())
        change["availability"] = {**change["availability"], "note": "週二晚上跟同事跑"}

        result = self.call_and_wait("prepareCoachDecision", {"change_request": change}, token=TOKEN_B)

        self.assertTrue(result.get("isError"), result)
        (row,) = request_events.read_rows(self.events_path)
        self.assertEqual("blocked:invalid_request", row["outcome"])
        self.assertEqual("initialization_request.availability", row["field"])
        self.assertNotIn("週二", json.dumps(row, ensure_ascii=False))
        self.assertRegex(row["field"], r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*|\[\d+\])+$")
        detail = self.tool_payload(result)["detail"]
        self.assertNotEqual(detail, row["field"])
        self.assertIn(row["field"], detail)

    def test_a_provider_failure_records_no_field(self):
        # The access line's provider failures open with the provider's hostname, which
        # reads as a dotted lowercase path; the column must stay null for them.
        self.fake.read_status = 500

        result = self.call_and_wait("startCoachSession", {})

        self.assertTrue(result.get("isError"), result)
        payload = self.tool_payload(result)
        self.assertEqual("provider_error", payload["error"])
        (row,) = request_events.read_rows(self.events_path)
        self.assertEqual("blocked:provider_error", row["outcome"])
        self.assertIsNone(row["field"])

    def test_a_call_carrying_a_protocol_revision_records_that_revision(self):
        revision = mcp_sdk_transport.HANDSHAKE_PROTOCOL_VERSIONS[-1]

        self.call_and_wait(
            "getCoachState", headers={"MCP-Protocol-Version": revision}
        )

        (row,) = request_events.read_rows(self.events_path)
        self.assertEqual(revision, row["protocol"])

    def test_a_call_that_spends_intervals_quota_records_the_count_and_one_that_spends_none_records_null(self):
        before = len(self.fake.calls)
        self.call_and_wait("startCoachSession", {})
        spent = len(self.fake.calls) - before
        self.call_and_wait("exportOwnerData")

        spending, free = request_events.read_rows(self.events_path)
        self.assertEqual("startCoachSession", spending["tool"])
        self.assertGreaterEqual(spent, 2)
        self.assertEqual(spent, spending["intervals_calls"])
        self.assertEqual("exportOwnerData", free["tool"])
        self.assertIsNone(free["intervals_calls"])

    def test_the_client_column_holds_a_bounded_value_and_never_a_registrant_chosen_origin(self):
        registrant_origin = "https://new-agent.example"
        unverified = token_envelope.seal(
            {
                "intervals_token": TOKEN_A,
                "aud": self.base_url + "/mcp",
                "scope": ",".join(self.config.intervals_oauth_scopes),
                "iat": int(self.now.timestamp()),
                "client_origin": registrant_origin,
            },
            kind=token_envelope.ACCESS_TOKEN,
            key=HMAC_KEY,
        )

        self.call_and_wait("getCoachState", bearer=unverified)
        # The control: the ordinary bearer carries no origin claim, as one issued for a
        # verified platform or a loopback client does not, and is not called unverified.
        self.call_and_wait("getCoachState")

        flagged, ordinary = request_events.read_rows(self.events_path)
        self.assertEqual("unverified", flagged["client"])
        self.assertIsNone(ordinary["client"])
        self.assertNotIn(
            "new-agent", json.dumps(request_events.read_rows(self.events_path))
        )

    def test_a_request_that_calls_no_tool_records_nothing(self):
        before = self.log_handler.emitted
        self.rpc("tools/list", {})
        self.log_handler.wait_for_last("POST /mcp -> 200", after=before)

        self.assertEqual([], request_events.read_rows(self.events_path))

    def test_an_unauthenticated_request_records_nothing(self):
        status, _, _ = self.post_mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "getCoachState", "arguments": {}}},
            token=None,
        )

        self.assertEqual(401, status)
        self.assertFalse(self.events_path.exists())

    def test_the_plugin_product_records_nothing(self):
        # The false-positive control for #408's boundary: the entry held to a reviewer's
        # read-only reading of its tools never opens the file, on any call.
        config = replace(self.config, product="training", health_data=False)
        plugin = CoachGateway(config, fetch=self.fake, now=lambda: self.now)
        self.server.gateway = plugin
        owner = lookup_or_create_owner(config.identity_db_path, "intervals", "i9")
        record_token_fingerprint(
            config.identity_db_path, token_fingerprint(TOKEN_B, hmac_key=HMAC_KEY), owner, "intervals"
        )
        self.fake.profile_by_token[TOKEN_B] = athlete_profile("i9")
        bearer = token_envelope.seal(
            product_identity.product_claims(
                {
                    "intervals_token": TOKEN_B,
                    "aud": self.base_url + "/mcp",
                    "scope": ",".join(config.intervals_oauth_scopes),
                    "iat": int(self.now.timestamp()),
                },
                "training",
            ),
            kind=token_envelope.ACCESS_TOKEN,
            key=HMAC_KEY,
        )

        answered = self.call_and_wait("getCoachState", bearer=bearer)
        refused = self.call_and_wait("prepareCoachDecision", {}, bearer=bearer)

        self.assertNotEqual(True, answered.get("isError"), answered)
        self.assertTrue(refused.get("isError"), refused)

        self.assertIsNone(plugin.request_events)
        self.assertFalse(config.request_events_path.exists())
        self.assertFalse(self.events_path.exists())



if __name__ == "__main__":  # pragma: no cover
    unittest.main()
