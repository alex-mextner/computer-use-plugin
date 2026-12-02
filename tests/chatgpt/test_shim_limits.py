"""Resource limits and hostile input at the shim, which parses bodies before anything is authenticated (review round 4).

An unauthenticated client must not be able to make the shim hold gigabytes (a body is buffered whole before it is forwarded), and
hostile JSON must never make a request vanish from the access log or write extra physical lines into it.
"""

from __future__ import annotations

import base64
import socket
import time
from pathlib import Path

import pytest

from computerlib.targets.chatgpt.shim import proxy
from computerlib.targets.chatgpt.shim.clients import ClientTable
from computerlib.targets.chatgpt.shim.rules import describe_rpc
from tests.chatgpt.shim_harness import Running, running_shim

MIB = 1024 * 1024
DEEP = b"[" * 10001


def _answer(sock: socket.socket) -> bytes:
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


def _declared(shim: Running, head: str) -> bytes:
    """Send only the request head: a shim that decides from the declared length answers without waiting for the body."""
    with socket.create_connection(("127.0.0.1", shim.port), timeout=3) as sock:
        sock.sendall(head.encode())
        return _answer(sock)


def test_a_large_body_without_credentials_is_refused_before_it_is_read(tmp_path: Path) -> None:
    with running_shim(tmp_path) as shim:
        answer = _declared(shim, f"POST /mcp HTTP/1.1\r\nHost: x\r\nContent-Length: {2 * MIB}\r\n\r\n")
        assert answer.startswith(b"HTTP/1.1 413"), answer
        assert shim.upstream.seen == []


@pytest.mark.parametrize("path", ["/.idp/register", "/.idp/token", "/.auth/login"])
def test_the_oauth_steps_never_take_a_large_body_whatever_header_they_carry(tmp_path: Path, path: str) -> None:
    with running_shim(tmp_path) as shim:
        answer = _declared(shim, f"POST {path} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer junk\r\nContent-Length: {2 * MIB}\r\n\r\n")
        assert answer.startswith(b"HTTP/1.1 413"), answer


def test_a_chunked_body_without_credentials_stops_at_the_small_cap(tmp_path: Path) -> None:
    with running_shim(tmp_path) as shim:
        head = b"POST /mcp HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n"
        with socket.create_connection(("127.0.0.1", shim.port), timeout=3) as sock:
            sock.sendall(head + b"%x\r\n" % (2 * MIB))
            assert _answer(sock).startswith(b"HTTP/1.1 413")
        assert shim.upstream.seen == []


def test_a_credentialed_mcp_request_may_still_carry_a_large_body(tmp_path: Path) -> None:
    with running_shim(tmp_path) as shim:
        shim.upstream.routes["/mcp"] = (200, {"Content-Type": "application/json"}, b"{}")
        status, _, _ = shim.request("POST", "/mcp", headers={"Authorization": "Bearer t"}, body=b"x" * (2 * MIB))
        assert status == 200
        assert len(shim.upstream.seen[-1].body) == 2 * MIB


def test_the_bodies_held_at_once_are_bounded_across_connections(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(proxy, "MAX_INFLIGHT_BODY_BYTES", MIB)
    with running_shim(tmp_path) as shim:
        head = f"POST /mcp HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer t\r\nContent-Length: {4 * MIB}\r\n\r\n".encode()
        hog = socket.create_connection(("127.0.0.1", shim.port), timeout=3)
        try:
            hog.sendall(head + b"x" * (700 * 1024))  # holds 700 KiB of the 1 MiB budget and then goes quiet
            other = socket.create_connection(("127.0.0.1", shim.port), timeout=3)
            try:
                other.sendall(head + b"x" * (700 * 1024))
                assert _answer(other).startswith(b"HTTP/1.1 503")
            finally:
                other.close()
        finally:
            hog.close()
        assert shim.upstream.seen == []


def test_a_body_that_drips_is_cut_off_after_its_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(proxy, "BODY_DEADLINE_SECONDS", 0.5)
    with running_shim(tmp_path) as shim:
        with socket.create_connection(("127.0.0.1", shim.port), timeout=5) as sock:
            sock.sendall(b"POST /mcp HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer t\r\nContent-Length: 1000\r\n\r\n")
            for _ in range(10):
                time.sleep(0.2)
                try:
                    sock.sendall(b"x")
                except OSError:
                    break
            assert _answer(sock).startswith(b"HTTP/1.1 408")
        assert shim.upstream.seen == []


def test_the_budget_is_given_back_when_a_request_ends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(proxy, "MAX_INFLIGHT_BODY_BYTES", MIB)
    with running_shim(tmp_path) as shim:
        shim.upstream.routes["/mcp"] = (200, {"Content-Type": "application/json"}, b"{}")
        for _ in range(5):
            status, _, _ = shim.request("POST", "/mcp", headers={"Authorization": "Bearer t"}, body=b"x" * (700 * 1024))
            assert status == 200


def test_connections_beyond_the_cap_are_dropped_not_given_a_thread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(proxy, "MAX_CONNECTIONS", 2)
    with running_shim(tmp_path) as shim:
        shim.upstream.routes["/mcp"] = (200, {"Content-Type": "application/json"}, b"{}")
        idle = [socket.create_connection(("127.0.0.1", shim.port), timeout=3) for _ in range(2)]
        try:
            with socket.create_connection(("127.0.0.1", shim.port), timeout=3) as third:
                third.sendall(b"GET /mcp HTTP/1.1\r\nHost: x\r\n\r\n")
                assert _answer(third) == b""
            idle[0].close()
            status, _, _ = shim.request("GET", "/mcp")
            assert status == 200
        finally:
            for sock in idle:
                sock.close()


def test_a_deeply_nested_body_is_logged_like_any_other_unreadable_one(tmp_path: Path) -> None:
    assert describe_rpc(DEEP) == ("?", "")
    with running_shim(tmp_path) as shim:
        shim.request("POST", "/mcp", headers={"Authorization": "Bearer t"}, body=DEEP)
        lines = shim.log_lines()
    assert len(lines) == 1
    assert " rpc=?" in lines[0]


def test_a_deeply_nested_token_claim_names_no_client() -> None:
    payload = base64.urlsafe_b64encode(DEEP).rstrip(b"=").decode()
    assert ClientTable(None).class_of_token(f"Bearer a.{payload}.c") is None


def test_a_failing_rule_costs_one_journal_line_not_a_traceback_per_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*_: object) -> None:
        raise RuntimeError("rules bug")

    monkeypatch.setattr("computerlib.targets.chatgpt.shim.rules.describe_rpc", boom)
    with running_shim(tmp_path) as shim:
        shim.upstream.routes["/mcp"] = (200, {"Content-Type": "application/json"}, b"{}")
        for _ in range(3):
            status, _, _ = shim.request("POST", "/mcp", headers={"Authorization": "Bearer t"}, body=b"{}")
            assert status == 200
        shim.request("GET", "/.well-known/oauth-protected-resource")
    err = capsys.readouterr().err
    assert "Traceback" not in err
    assert err.count("access log record failed") == 1


def test_a_trailing_newline_never_survives_into_a_log_field() -> None:
    assert describe_rpc(b'{"method": "x\\n"}') == ("?", "")
    batch = b'[{"method": "tools/call", "params": {"name": "t\\n"}}]'
    assert describe_rpc(batch) == ("tools/call", "?")


def test_a_flood_of_failing_requests_cannot_roll_the_log_over(tmp_path: Path) -> None:
    with running_shim(tmp_path) as shim:
        shim.upstream.routes["/mcp"] = (401, {}, b"{}")
        for _ in range(30):
            shim.request("GET", "/.idp/nothing")
            shim.request("POST", "/.auth/login", body=b"password=x")
            shim.request("POST", "/mcp", headers={"Authorization": "Bearer bogus"}, body=b"{}")
        lines = shim.log_lines(at_least=3)
    assert len(lines) <= 6, lines


def test_successful_oauth_steps_and_calls_are_still_always_logged(tmp_path: Path) -> None:
    with running_shim(tmp_path) as shim:
        shim.upstream.routes["/.idp/token"] = (200, {"Content-Type": "application/json"}, b"{}")
        shim.upstream.routes["/mcp"] = (200, {"Content-Type": "application/json"}, b"{}")
        for _ in range(3):
            shim.request("POST", "/.idp/token", body=b"grant_type=authorization_code")
            shim.request("POST", "/mcp", headers={"Authorization": "Bearer t"}, body=b"{}")
        assert len(shim.log_lines(at_least=6)) == 6


def test_a_flood_of_anonymous_registrations_cannot_roll_the_log_over(tmp_path: Path) -> None:
    """Registration is open to anyone and answers 201 without a credential: it is the cheapest way to push history out of the log."""
    with running_shim(tmp_path) as shim:
        shim.upstream.routes["/.idp/register"] = (201, {"Content-Type": "application/json"}, b'{"client_id": "a", "redirect_uris": []}')
        for _ in range(30):
            shim.request("POST", "/.idp/register", body=b"{}")
            shim.request("GET", "/.auth/login")
        lines = shim.log_lines(at_least=2)
    assert len(lines) <= 4, lines


def test_a_chunked_mcp_request_is_logged_with_its_method_and_outcome(tmp_path: Path) -> None:
    """The body is read whole before it is forwarded, so what is peeked at follows the body, not the declared Content-Length."""
    with running_shim(tmp_path) as shim:
        shim.upstream.routes["/mcp"] = (200, {"Content-Type": "application/json"}, b'{"jsonrpc":"2.0","id":1,"result":{}}')
        body = b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
        head = b"POST /mcp HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer t\r\nTransfer-Encoding: chunked\r\n\r\n"
        with socket.create_connection(("127.0.0.1", shim.port), timeout=3) as sock:
            sock.sendall(head + b"%x\r\n" % len(body) + body + b"\r\n0\r\n\r\n")
            assert _answer(sock).startswith(b"HTTP/1.1 200")
        lines = shim.log_lines()
    assert "rpc=tools/list" in lines[0] and "outcome=ok" in lines[0]


def test_both_framing_headers_at_once_are_refused(tmp_path: Path) -> None:
    with running_shim(tmp_path) as shim:
        head = b"POST /mcp HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer t\r\nContent-Length: 10\r\nTransfer-Encoding: chunked\r\n\r\n"
        with socket.create_connection(("127.0.0.1", shim.port), timeout=3) as sock:
            sock.sendall(head + b"0\r\n\r\n")
            assert _answer(sock).startswith(b"HTTP/1.1 400")
        assert shim.upstream.seen == []
