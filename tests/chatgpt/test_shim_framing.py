"""Request framing at the shim: bodies are parsed before anything is authenticated, so malformed framing is a 400, never an unbounded read.

Regression of the review: a chunk size of `-1` passed `int(..., 16)` and became `read(-1)`, which reads until the client closes, past the
32 MiB cap; malformed chunk delimiters, endless trailers and a body shorter than its Content-Length were accepted as well.
"""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

from tests.chatgpt.shim_harness import Running, running_shim

HEAD = b"POST /mcp HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer t\r\nTransfer-Encoding: chunked\r\n\r\n"


def _exchange(shim: Running, payload: bytes, keep_open: bool = True) -> bytes:
    """Send `payload` and read the answer; the socket stays open (a lenient parser would then wait for more bytes)."""
    with socket.create_connection(("127.0.0.1", shim.port), timeout=4) as sock:
        sock.sendall(payload)
        if not keep_open:
            sock.shutdown(socket.SHUT_WR)
        received = b""
        try:
            while b"\r\n\r\n" not in received:
                piece = sock.recv(4096)
                if not piece:
                    break
                received += piece
        except TimeoutError:
            pass
        return received


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b"-1\r\n", id="negative-size"),
        pytest.param(b"+5\r\nhello\r\n0\r\n\r\n", id="signed-size"),
        pytest.param(b"0x5\r\nhello\r\n0\r\n\r\n", id="hex-prefix"),
        pytest.param(b"\r\n", id="empty-size"),
        pytest.param(b"ffffffffff\r\n", id="size-too-long"),
        pytest.param(b"5\r\nhelloXX0\r\n\r\n", id="no-crlf-after-data"),
        pytest.param(b"5\r\nhello\n0\r\n\r\n", id="lf-only-delimiter"),
        pytest.param(b"5\r\nhel", id="client-leaves-mid-chunk"),
        pytest.param(b"0\r\n" + b"X: y\r\n" * 100, id="endless-trailers"),
        pytest.param(b"0\r\n" + b"X: " + b"y" * 900 + b"\r\n" * 1, id="trailers-never-end"),
    ],
)
def test_a_malformed_chunked_body_is_a_400_and_never_reaches_the_upstream(tmp_path: Path, body: bytes) -> None:
    with running_shim(tmp_path) as shim:
        answer = _exchange(shim, HEAD + body, keep_open=body in (b"-1\r\n", b"\r\n", b"ffffffffff\r\n"))
        assert answer.startswith(b"HTTP/1.1 400"), answer
        assert shim.upstream.seen == []


def test_a_body_shorter_than_its_content_length_is_a_400(tmp_path: Path) -> None:
    with running_shim(tmp_path) as shim:
        answer = _exchange(
            shim, b"POST /mcp HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer t\r\nContent-Length: 50\r\n\r\nshort", keep_open=False
        )
        assert answer.startswith(b"HTTP/1.1 400"), answer
        assert shim.upstream.seen == []


def test_a_well_formed_chunked_body_with_extensions_and_trailers_still_arrives_whole(tmp_path: Path) -> None:
    with running_shim(tmp_path) as shim:
        shim.upstream.routes["/mcp"] = (200, {"Content-Type": "application/json"}, b"{}")
        body = b"5;name=value\r\nhello\r\n6\r\n world\r\nFF\r\n" + b"x" * 255 + b"\r\n0\r\nTrailer-One: 1\r\nTrailer-Two: 2\r\n\r\n"
        answer = _exchange(shim, HEAD + body)
        assert answer.startswith(b"HTTP/1.1 200"), answer
        assert shim.upstream.seen[-1].body == b"hello world" + b"x" * 255
