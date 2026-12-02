"""The verified client label: a User-Agent alone never earns it, and a token request that the proxy might read differently than the
shim names no client (regressions of the #149 review: `?client_id=` parsing, duplicates, truncated bodies, and the flood of anonymous
registrations)."""

from __future__ import annotations

import base64
import json
import socket
from pathlib import Path
from urllib.parse import urlencode

import pytest

from computerlib.targets.chatgpt.shim.clients import MAX_CLIENTS, token_request_client
from tests.chatgpt.shim_harness import Running, jwt, running_shim

OPENAI_UA = "openai-mcp/1.0.0"
CHATGPT = "cid-chatgpt"
LOCAL = "cid-local"
FORM = "application/x-www-form-urlencoded"
REDIRECTS = {CHATGPT: "https://chatgpt.com/connector/oauth/abc123", LOCAL: "http://localhost:9/cb"}


def _json(payload: dict[str, object]) -> bytes:
    return json.dumps(payload).encode()


def _register(shim: Running, client_id: str, redirect: str, user_agent: str = OPENAI_UA) -> None:
    shim.upstream.routes["/.idp/register"] = (
        201,
        {"Content-Type": "application/json"},
        _json({"client_id": client_id, "redirect_uris": [redirect]}),
    )
    shim.request("POST", "/.idp/register", headers={"User-Agent": user_agent, "Content-Type": "application/json"}, body=_json({}))


def _token_step(
    shim: Running, jti: str, body: bytes, content_type: str = FORM, extra: dict[str, str] | None = None, user_agent: str = OPENAI_UA
) -> str:
    """POST /.idp/token with the given request, answered with an access token `jti`; returns the token."""
    shim.upstream.routes["/.idp/token"] = (
        200,
        {"Content-Type": "application/json"},
        _json({"access_token": jwt(jti), "token_type": "Bearer"}),
    )
    shim.request("POST", "/.idp/token", headers={"User-Agent": user_agent, "Content-Type": content_type, **(extra or {})}, body=body)
    return jwt(jti)


def _mcp_call(shim: Running, token: str, user_agent: str = OPENAI_UA) -> None:
    shim.upstream.routes["/mcp"] = (200, {"Content-Type": "application/json"}, b"{}")
    shim.request("POST", "/mcp", headers={"Authorization": f"Bearer {token}", "User-Agent": user_agent}, body=b'{"method":"tools/list"}')


def _labels(shim: Running, at_least: int) -> list[str]:
    return [next(part for part in line.split() if part.startswith("client=")) for line in shim.log_lines(at_least)]


def _both_clients(shim: Running) -> None:
    _register(shim, CHATGPT, REDIRECTS[CHATGPT])
    _register(shim, LOCAL, REDIRECTS[LOCAL])


def test_a_plain_public_client_exchange_is_attributed_and_labelled(tmp_path: Path) -> None:
    with running_shim(tmp_path) as shim:
        _both_clients(shim)
        token = _token_step(shim, "jti-ok", urlencode({"grant_type": "authorization_code", "code": "c", "client_id": CHATGPT}).encode())
        _mcp_call(shim, token)
        labels = _labels(shim, 4)
    assert labels[-2:] == ["client=openai-mcp", "client=openai-mcp"]


AMBIGUOUS = [
    pytest.param(
        f"?client_id={CHATGPT}&client_id={LOCAL}&grant_type=authorization_code".encode(),
        FORM,
        {},
        id="leading-question-mark-then-duplicate",
    ),
    pytest.param(f"?client_id={CHATGPT}&grant_type=authorization_code".encode(), FORM, {}, id="leading-question-mark"),
    pytest.param(f"client_id={CHATGPT}&client_id={LOCAL}".encode(), FORM, {}, id="duplicate-openai-first"),
    pytest.param(f"client_id={LOCAL}&client_id={CHATGPT}".encode(), FORM, {}, id="duplicate-local-first"),
    pytest.param(f"client_id={CHATGPT}&client%5Fid={LOCAL}".encode(), FORM, {}, id="duplicate-through-an-escaped-key"),
    pytest.param(f"client_id={CHATGPT}&pad={'x' * 20000}&client_id={LOCAL}".encode(), FORM, {}, id="duplicate-beyond-the-captured-prefix"),
    pytest.param(f"client_id={CHATGPT}&pad={'x' * 20000}".encode(), FORM, {}, id="body-too-big-to-capture-whole"),
    pytest.param(f"client_id={CHATGPT}".encode(), "application/json", {}, id="not-a-form"),
    pytest.param(f"client_id={CHATGPT}".encode(), "text/plain", {}, id="plain-text"),
    pytest.param(
        f"client_id={CHATGPT}".encode(),
        FORM,
        {"Authorization": f"Basic {base64.b64encode(f'{LOCAL}:'.encode()).decode()}"},
        id="basic-header",
    ),
    pytest.param(
        f"client_id={CHATGPT}".encode(),
        FORM,
        {"Authorization": f"Basic {base64.b64encode(f'{CHATGPT}:'.encode()).decode()}"},
        id="basic-header-agreeing",
    ),
]


@pytest.mark.parametrize(("body", "content_type", "extra"), AMBIGUOUS)
def test_a_token_request_the_proxy_might_read_differently_names_no_client(
    tmp_path: Path, body: bytes, content_type: str, extra: dict[str, str]
) -> None:
    with running_shim(tmp_path) as shim:
        _both_clients(shim)
        token = _token_step(shim, "jti-x", body, content_type, extra)
        _mcp_call(shim, token)
        labels = _labels(shim, 4)
    assert labels[-2:] == ["client=unverified", "client=unverified"]


@pytest.mark.parametrize(
    ("authorization", "content_type", "body", "expected"),
    [
        ("", FORM, b"client_id=abc&grant_type=authorization_code", "abc"),
        ("", "application/x-www-form-urlencoded; charset=UTF-8", b"client_id=abc", "abc"),
        ("", FORM, b"client_id=abc&grant_type=refresh_token", "abc"),
        ("", FORM, b"client_id=abc&grant_type=client_credentials", ""),
        ("", FORM, b"client_id=abc&grant_type=authorization_code&grant_type=client_credentials", ""),
        ("", FORM, b"client_id=a&client_id=b", ""),
        ("", FORM, b"client_id=a&client_id=a", ""),
        ("", FORM, b"?client_id=a", ""),
        ("", FORM, b"a=1&?client_id=a", ""),
        ("", FORM, b"client_id=a%20b", ""),
        ("", FORM, b"client_id=", ""),
        ("", FORM, b"", ""),
        ("", FORM, None, ""),
        ("Basic Zm9vOg==", FORM, b"client_id=a", ""),
        ("", "multipart/form-data; boundary=b", b"client_id=a", ""),
        ("", "", b"client_id=a", ""),
    ],
)
def test_token_request_client_reads_only_an_unambiguous_public_client_form(
    authorization: str, content_type: str, body: bytes | None, expected: str
) -> None:
    assert token_request_client(authorization, content_type, body) == expected


def test_a_forged_user_agent_from_curl_is_unverified_on_every_endpoint(tmp_path: Path) -> None:
    with running_shim(tmp_path) as shim:
        _both_clients(shim)
        token = _token_step(shim, "jti-real", f"client_id={CHATGPT}".encode(), user_agent="curl/8.5")
        _mcp_call(shim, token, user_agent="curl/8.5")
        shim.request("POST", "/mcp", headers={"Authorization": f"Bearer {jwt('never-issued')}", "User-Agent": OPENAI_UA}, body=b"{}")
        labels = _labels(shim, 5)
    assert labels[2:] == ["client=unverified"] * 3


def test_a_forged_user_agent_with_a_foreign_registration_is_unverified(tmp_path: Path) -> None:
    with running_shim(tmp_path) as shim:
        _both_clients(shim)
        token = _token_step(shim, "jti-local", f"client_id={LOCAL}".encode())
        _mcp_call(shim, token)
        labels = _labels(shim, 4)
    assert labels[-2:] == ["client=unverified", "client=unverified"]


def test_a_rejected_call_never_gets_a_verified_label(tmp_path: Path) -> None:
    with running_shim(tmp_path) as shim:
        _both_clients(shim)
        token = _token_step(shim, "jti-ok", f"client_id={CHATGPT}".encode())
        shim.upstream.routes["/mcp"] = (401, {}, b"no")
        shim.request("POST", "/mcp", headers={"Authorization": f"Bearer {token}", "User-Agent": OPENAI_UA}, body=b"{}")
        labels = _labels(shim, 4)
    assert labels[-1] == "client=unverified"


def test_a_flood_of_anonymous_registrations_cannot_evict_a_connected_chatgpt(tmp_path: Path) -> None:
    with running_shim(tmp_path) as shim:
        _register(shim, CHATGPT, REDIRECTS[CHATGPT])
        token = _token_step(shim, "jti-real", f"client_id={CHATGPT}".encode())
        for n in range(MAX_CLIENTS * 2):
            _register(shim, f"anon-{n}", "http://localhost:1/x", user_agent="curl/8")
        _mcp_call(shim, token)
        last = _labels(shim, 3 + MAX_CLIENTS * 2)[-1]
    assert last == "client=openai-mcp"


def test_the_exchanged_client_survives_a_flood_and_a_restart(tmp_path: Path) -> None:
    log_file = tmp_path / "state" / "access.log"
    with running_shim(tmp_path, log_file) as shim:
        _register(shim, CHATGPT, REDIRECTS[CHATGPT])
        token = _token_step(shim, "jti-real", f"client_id={CHATGPT}".encode())
        for n in range(MAX_CLIENTS + 5):
            _register(shim, f"anon-{n}", "http://localhost:1/x", user_agent="curl/8")
    saved = json.loads((tmp_path / "state" / "clients.json").read_text())
    assert saved["exchanged"] == {CHATGPT: "openai"}
    with running_shim(tmp_path, log_file) as shim:
        _mcp_call(shim, token)
        assert _labels(shim, 2 + MAX_CLIENTS + 5 + 1)[-1] == "client=openai-mcp"


def test_a_client_that_only_registered_is_still_evictable_and_never_verified_by_a_flood(tmp_path: Path) -> None:
    """Registration is open to anyone, so a registered-only client is not trusted state worth protecting: the flood bound still holds."""
    with running_shim(tmp_path) as shim:
        _register(shim, CHATGPT, REDIRECTS[CHATGPT])
        for n in range(MAX_CLIENTS + 1):
            _register(shim, f"anon-{n}", "http://localhost:1/x", user_agent="curl/8")
        token = _token_step(shim, "jti-late", f"client_id={CHATGPT}".encode())
        _mcp_call(shim, token)
        assert _labels(shim, 3 + MAX_CLIENTS + 1)[-1] == "client=unverified"


def _raw_token_request(shim: Running, header_lines: list[str], body: bytes) -> None:
    """POST /.idp/token with the given header lines verbatim (http.client cannot repeat a header)."""
    head = "POST /.idp/token HTTP/1.1\r\nHost: x\r\nConnection: close\r\nContent-Type: " + FORM + "\r\n"
    head += "".join(f"{line}\r\n" for line in header_lines) + f"User-Agent: {OPENAI_UA}\r\nContent-Length: {len(body)}\r\n\r\n"
    with socket.create_connection(("127.0.0.1", shim.port), timeout=5) as sock:
        sock.sendall(head.encode() + body)
        while sock.recv(65536):
            pass


@pytest.mark.parametrize(
    "header_lines",
    [
        pytest.param([f"Authorization: Basic {base64.b64encode(f'{LOCAL}:'.encode()).decode()}", "Authorization:"], id="basic-then-empty"),
        pytest.param(["Authorization:", f"Authorization: Basic {base64.b64encode(f'{LOCAL}:'.encode()).decode()}"], id="empty-then-basic"),
        pytest.param(["Content-Type: text/plain"], id="second-content-type"),
    ],
)
def test_a_repeated_singleton_header_names_no_client(tmp_path: Path, header_lines: list[str]) -> None:
    """The upstream authenticates by one Authorization header while a last-wins view of the headers shows another (or none)."""
    with running_shim(tmp_path) as shim:
        _both_clients(shim)
        shim.upstream.routes["/.idp/token"] = (200, {"Content-Type": "application/json"}, _json({"access_token": jwt("jti-dup")}))
        _raw_token_request(shim, header_lines, f"client_id={CHATGPT}".encode())
        _mcp_call(shim, jwt("jti-dup"))
        labels = _labels(shim, 4)
    assert labels[-2:] == ["client=unverified", "client=unverified"]
