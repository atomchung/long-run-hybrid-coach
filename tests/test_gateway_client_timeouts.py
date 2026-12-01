"""A client cannot hold a request thread by going quiet or sending slowly (issue #285).

The bounds are the handler's idle timeout on the client socket and a total deadline on
reading one body. Both are shrunk here to fractions of a second so the tests measure the
bound itself; the upper limits asserted are several times the bound, so a slow machine
does not make them flaky, while an unbounded wait still fails them.
"""

from __future__ import annotations

import http.client
import json
import socket
import threading
import time
import unittest
import urllib.parse
from unittest import mock

from garmin_coach_loop import gateway as gateway_module
from garmin_coach_loop.gateway import CoachGatewayHandler, DeadlineReader

from test_gateway import TOKEN_A, publishable_plan
from test_mcp_gateway import McpTestCase


IDLE = 0.3
DEADLINE = 0.8
HEAD_DEADLINE = 0.8
# Generous: the bound under test is IDLE or DEADLINE, and anything unbounded runs to the
# socket timeout the test client sets, which is far above this.
CEILING = 4.0

TOOLS_LIST = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode()


class ClientTimeoutTests(McpTestCase):
    def setUp(self):
        patches = [
            mock.patch.object(CoachGatewayHandler, "timeout", IDLE),
            mock.patch.object(gateway_module, "REQUEST_BODY_DEADLINE_SECONDS", DEADLINE),
            mock.patch.object(gateway_module, "REQUEST_HEAD_DEADLINE_SECONDS", HEAD_DEADLINE),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        super().setUp()
        self.seed_owner(TOKEN_A, plan=publishable_plan())
        url = urllib.parse.urlsplit(self.base_url)
        self.address = (url.hostname, url.port)

    def open(self) -> socket.socket:
        connection = socket.create_connection(self.address, timeout=CEILING * 3)
        self.addCleanup(connection.close)
        return connection

    def head(self, path: str, *, length: int | None = None, chunked: bool = False, bearer: bool = True) -> bytes:
        lines = [f"POST {path} HTTP/1.1", f"Host: {self.address[0]}:{self.address[1]}", "Content-Type: application/json"]
        lines.append("Accept: application/json, text/event-stream")
        lines.append("MCP-Protocol-Version: 2025-11-25")
        if bearer:
            lines.append("Authorization: Bearer " + self.mcp_bearer(TOKEN_A))
        if length is not None:
            lines.append(f"Content-Length: {length}")
        if chunked:
            lines.append("Transfer-Encoding: chunked")
        return ("\r\n".join(lines) + "\r\n\r\n").encode()

    @staticmethod
    def response(connection: socket.socket) -> tuple[int | None, bytes]:
        """The status and everything until the server closes; ``None`` if it sent nothing."""
        received = bytearray()
        while True:
            piece = connection.recv(65536)
            if not piece:
                break
            received += piece
        if not received:
            return None, b""
        status = int(received.split(b" ", 2)[1])
        return status, bytes(received)

    def drip(self, connection: socket.socket, data: bytes, interval: float) -> threading.Thread:
        """Send ``data`` a byte at a time, each byte inside the idle timeout."""

        def send() -> None:
            for byte in data:
                try:
                    connection.sendall(bytes([byte]))
                except OSError:
                    return
                time.sleep(interval)

        sender = threading.Thread(target=send, daemon=True)
        sender.start()
        return sender

    def test_a_request_that_arrives_promptly_is_unaffected(self):
        """Control: the bounds are far above what a real request needs."""
        connection = self.open()
        connection.sendall(self.head("/mcp", length=len(TOOLS_LIST)) + TOOLS_LIST)
        status, body = self.response(connection)
        self.assertEqual(200, status, body[:200])

    def test_a_tool_call_slower_than_the_idle_timeout_is_still_answered(self):
        """False-positive control: waiting on the provider is not waiting on the client.

        The client socket is untouched while a tool call runs, so a call far longer than
        the idle timeout must still be answered.
        """
        runtime = self.server.mcp_runtime
        original = runtime.dispatch

        def slow_dispatch(*args, **kwargs):
            time.sleep(IDLE * 4)
            return original(*args, **kwargs)

        with mock.patch.object(runtime, "dispatch", side_effect=slow_dispatch):
            connection = self.open()
            connection.sendall(self.head("/mcp", length=len(TOOLS_LIST)) + TOOLS_LIST)
            status, body = self.response(connection)
        self.assertEqual(200, status, body[:200])

    def test_a_head_sent_a_byte_at_a_time_is_cut_off_at_its_deadline(self):
        connection = self.open()
        started = time.monotonic()
        self.drip(connection, self.head("/mcp", length=len(TOOLS_LIST)), interval=IDLE / 3)
        status, _ = self.response(connection)
        elapsed = time.monotonic() - started
        self.assertIsNone(status)
        self.assertGreaterEqual(elapsed, HEAD_DEADLINE * 0.9)
        self.assertLess(elapsed, CEILING)

    def test_an_unread_body_dripped_a_byte_at_a_time_does_not_hold_the_answer(self):
        """The drain has the body's total deadline, not only the idle timeout."""
        connection = self.open()
        connection.sendall(self.head("/mcp", length=10_000, bearer=False))
        started = time.monotonic()
        self.drip(connection, b"x" * 10_000, interval=IDLE / 3)
        status, _ = self.response(connection)
        elapsed = time.monotonic() - started
        self.assertEqual(401, status)
        self.assertGreaterEqual(elapsed, DEADLINE * 0.9)
        self.assertLess(elapsed, CEILING)

    def test_a_connection_that_never_sends_a_request_line_is_closed(self):
        connection = self.open()
        started = time.monotonic()
        status, _ = self.response(connection)
        self.assertIsNone(status)
        self.assertLess(time.monotonic() - started, CEILING)

    def test_a_body_that_stops_arriving_is_a_408(self):
        connection = self.open()
        started = time.monotonic()
        connection.sendall(self.head("/mcp", length=len(TOOLS_LIST)) + TOOLS_LIST[:5])
        status, body = self.response(connection)
        self.assertEqual(408, status, body[:200])
        self.assertIn(b"request_timeout", body)
        self.assertLess(time.monotonic() - started, CEILING)

    def test_a_body_sent_a_byte_at_a_time_is_cut_off_at_the_deadline(self):
        connection = self.open()
        connection.sendall(self.head("/mcp", length=len(TOOLS_LIST)))
        started = time.monotonic()
        self.drip(connection, TOOLS_LIST, interval=IDLE / 3)
        status, _ = self.response(connection)
        elapsed = time.monotonic() - started
        self.assertEqual(408, status)
        # Every byte arrived inside the idle timeout, so only the deadline can end it.
        self.assertGreaterEqual(elapsed, DEADLINE * 0.9)
        self.assertLess(elapsed, CEILING)

    def test_a_chunked_body_sent_a_byte_at_a_time_is_cut_off_at_the_deadline(self):
        connection = self.open()
        connection.sendall(self.head("/mcp", chunked=True))
        started = time.monotonic()
        wire = b"%x\r\n%s\r\n0\r\n\r\n" % (len(TOOLS_LIST), TOOLS_LIST)
        self.drip(connection, wire, interval=IDLE / 3)
        status, _ = self.response(connection)
        self.assertEqual(408, status)
        self.assertLess(time.monotonic() - started, CEILING)

    def test_an_unread_body_that_never_arrives_does_not_hold_the_answer(self):
        """The 401 is written after the drain gives up, not after the client finishes."""
        connection = self.open()
        started = time.monotonic()
        connection.sendall(self.head("/mcp", length=10_000, bearer=False))
        status, _ = self.response(connection)
        self.assertEqual(401, status)
        self.assertLess(time.monotonic() - started, CEILING)

    def test_a_timed_out_body_is_logged_as_one_access_line_not_a_traceback(self):
        before = self.log_handler.emitted
        connection = self.open()
        connection.sendall(self.head("/mcp", length=len(TOOLS_LIST)) + TOOLS_LIST[:5])
        self.response(connection)
        self.log_handler.wait_for_last("POST /mcp -> ", after=before)
        messages = list(self.log_handler.records)
        self.assertTrue(any("POST /mcp -> 408" in message for message in messages), messages)
        self.assertFalse(any("unhandled gateway failure" in message for message in messages))
        self.assertFalse(any("-> 500" in message for message in messages))

    def test_graceful_shutdown_is_not_held_by_a_client_dripping_its_head(self):
        connection = self.open()
        self.drip(connection, self.head("/mcp", length=len(TOOLS_LIST)), interval=IDLE / 3)
        time.sleep(0.05)
        started = time.monotonic()
        self.server.shutdown()
        self.server.server_close()
        self.assertLess(time.monotonic() - started, CEILING)

    def test_graceful_shutdown_is_not_held_by_a_stalled_client(self):
        connection = self.open()
        connection.sendall(self.head("/mcp", length=len(TOOLS_LIST)))
        time.sleep(0.05)  # let the request thread reach the body read
        started = time.monotonic()
        self.server.shutdown()
        self.server.server_close()
        self.assertLess(time.monotonic() - started, CEILING)


class DeadlineReaderTests(unittest.TestCase):
    def pair(self) -> tuple[socket.socket, socket.socket, object]:
        client, server = socket.socketpair()
        self.addCleanup(client.close)
        self.addCleanup(server.close)
        return client, server, server.makefile("rb")

    def test_every_read_puts_the_idle_timeout_back(self):
        client, server, rfile = self.pair()
        client.sendall(b"line\nbody")
        reader = DeadlineReader(rfile, server, deadline=time.monotonic() + 5, idle=1.5)
        reader.readline(100)
        self.assertEqual(1.5, server.gettimeout())
        reader.read(4)
        self.assertEqual(1.5, server.gettimeout())

    def test_reads_and_lines_come_back_whole(self):
        client, server, rfile = self.pair()
        client.sendall(b"first line\nsecond\nrest-of-it")
        reader = DeadlineReader(rfile, server, deadline=time.monotonic() + 5, idle=1)
        self.assertEqual(b"first line\n", reader.readline(100))
        self.assertEqual(b"sec", reader.readline(3))
        self.assertEqual(b"ond\n", reader.readline(100))
        self.assertEqual(b"rest", reader.read(4))

    def test_a_short_stream_returns_what_arrived(self):
        client, server, rfile = self.pair()
        client.sendall(b"abc")
        client.shutdown(socket.SHUT_WR)
        reader = DeadlineReader(rfile, server, deadline=time.monotonic() + 5, idle=1)
        self.assertEqual(b"abc", reader.read(10))
        self.assertEqual(b"", reader.readline(10))

    def test_a_passed_deadline_raises_without_reading(self):
        client, server, rfile = self.pair()
        client.sendall(b"data")
        reader = DeadlineReader(rfile, server, deadline=time.monotonic() - 1, idle=1)
        with self.assertRaises(TimeoutError):
            reader.read(4)

    def test_silence_raises_after_the_idle_timeout(self):
        _, server, rfile = self.pair()
        reader = DeadlineReader(rfile, server, deadline=time.monotonic() + 30, idle=0.2)
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            reader.readline(10)
        self.assertLess(time.monotonic() - started, CEILING)


if __name__ == "__main__":
    unittest.main()
