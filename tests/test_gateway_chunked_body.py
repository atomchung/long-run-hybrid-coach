"""A request body framed by chunks reaches the route that reads it (issue #565).

HTTP/1.1 lets a client send a body without a ``Content-Length`` by chunking it, and the
hosted edge passes that framing through unchanged. Before this the gateway read every
body from ``Content-Length`` alone, so a chunked ``tools/list`` with a valid bearer was
answered ``400 refused=empty_body`` -- the shape a scheduled client produced every
morning. These tests send real chunked requests to the real server.
"""

from __future__ import annotations

import http.client
import io
import json
import unittest
import urllib.parse

from garmin_coach_loop.gateway import (
    MAX_DRAIN_BYTES,
    MAX_REGISTRATION_BYTES,
    GatewayError,
    read_chunked_body,
)

from test_gateway import TOKEN_A, publishable_plan
from test_mcp_gateway import McpTestCase


TOOLS_LIST = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode()


def chunked(*parts: bytes, trailer: bytes = b"") -> bytes:
    """The wire form of ``parts`` as chunks, ending with the last-chunk and ``trailer``."""
    return b"".join(b"%x\r\n%s\r\n" % (len(part), part) for part in parts) + b"0\r\n" + trailer + b"\r\n"


class ChunkedRequestTests(McpTestCase):
    def setUp(self):
        super().setUp()
        self.seed_owner(TOKEN_A, plan=publishable_plan())

    def send(
        self,
        path: str,
        wire_body: bytes,
        *,
        headers: dict[str, str] | None = None,
        bearer: bool = True,
        content_type: str = "application/json",
    ) -> tuple[int, bytes]:
        """One request whose body bytes go on the wire exactly as given."""
        url = urllib.parse.urlsplit(self.base_url)
        connection = http.client.HTTPConnection(url.hostname, url.port, timeout=10)
        try:
            connection.putrequest("POST", path, skip_accept_encoding=True)
            connection.putheader("Content-Type", content_type)
            connection.putheader("Accept", "application/json, text/event-stream")
            connection.putheader("MCP-Protocol-Version", "2025-11-25")
            if bearer:
                connection.putheader("Authorization", "Bearer " + self.mcp_bearer(TOKEN_A))
            for name, value in (headers or {"Transfer-Encoding": "chunked"}).items():
                connection.putheader(name, value)
            connection.endheaders()
            connection.send(wire_body)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def test_a_chunked_tools_list_is_answered_like_one_with_a_length(self):
        status, body = self.send("/mcp", chunked(TOOLS_LIST))
        self.assertEqual(200, status, body[:200])
        self.assertIn("tools", json.loads(body)["result"])

    def test_a_body_split_across_chunks_with_extensions_and_a_trailer_is_reassembled(self):
        middle = len(TOOLS_LIST) // 2
        wire = (
            b"%x;name=value\r\n%s\r\n" % (middle, TOOLS_LIST[:middle])
            + b"%X\r\n%s\r\n" % (len(TOOLS_LIST) - middle, TOOLS_LIST[middle:])
        )
        status, body = self.send("/mcp", wire + b"0\r\nX-Trailer: ignored\r\n\r\n")
        self.assertEqual(200, status, body[:200])
        self.assertIn("tools", json.loads(body)["result"])

    def test_an_empty_chunked_body_is_still_an_empty_body(self):
        """Control: decoding chunks must not turn nothing into something."""
        with self.assertLogs("garmin_coach_loop.gateway", level="INFO") as logs:
            status, _ = self.send("/mcp", b"0\r\n\r\n")
        self.assertEqual(400, status)
        self.assertTrue(any("refused=empty_body" in line for line in logs.output))

    def test_a_chunked_registration_is_read(self):
        registration = json.dumps(
            {"redirect_uris": ["https://client.example/callback"], "client_name": "chunked"}
        ).encode()
        status, body = self.send("/oauth/register", chunked(registration), bearer=False)
        self.assertEqual(201, status, body[:200])
        self.assertIn("client_id", json.loads(body))

    def test_the_route_limit_holds_for_a_chunked_body(self):
        oversized = b"{" + b" " * MAX_REGISTRATION_BYTES + b"}"
        status, body = self.send("/oauth/register", chunked(oversized), bearer=False)
        self.assertEqual(413, status, body[:200])

    def test_a_chunked_body_of_the_wrong_media_type_is_refused(self):
        status, _ = self.send("/oauth/register", chunked(b"{}"), bearer=False, content_type="text/plain")
        self.assertEqual(415, status)

    def test_an_unauthenticated_chunked_request_still_gets_its_challenge(self):
        status, _ = self.send("/mcp", chunked(TOOLS_LIST), bearer=False)
        self.assertEqual(401, status)

    def test_both_framings_at_once_are_refused(self):
        status, _ = self.send(
            "/mcp",
            chunked(TOOLS_LIST),
            headers={"Transfer-Encoding": "chunked", "Content-Length": str(len(TOOLS_LIST))},
        )
        self.assertEqual(400, status)

    def test_a_transfer_coding_other_than_chunked_alone_is_refused(self):
        for coding in ("gzip", "gzip, chunked", "chunked, gzip", "identity"):
            with self.subTest(coding=coding):
                status, _ = self.send(
                    "/mcp", chunked(TOOLS_LIST), headers={"Transfer-Encoding": coding}
                )
                self.assertEqual(400, status)

    def test_a_transfer_encoding_header_differing_only_in_case_is_chunked(self):
        status, body = self.send(
            "/mcp", chunked(TOOLS_LIST), headers={"Transfer-Encoding": "Chunked"}
        )
        self.assertEqual(200, status, body[:200])

    def test_a_chunked_token_request_reaches_the_grant_check(self):
        """An empty form reads as no grant type; the decoded one reaches the refresh branch."""
        status, body = self.send(
            "/oauth/token",
            chunked(b"grant_type=refresh_token&client_id=x&refresh_token=y"),
            bearer=False,
            content_type="application/x-www-form-urlencoded",
        )
        self.assertEqual(400, status, body[:200])
        self.assertEqual("invalid_grant", json.loads(body)["error"])

    def test_a_route_that_never_reads_the_body_still_answers_cleanly(self):
        status, _ = self.send("/no-such-route", chunked(b"x" * 100_000), bearer=False)
        self.assertEqual(404, status)

    def test_malformed_chunk_framing_is_refused(self):
        for wire in (b"zz\r\n{}\r\n0\r\n\r\n", b"2\r\n{}XX0\r\n\r\n", b"\r\n"):
            with self.subTest(wire=wire):
                status, _ = self.send("/mcp", wire)
                self.assertEqual(400, status)


class ReadChunkedBodyTests(unittest.TestCase):
    def read(self, wire: bytes, *, limit: int = 1024, drain_limit: int = 4096) -> bytes:
        return read_chunked_body(io.BytesIO(wire), limit=limit, drain_limit=drain_limit)

    def assertRefused(self, status: int, wire: bytes, **kwargs) -> None:
        with self.assertRaises(GatewayError) as caught:
            self.read(wire, **kwargs)
        self.assertEqual(status, caught.exception.status)

    def test_chunks_are_joined_and_the_stream_is_left_after_the_body(self):
        stream = io.BytesIO(chunked(b"ab", b"cde") + b"NEXT")
        self.assertEqual(b"abcde", read_chunked_body(stream, limit=10, drain_limit=64))
        self.assertEqual(b"NEXT", stream.read())

    def test_bare_line_feeds_are_accepted_as_line_ends(self):
        self.assertEqual(b"ab", self.read(b"2\nab\n0\n\n"))

    def test_a_body_at_the_limit_is_kept_and_one_byte_over_is_refused(self):
        self.assertEqual(b"x" * 8, self.read(chunked(b"x" * 8), limit=8))
        self.assertRefused(413, chunked(b"x" * 9), limit=8)

    def test_an_oversized_body_is_consumed_up_to_the_drain_budget(self):
        stream = io.BytesIO(chunked(b"x" * 9, b"y" * 9) + b"NEXT")
        with self.assertRaises(GatewayError) as caught:
            read_chunked_body(stream, limit=8, drain_limit=64)
        self.assertEqual(413, caught.exception.status)
        self.assertEqual(b"NEXT", stream.read())

    def test_a_declared_chunk_past_the_drain_budget_is_refused_before_it_is_read(self):
        self.assertRefused(413, b"%x\r\n" % (MAX_DRAIN_BYTES + 1), limit=8, drain_limit=MAX_DRAIN_BYTES)

    def test_truncation_anywhere_is_refused(self):
        for wire in (b"", b"5\r\nab", b"2\r\nab\r\n", b"2\r\nab\r\n0\r\n", b"2\r\nab\r\n0\r\nX: y"):
            with self.subTest(wire=wire):
                self.assertRefused(400, wire)

    def test_a_size_that_is_not_hexadecimal_is_refused(self):
        for line in (b"-1", b"0x2", b"+2", b"", b"1" * 17, b"2 3"):
            with self.subTest(line=line):
                self.assertRefused(400, line + b"\r\nab\r\n0\r\n\r\n")

    def test_whitespace_is_accepted_only_before_an_extension(self):
        self.assertEqual(b"ab", self.read(b"2 ;name=value\r\nab\r\n0\r\n\r\n"))
        for line in (b" 2", b"2 ", b"2\r", b"2\x0b", b"2\t"):
            with self.subTest(line=line):
                self.assertRefused(400, line + b"\r\nab\r\n0\r\n\r\n")

    def test_extensions_count_against_the_wire_budget(self):
        """Each chunk decodes to one byte but costs a kilobyte on the wire."""
        wire = (b"1;" + b"e" * 1000 + b"\r\nX\r\n") * 10 + b"0\r\n\r\n"
        self.assertRefused(413, wire, limit=1024, drain_limit=4096)

    def test_a_body_of_tiny_chunks_is_bounded_by_the_chunk_count(self):
        wire = b"1\r\nX\r\n" * 65537 + b"0\r\n\r\n"
        self.assertRefused(413, wire, limit=1 << 20, drain_limit=1 << 22)

    def test_tiny_chunks_do_not_multiply_memory(self):
        import tracemalloc

        wire = b"1\r\nX\r\n" * 65536 + b"0\r\n\r\n"
        stream = io.BytesIO(wire)
        tracemalloc.start()
        try:
            body = read_chunked_body(stream, limit=1 << 20, drain_limit=1 << 22)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(65536, len(body))
        self.assertLess(peak, 1 << 20)

    def test_an_overlong_trailer_is_named_as_too_long(self):
        with self.assertRaises(GatewayError) as caught:
            self.read(b"0\r\nX: " + b"y" * 2000 + b"\r\n\r\n", drain_limit=8192)
        self.assertEqual(400, caught.exception.status)
        self.assertIn("too long", str(caught.exception.payload()))

    def test_an_endless_size_line_is_refused_without_buffering_it(self):
        self.assertRefused(400, b"1" * 10_000)

    def test_endless_trailers_are_refused(self):
        self.assertRefused(400, b"0\r\n" + b"X: y\r\n" * 1000 + b"\r\n")

    def test_never_raises_anything_but_a_gateway_error(self):
        import random

        rng = random.Random(565)
        seed = chunked(b'{"a":1}', b"[2]", trailer=b"T: v\r\n")
        for _ in range(3000):
            wire = bytearray(seed)
            for _ in range(rng.randint(1, 6)):
                position = rng.randrange(len(wire) + 1)
                choice = rng.random()
                if choice < 0.4 and wire:
                    del wire[min(position, len(wire) - 1)]
                elif choice < 0.8:
                    wire.insert(position, rng.choice(b"0123456789abcdefxyz;\r\n "))
                else:
                    wire = wire[:position]
            try:
                self.read(bytes(wire), limit=16, drain_limit=64)
            except GatewayError as exc:
                self.assertIn(exc.status, (400, 413))


if __name__ == "__main__":
    unittest.main()
