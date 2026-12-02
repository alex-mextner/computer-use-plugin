"""The shim's rules: what the chatgpt target needs on top of a plain reverse proxy.

Engine-independent: this module decides, the proxy engine (`proxy.py`) moves bytes. Two jobs:
A. what ChatGPT's connector setup needs and mcp-auth-proxy lacks (RFC 9728 protected-resource discovery, as the MCP authorization
   spec asks):
   1. every 401 that carries no challenge gets
        WWW-Authenticate: Bearer resource_metadata="<external>/.well-known/oauth-protected-resource"
      except under /.auth/ and /.idp/ (the proxy's login pages answer 401 for a wrong password; a Bearer challenge there would confuse
      the browser flow);
   2. /.well-known/oauth-protected-resource/<anything> (the path-suffix form of RFC 9728) is rewritten to the root form the proxy serves.
   3. Cloudflare's edge holds an event stream's response headers until the first body byte, so the idle standalone stream (GET /mcp)
      gets an SSE comment `: open` after OPEN_COMMENT_SECONDS of upstream silence (the engine asks `wants_open_comment`).
B. the access log (see accesslog.py), including the verified client label (see clients.py).
Which requests are logged: every OAuth step (/.idp/*, /.auth/*), every /mcp call that carries an Authorization header, every 5xx.
Everything else (discovery polling, scanners, unauthenticated calls) is collapsed to one line per method+path+status per minute with
suppressed=<n>; /favicon.ico is never logged. For POST /mcp only the JSON-RPC `method` and, for tools/call, the tool `name` are read
from the body, and only when Content-Length is at most PEEK_MAX_BYTES; a bigger or unframed body is logged as rpc=?.
"""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
from dataclasses import dataclass

from computerlib.targets.chatgpt.shim.accesslog import Collapser, Entry, RotatingLog, now_iso, safe_path
from computerlib.targets.chatgpt.shim.clients import PROBE, ClientClass, ClientTable, label, user_agent_kind
from computerlib.targets.chatgpt.shim.jsonish import as_list, as_object, loads

PRM = "/.well-known/oauth-protected-resource"
OAUTH_STEP_PREFIXES = ("/.idp/", "/.auth/")
REGISTER_PATH = "/.idp/register"
TOKEN_PATH = "/.idp/token"
LOGIN_PATH = "/.auth/login"
PEEK_MAX_BYTES = 64 * 1024
CAPTURE_MAX_BYTES = 16 * 1024
OPEN_COMMENT_SECONDS = 0.25
SAFE_TOKEN = re.compile(r"[A-Za-z0-9_./:-]{1,64}")
KNOWN_PATHS = {"/mcp", PRM, "/.well-known/oauth-authorization-server", "/.well-known/openid-configuration"}


def _token(value: object) -> str:
    return value if isinstance(value, str) and SAFE_TOKEN.fullmatch(value) else "?"


def _describe(item: object) -> tuple[str, str]:
    fields = as_object(item)
    method = _token(fields.get("method"))
    if method != "tools/call":
        return method, ""
    return method, _token(as_object(fields.get("params")).get("name"))


def describe_rpc(body: bytes) -> tuple[str, str]:
    """(rpc methods, tool names) of a JSON-RPC body, comma joined; `?` for anything that does not parse."""
    try:
        parsed: object = loads(body)
    except ValueError:
        return "?", ""
    listed = as_list(parsed)
    items = listed[:4] if listed else [parsed]
    described = [_describe(item) for item in items]
    return ",".join(m for m, _ in described), ",".join(t for _, t in described if t)


def _json_payloads(body: bytes) -> list[object] | None:
    """The JSON documents of a POST /mcp response: the body itself, or the `data:` payloads of an SSE-framed one; None when unreadable."""
    text = body.decode("utf-8", "replace").strip()
    if not text:
        return []
    if not text.startswith(("event:", "data:", ":", "id:", "retry:")):
        try:
            return [loads(text)]
        except ValueError:
            return None
    payloads: list[object] = []
    data: list[str] = []
    for line in [*text.splitlines(), ""]:
        if line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
        elif not line.strip() and data:
            try:
                payloads.append(loads("\n".join(data)))
            except ValueError:
                return None
            data = []
    return payloads


def _response_objects(response_body: bytes) -> list[Mapping[str, object]]:
    """The JSON-RPC response objects (no `method` member) of a POST /mcp body, batches flattened; empty when there are none."""
    payloads = _json_payloads(response_body) or []
    objects = [item for payload in payloads for item in (as_list(payload) or [payload])]
    return [fields for fields in map(as_object, objects) if fields and "method" not in fields]


def _failed(fields: Mapping[str, object], is_call: bool) -> bool:
    if "result" not in fields or "error" in fields:
        return True
    return is_call and as_object(fields["result"]).get("isError") is True


def _id_key(value: object) -> tuple[type, object] | None:
    """A JSON-RPC id as a hashable key that keeps its JSON type: 1, true, 1.0 and "1" are four different ids; None for anything else."""
    if isinstance(value, (bool, int, float, str)):
        return type(value), value
    return None


def _requests_with_id(request_body: bytes) -> list[tuple[tuple[type, object], bool]] | None:
    """(id key, is tools/call) of every request that carries an id; None when the body is unreadable or has an id we cannot key."""
    try:
        parsed: object = loads(request_body)
    except ValueError:
        return None
    requests: list[tuple[tuple[type, object], bool]] = []
    for item in as_list(parsed) or [parsed]:
        fields = as_object(item)
        if "method" not in fields or "id" not in fields:
            continue
        key = _id_key(fields["id"])
        if key is None:
            return None
        requests.append((key, fields["method"] == "tools/call"))
    return requests


def rpc_outcome(request_body: bytes | None, response_body: bytes | None) -> str:
    """`ok`/`error`/`` (unknown) for a POST /mcp exchange.

    Every request that carries an id must be answered by a response object with the same id (compared by JSON type and value):
    ok = all answered and each succeeded (`result`, no `error`, and `isError` not true when that request was a tools/call);
    error = some matched response failed (an HTTP 200 can carry `-32602 Unknown tool`, so the status never proves a tool ran).
    Unknown, never success: a body over the capture cap (None), empty (an accepted notification, HTTP 202), non-JSON, only
    notifications in the request, or a request id with no response (a batch answered only in part).
    """
    if request_body is None or response_body is None:
        return ""
    requests = _requests_with_id(request_body)
    if not requests:
        return ""
    answers: dict[tuple[type, object], list[Mapping[str, object]]] = {}
    for fields in _response_objects(response_body):
        key = _id_key(fields.get("id"))
        if key is not None:
            answers.setdefault(key, []).append(fields)
    if any(_failed(fields, is_call) for key, is_call in requests for fields in answers.get(key, [])):
        return "error"
    return "" if any(key not in answers for key, _ in requests) else "ok"


def _collapse_name(path: str) -> str:
    if path.startswith(PRM + "/"):
        return PRM
    if path.startswith(OAUTH_STEP_PREFIXES):
        return path.split("/", 2)[1] + "/*"
    return path if path in KNOWN_PATHS else "(other)"


@dataclass
class Exchange:
    """What the engine reports about a finished request. `request_body`/`response_body` are only filled when `peek` asked for them."""

    method: str
    path: str  # without query
    status: int
    millis: int
    request_headers: Mapping[str, str]  # lower-case names
    request_body: bytes | None = None
    response_body: bytes | None = None


class ShimRules:
    def __init__(self, external_url: str, log: RotatingLog | None, clients: ClientTable) -> None:
        self.external_url = external_url.rstrip("/")
        self._challenge = f'Bearer resource_metadata="{self.external_url}{PRM}"'
        self._log = log
        self._clients = clients
        self._collapser = Collapser()

    def upstream_target(self, target: str) -> str:
        """The request target to send upstream: the path-suffix form of the protected-resource metadata becomes the root form."""
        path, sep, query = target.partition("?")
        return PRM + sep + query if path.startswith(PRM + "/") else target

    def response_headers(self, path: str, status: int, headers: list[tuple[str, str]]) -> list[tuple[str, str]]:
        exempt = path.startswith(("/.auth/", "/.idp/"))
        if status == 401 and not exempt and not any(name.lower() == "www-authenticate" for name, _ in headers):
            return [*headers, ("WWW-Authenticate", self._challenge)]
        return headers

    def wants_open_comment(self, method: str, path: str, headers: list[tuple[str, str]]) -> bool:
        if method != "GET" or path != "/mcp":
            return False
        lowered = {name.lower(): value for name, value in headers}
        content_type = lowered.get("content-type", "").split(";")[0].strip().lower()
        return content_type == "text/event-stream" and "content-length" not in lowered and "content-encoding" not in lowered

    def peek_kind(self, method: str, path: str) -> str:
        """What the engine may copy for `record`: `mcp` (a request body up to PEEK_MAX_BYTES), `learn` (both bodies, capped) or empty."""
        if method != "POST":
            return ""
        if path in (REGISTER_PATH, TOKEN_PATH):
            return "learn"
        return "mcp" if path == "/mcp" else ""

    def record(self, exchange: Exchange) -> None:
        """Log one finished request (or not) and teach the client table from register/token exchanges."""
        signal = self._learn(exchange)
        if self._log is None or exchange.path == "/favicon.ico":
            return
        suppressed = self._suppressed(exchange)
        if suppressed < 0:
            return
        rpc, tool, outcome = ("", "", "")
        if exchange.method == "POST" and exchange.path == "/mcp":
            rpc, tool = describe_rpc(exchange.request_body) if exchange.request_body is not None else ("?", "")
            outcome = rpc_outcome(exchange.request_body, exchange.response_body)
        headers = exchange.request_headers
        authorization = headers.get("authorization", "")
        if exchange.path == "/mcp":
            signal = self._clients.class_of_token(authorization)
        entry = Entry(
            time=now_iso(),
            status=exchange.status,
            method=exchange.method,
            path=safe_path(exchange.path),
            millis=exchange.millis,
            client=label(headers.get("user-agent", ""), exchange.status, signal, bool(authorization)),
            rpc=rpc,
            tool=tool,
            outcome=outcome,
            suppressed=suppressed,
        )
        self._log.write(entry.render())

    def _learn(self, exchange: Exchange) -> ClientClass | None:
        ok = 200 <= exchange.status < 300 and exchange.response_body is not None
        if exchange.method != "POST" or not ok or exchange.response_body is None:
            return None
        if exchange.path == REGISTER_PATH:
            self._clients.learn_registration(exchange.response_body)
        elif exchange.path == TOKEN_PATH:
            return self._clients.learn_token(
                exchange.request_headers.get("authorization", ""),
                exchange.request_headers.get("content-type", ""),
                exchange.request_body,
                exchange.response_body,
            )
        return None

    def _suppressed(self, exchange: Exchange) -> int:
        authorization = exchange.request_headers.get("authorization", "")
        if self._always_logged(exchange, bool(authorization)):
            return 0
        # The CLI's own probes (no credential) collapse among themselves: sharing a key with ChatGPT's identical request would hide
        # ChatGPT's first one.
        who = PROBE if not authorization and user_agent_kind(exchange.request_headers.get("user-agent", "")) == PROBE else ""
        return self._collapser.check(f"{who} {exchange.method} {_collapse_name(exchange.path)} {exchange.status}", time.monotonic())

    @staticmethod
    def _always_logged(exchange: Exchange, has_credential: bool) -> bool:
        """Only what proves something is never collapsed: a server failure, a token issued, a password accepted, a call that carries a
        credential and got through. Everything else, open registration and the login page included, answers anyone without a
        credential, so an unauthenticated flood of it would otherwise roll the whole log over (and the record of earlier tool calls)."""
        if exchange.status >= 500:
            return True
        passed = exchange.status < 400
        if exchange.path == TOKEN_PATH or exchange.path == LOGIN_PATH:
            return passed and exchange.method == "POST"
        return exchange.path == "/mcp" and has_credential and passed
