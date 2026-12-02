"""Minimal streaming HTTP reverse proxy that runs the shim rules (stand-in for the agent-tools proxy engine).

WHAT: listens on one loopback port, forwards every request to one upstream (mcp-auth-proxy), streams the response back without
buffering (MCP's Server-Sent Events must not be held), and calls `ShimRules` at the points they care about.
INVARIANTS: an unframed (streamed) response is relayed through a bounded buffer: a client that stops reading stalls the upstream
instead of growing memory, and a client that goes away (also while the stream is idle) makes the shim shut the upstream connection
and end the helper thread. Hop-by-hop headers (RFC 9110 7.6.1) are not forwarded in either direction; rules never delay or change
what is forwarded except the three documented changes (challenge header, protected-resource path, idle SSE comment); a logging
failure never touches a request; an upstream failure is a 502 and one journal line per minute.
NOTE: a generic engine belongs in agent-tools/lib (L2 work); this is the target-specific minimum until it ships, kept to the same
hook points so the swap is local to this file.
"""

from __future__ import annotations

import http.client
import queue
import re
import select
import socket
import sys
import threading
import time
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from computerlib.targets.chatgpt.shim.rules import (
    CAPTURE_MAX_BYTES,
    OAUTH_STEP_PREFIXES,
    OPEN_COMMENT_SECONDS,
    PEEK_MAX_BYTES,
    Exchange,
    ShimRules,
)

HOP_BY_HOP = frozenset(
    {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade"}
)
MAX_REQUEST_BYTES = 32 * 1024 * 1024
UNAUTHENTICATED_MAX_BYTES = 1024 * 1024  # the OAuth forms and a first MCP probe are tiny; only a request that names a credential may be big
MAX_INFLIGHT_BODY_BYTES = 256 * 1024 * 1024  # request bodies held at once, all connections together
MAX_CONNECTIONS = 256
READ_PIECE = 64 * 1024
BODY_DEADLINE_SECONDS = 300.0
MAX_CHUNK_LINE_BYTES = 1024
MAX_TRAILER_LINES = 32
MAX_TRAILER_BYTES = 8 * 1024
CHUNK_SIZE = re.compile(rb"[0-9A-Fa-f]{1,8}")  # at most 4 GiB, and only hex digits: no sign, no 0x, no whitespace
ERROR_REPORT_SECONDS = 60.0
IDLE_TIMEOUT_SECONDS = 65.0
STREAM_CHUNK = 64 * 1024
STREAM_BUFFER_PIECES = 8  # x STREAM_CHUNK: the most a stalled client can make the shim hold for one stream
STREAM_POLL_SECONDS = 0.25  # how often an idle stream checks that its client is still there


class _UpstreamTruncated(Exception):
    """The upstream ended a response before its declared length or its terminating chunk: the client must not see a clean end."""


class _UpstreamConnection(http.client.HTTPConnection):
    """Keeps the connected socket: `HTTPConnection.sock` is dropped once a response says `Connection: close`, and a thread blocked
    reading the body can only be woken by shutting that socket down."""

    stream_socket: socket.socket | None = None

    def connect(self) -> None:
        super().connect()
        self.stream_socket = self.sock

    def interrupt(self) -> None:
        """Wake a thread blocked reading the body (it sees EOF). The caller closes the connection after that thread has ended."""
        if self.stream_socket is not None:
            try:
                self.stream_socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def end_to_end(headers: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The headers without hop-by-hop ones and without those the Connection header names: they describe one TCP hop."""
    named = {
        token.strip().lower() for name, value in headers if name.lower() == "connection" for token in value.split(",") if token.strip()
    }
    return [(n, v) for n, v in headers if n.lower() not in HOP_BY_HOP and n.lower() not in named]


class _Budget:
    """Bytes of request bodies held in memory at once. A body is buffered whole before it is forwarded, and every byte arrives
    before the upstream has authenticated anything, so the total over all connections is bounded here."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._used = 0
        self._lock = threading.Lock()

    def take(self, size: int) -> bool:
        with self._lock:
            if self._used + size > self._limit:
                return False
            self._used += size
            return True

    def give(self, size: int) -> None:
        with self._lock:
            self._used -= size


class _RateLimitedReport:
    """One journal line per minute for a repeating failure, with how many happened since the last line."""

    def __init__(self, what: str) -> None:
        self._what = what
        self._last = 0.0
        self._since = 0
        self._lock = threading.Lock()

    def report(self, reason: str) -> None:
        with self._lock:
            self._since += 1
            now = time.monotonic()
            if now - self._last < ERROR_REPORT_SECONDS:
                return
            print(f"computer shim: {self._what} ({reason}); {self._since} request(s) since the last report", file=sys.stderr, flush=True)
            self._last = now
            self._since = 0


class ShimServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128

    def __init__(self, listen: tuple[str, int], upstream: tuple[str, int], rules: ShimRules) -> None:
        super().__init__(listen, _Handler)
        self.upstream = upstream
        self.rules = rules
        self.budget = _Budget(MAX_INFLIGHT_BODY_BYTES)
        self._connections = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self._upstream_errors = _RateLimitedReport(f"upstream {upstream[0]}:{upstream[1]} failed")
        self._record_errors = _RateLimitedReport("access log record failed")

    def process_request(self, request: socket.socket | tuple[bytes, socket.socket], client_address: object) -> None:  # pyright: ignore[reportIncompatibleMethodOverride]
        """A connection over the cap is closed at once instead of getting a thread: threads are the unbounded resource here."""
        if not self._connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)  # pyright: ignore[reportArgumentType]

    def process_request_thread(self, request: socket.socket | tuple[bytes, socket.socket], client_address: object) -> None:  # pyright: ignore[reportIncompatibleMethodOverride]
        try:
            super().process_request_thread(request, client_address)  # pyright: ignore[reportArgumentType]
        finally:
            self._connections.release()

    def report_upstream_error(self, reason: str) -> None:
        self._upstream_errors.report(reason)

    def report_record_error(self, reason: str) -> None:
        self._record_errors.report(reason)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = IDLE_TIMEOUT_SECONDS
    server: ShimServer  # pyright: ignore[reportIncompatibleVariableOverride]
    _held = 0  # body bytes this request has charged to the server's budget

    def log_message(self, format: str, *args: object) -> None:
        """The access log is the shim's own; the stdlib's stderr line per request would leak paths with queries."""

    def _handle(self) -> None:
        started = time.monotonic()
        path = self.path.partition("?")[0]
        rules = self.server.rules
        request_headers = self._joined_request_headers()
        kind = rules.peek_kind(self.command, path)
        self._held = 0
        try:
            self._serve(path, started, kind, request_headers)
        finally:
            self.server.budget.give(self._held)
            self._held = 0

    def _serve(self, path: str, started: float, kind: str, request_headers: dict[str, str]) -> None:
        rules = self.server.rules
        body = self._read_body(self._body_cap(path, request_headers))
        if body is None:
            return
        exchange = Exchange(self.command, path, 0, 0, request_headers)
        if kind == "mcp" and len(body) <= PEEK_MAX_BYTES:
            exchange.request_body = body  # judged on the body as read: a chunked request declares no length
        elif kind == "learn" and len(body) <= CAPTURE_MAX_BYTES:
            exchange.request_body = body  # a truncated copy could hide a second client_id: bigger bodies are not captured
        try:
            exchange.status = self._forward(path, body, kind in ("learn", "mcp"), exchange)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            exchange.status = 499
            self.close_connection = True
        except _UpstreamTruncated:
            # The status line is already out, so the only honest signal left is closing the connection: a reused one would read the next
            # response as the missing bytes of this one.
            self.server.report_upstream_error("response truncated")
            exchange.status = 502
            exchange.response_body = None
            self.close_connection = True
        exchange.millis = round((time.monotonic() - started) * 1000)
        try:
            rules.record(exchange)
        except Exception as error:  # noqa: BLE001 - a rules bug must cost one journal line per minute, never the request or a traceback
            self.server.report_record_error(type(error).__name__)

    def _joined_request_headers(self) -> dict[str, str]:
        """Lower-case request headers; a repeated header becomes one comma-joined value (RFC 9110 5.3).

        The label rules read singleton headers (Authorization, Content-Type). The upstream sees every occurrence and may act on another
        one than a last-wins dict would show, so a repeated header must never look like a single clean value: joined, it matches no
        credential or form pattern and the request names no client.
        """
        joined: dict[str, str] = {}
        for name, value in self.headers.items():
            key = name.lower()
            joined[key] = f"{joined[key]}, {value}" if key in joined else value
        return joined

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _handle

    @staticmethod
    def _body_cap(path: str, headers: dict[str, str]) -> int:
        """The most a request may carry: only a request that names a credential may be big, and never an OAuth step."""
        if path.startswith(OAUTH_STEP_PREFIXES) or not headers.get("authorization"):
            return UNAUTHENTICATED_MAX_BYTES
        return MAX_REQUEST_BYTES

    def _read_exactly(self, size: int, into: bytearray) -> bool:
        """Append `size` bytes to `into`, charging the shared budget as they arrive (a client that drips holds only what it sent) and
        within BODY_DEADLINE_SECONDS in total (the socket timeout alone restarts with every byte). False after answering 503 for an
        exhausted budget, 408 for a body that took too long, 400 for a client that left."""
        deadline = time.monotonic() + BODY_DEADLINE_SECONDS
        remaining = size
        while remaining:
            data = self.rfile.read1(min(READ_PIECE, remaining))
            if not data:
                self._reply_error(400)
                return False
            if not self.server.budget.take(len(data)):
                self._reply_error(503)
                return False
            self._held += len(data)
            into += data
            remaining -= len(data)
            if remaining and time.monotonic() > deadline:
                self._reply_error(408)
                return False
        return True

    def _read_body(self, cap: int) -> bytes | None:
        """The request body, decoded from chunked framing if needed; None after answering 4xx for an unusable one.

        Everything here runs before the upstream has authenticated anything, so the framing is parsed strictly: a body that is not
        exactly what its framing declares is a 400 and the connection is closed (a lenient parse lets a raw client read without a limit).
        """
        encoding = self.headers.get("Transfer-Encoding", "").lower()
        length = self.headers.get("Content-Length", "")
        if encoding and length:
            self._reply_error(400)  # RFC 9112 6.1: both at once is how a request gets smuggled; no honest client sends it
            return None
        if "chunked" in encoding:
            return self._read_chunked(cap)
        if not length:
            return b""
        if not length.isdigit() or int(length) > cap:
            self._reply_error(400 if not length.isdigit() else 413)
            return None
        body = bytearray()
        return bytes(body) if self._read_exactly(int(length), body) else None

    def _read_chunked(self, cap: int) -> bytes | None:
        body = bytearray()
        while True:
            size_text = self.rfile.readline(MAX_CHUNK_LINE_BYTES).split(b";", 1)[0].strip()
            if not CHUNK_SIZE.fullmatch(size_text):
                self._reply_error(400)  # also a signed ("-1"), "0x"-prefixed or empty size, which int(..., 16) would accept
                return None
            size = int(size_text, 16)
            if size == 0:
                return bytes(body) if self._skip_trailers() else self._bad_request()
            if len(body) + size > cap:
                self._reply_error(413)
                return None
            if not self._read_exactly(size, body):
                return None
            if self.rfile.readline(3) != b"\r\n":
                self._reply_error(400)
                return None

    def _skip_trailers(self) -> bool:
        """Consume the trailer section up to its blank line; False when it is longer than the shim accepts or the client left."""
        used = 0
        for _ in range(MAX_TRAILER_LINES):
            line = self.rfile.readline(MAX_CHUNK_LINE_BYTES)
            used += len(line)
            if line in (b"\r\n", b"\n"):
                return True
            if not line or used > MAX_TRAILER_BYTES:
                return False
        return False

    def _bad_request(self) -> None:
        self._reply_error(400)

    def _reply_error(self, status: int, text: bytes = b"") -> None:
        self.send_response_only(status)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(text)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(text)
        self.close_connection = True

    def _forward(self, path: str, body: bytes, capture_response: bool, exchange: Exchange) -> int:
        rules = self.server.rules
        headers = end_to_end(list(self.headers.items()))
        headers = [(n, v) for n, v in headers if n.lower() not in ("content-length", "expect")]
        host, port = self.server.upstream
        connection = _UpstreamConnection(host, port, timeout=None)
        try:
            connection.putrequest(self.command, rules.upstream_target(self.path), skip_host=True, skip_accept_encoding=True)
            for name, value in headers:
                connection.putheader(name, value)
            if body or self.command in ("POST", "PUT", "PATCH"):
                connection.putheader("Content-Length", str(len(body)))
            connection.endheaders(body)
            response = connection.getresponse()
        except (OSError, http.client.HTTPException) as error:
            connection.close()
            self.server.report_upstream_error(type(error).__name__)
            self._reply_error(502, b"bad gateway")
            return 502
        try:
            return self._relay(path, response, connection, capture_response, exchange)
        finally:
            response.close()
            connection.close()

    def _relay(
        self, path: str, response: http.client.HTTPResponse, connection: _UpstreamConnection, capture_response: bool, exchange: Exchange
    ) -> int:
        rules = self.server.rules
        upstream_headers = end_to_end(response.getheaders())
        out = rules.response_headers(path, response.status, upstream_headers)
        framed = any(n.lower() == "content-length" for n, _ in out)
        bodiless = self.command == "HEAD" or response.status in (204, 304) or response.status < 200
        chunked = not framed and not bodiless
        self.send_response_only(response.status, response.reason)
        for name, value in out:
            self.send_header(name, value)
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.wfile.flush()
        if bodiless:
            return response.status
        open_comment = rules.wants_open_comment(self.command, path, upstream_headers)
        lengths = [value for name, value in out if name.lower() == "content-length"]
        declared = int(lengths[0]) if len(lengths) == 1 and lengths[0].isdigit() else None
        captured = self._stream(response, connection, chunked, open_comment, capture_response, declared)
        if capture_response:
            exchange.response_body = captured
        return response.status

    def _write_chunk(self, data: bytes, chunked: bool) -> None:
        if chunked:
            self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
        else:
            self.wfile.write(data)

    def _stream(
        self,
        response: http.client.HTTPResponse,
        connection: _UpstreamConnection,
        chunked: bool,
        open_comment: bool,
        capture: bool,
        declared: int | None,
    ) -> bytes | None:
        """Copy the response body out as it arrives; the body up to CAPTURE_MAX_BYTES when asked, None when it was bigger."""
        kept: list[bytes] = []
        size = 0
        pieces = self._pieces(response, connection, open_comment) if chunked or open_comment else self._direct_pieces(response, declared)
        try:
            for piece in pieces:
                self._write_chunk(piece, chunked)
                size += len(piece)
                if capture and size <= CAPTURE_MAX_BYTES:
                    kept.append(piece)
        finally:
            pieces.close()
        if chunked:
            self.wfile.write(b"0\r\n\r\n")
        return b"".join(kept) if capture and size <= CAPTURE_MAX_BYTES else None

    @staticmethod
    def _direct_pieces(response: http.client.HTTPResponse, declared: int | None) -> Generator[bytes]:
        """A response with a known length ends by itself and the client's write backpressure paces the read: no helper thread.

        `read1` returns b"" at an early EOF without raising, so the received length is checked against the declared one.
        """
        received = 0
        while piece := response.read1(STREAM_CHUNK):
            received += len(piece)
            yield piece
        if declared is not None and received != declared:
            raise _UpstreamTruncated

    def _client_gone(self) -> bool:
        """True when the peer closed its end: the socket reports a hang-up, or is readable and a peek returns EOF.

        `poll`, not `select`: a busy shim holds more descriptors than select's 1024 limit. Pipelined bytes are not a disconnect.
        """
        try:
            poller = select.poll()
            poller.register(self.connection, select.POLLIN | select.POLLRDHUP)
            events = [mask for _, mask in poller.poll(0)]
            if any(mask & (select.POLLHUP | select.POLLERR | select.POLLRDHUP) for mask in events):
                return True
            return bool(events) and self.connection.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True

    def _pieces(self, response: http.client.HTTPResponse, connection: _UpstreamConnection, open_comment: bool) -> Generator[bytes]:
        """Upstream body pieces of a stream, read by a helper thread into a bounded queue.

        With `open_comment` one SSE comment is sent when the first piece takes longer than the rules say: Cloudflare's edge holds an
        event stream's headers until the first body byte, so a client that opens the standalone stream of a server with nothing to say
        yet would wait for ever. A stream that speaks first is never touched.
        The consumer polls the client while waiting, so a client that leaves an idle stream ends it: closing this generator (also on a
        write error) sets `cancelled`, which the helper checks between reads and while the queue is full, and shuts the upstream
        socket so a helper blocked in `read` wakes at once.
        """
        pending: queue.Queue[bytes] = queue.Queue(maxsize=STREAM_BUFFER_PIECES)
        cancelled = threading.Event()
        broken = threading.Event()

        def offer(item: bytes) -> None:
            while not cancelled.is_set():
                try:
                    pending.put(item, timeout=STREAM_POLL_SECONDS)
                    return
                except queue.Full:
                    continue

        def pump() -> None:
            try:
                while not cancelled.is_set() and (piece := response.read1(STREAM_CHUNK)):
                    offer(piece)
            except (OSError, http.client.HTTPException, ValueError):
                if not cancelled.is_set():
                    broken.set()  # a stream that ended by an error is not a stream that ended
            offer(b"")

        helper = threading.Thread(target=pump, daemon=True)
        helper.start()
        opened = not open_comment
        try:
            while True:
                try:
                    piece = pending.get(timeout=STREAM_POLL_SECONDS if opened else OPEN_COMMENT_SECONDS)
                except queue.Empty:
                    if not opened:
                        opened = True
                        yield b": open\n\n"
                    elif self._client_gone():
                        return
                    continue
                if not piece:
                    if broken.is_set():
                        raise _UpstreamTruncated
                    return
                yield piece
        finally:
            cancelled.set()
            connection.interrupt()
            helper.join(timeout=STREAM_POLL_SECONDS * 4)
