from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlencode

import pytest

from computerlib.targets.chatgpt.checklist import Checklist
from computerlib.targets.chatgpt.commands.connect import report_timeout, watch
from computerlib.targets.chatgpt.context import load_context
from computerlib.targets.chatgpt.settings import Settings, save_settings
from computerlib.targets.chatgpt.shim.accesslog import RotatingLog
from tests.chatgpt.shim_harness import Running, jwt, running_shim

T = "2026-11-08T10:00:00.000Z"


class Clock:
    def __init__(self, on_sleep: list[str], log: Path) -> None:
        self.now = 0.0
        self._pending = on_sleep
        self._log = log

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        if self._pending:
            with self._log.open("a") as handle:
                handle.write(self._pending.pop(0) + "\n")

    def clock(self) -> float:
        return self.now


def test_the_watch_reports_steps_as_they_arrive_and_stops_when_connected() -> None:
    save_settings(Settings(hostname="h.example.test"))
    ctx = load_context()
    log = ctx.layout.access_log
    log.parent.mkdir(parents=True)
    log.write_text(f"{T} 200 POST /mcp 1ms client=openai-mcp rpc=tools/call tool=old\n")  # before connect started: must be ignored
    clock = Clock(
        [
            f"{T} 201 POST /.idp/register 1ms client=unverified",
            f"{T} 200 POST /mcp 1ms client=openai-mcp rpc=initialize",
            f"{T} 200 POST /mcp 9ms client=openai-mcp rpc=tools/call tool=get_config outcome=ok",
        ],
        log,
    )
    lines: list[str] = []
    checklist = watch(ctx, 600, out=lines.append, sleep=clock.sleep, clock=clock.clock)
    assert checklist.connected
    text = "\n".join(lines)
    assert "registered itself" in text and "opened an MCP session" in text
    assert clock.now < 10


def test_the_watch_gives_up_at_the_timeout_and_the_report_names_what_is_missing() -> None:
    save_settings(Settings(hostname="h.example.test"))
    ctx = load_context()
    clock = Clock([], ctx.layout.access_log)
    checklist = watch(ctx, 5, out=lambda line: None, sleep=clock.sleep, clock=clock.clock)
    assert not checklist.connected
    lines: list[str] = []
    report_timeout(checklist, out=lines.append)
    assert any("No request reached this PC" in line for line in lines)
    assert any("ran a tool" in line for line in lines)


def test_a_partial_progress_report_does_not_claim_silence() -> None:
    checklist = Checklist()
    checklist.done["discovery"] = "x"
    lines: list[str] = []
    report_timeout(checklist, out=lines.append)
    assert not any("No request reached" in line for line in lines)


def test_a_log_rotation_during_the_wait_loses_none_of_the_steps(tmp_path: Path) -> None:
    """The shim's real rotating writer rolls the log over while `connect` waits: the lines the old file held unread still count."""
    save_settings(Settings(hostname="h.example.test"))
    ctx = load_context()
    log = ctx.layout.access_log
    log.parent.mkdir(parents=True)
    log.write_text("")
    writer = RotatingLog(log, max_bytes=400, keep=3)
    pad = f"{T} 200 GET /pad 1ms client=other"

    class Rotating(Clock):
        def sleep(self, seconds: float) -> None:
            self.now += seconds
            if self.round == 0:
                writer.write(f"{T} 201 POST /.idp/register 1ms client=unverified")
                writer.write(f"{T} 200 POST /mcp 1ms client=openai-mcp rpc=initialize")
                while not Path(f"{log}.1").exists():  # the writer rotates once the file would pass its cap
                    writer.write(pad)
                writer.write(f"{T} 200 POST /mcp 1ms client=openai-mcp rpc=tools/list")
            else:
                writer.write(f"{T} 200 POST /mcp 9ms client=openai-mcp rpc=tools/call tool=get_config outcome=ok")
            self.round += 1

        round = 0

    clock = Rotating([], log)
    lines: list[str] = []
    checklist = watch(ctx, 600, out=lines.append, sleep=clock.sleep, clock=clock.clock)
    writer.close()
    text = "\n".join(lines)
    assert checklist.connected
    assert "registered itself" in text and "opened an MCP session" in text


OPENAI_UA = "openai-mcp/1.0.0"
CALL = b'{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"get_config"}}'
UNKNOWN_TOOL = b'{"jsonrpc":"2.0","id":7,"error":{"code":-32602,"message":"Unknown tool: get_config"}}'
RESULT = b'{"jsonrpc":"2.0","id":7,"result":{"content":[{"type":"text","text":"ok"}]}}'


def _register_chatgpt(shim: Running) -> None:
    """The shim learns, from the real register + token exchange, that this token belongs to ChatGPT: only then is a call `openai-mcp`."""
    redirect = "https://chatgpt.com/connector/oauth/abc123"
    shim.upstream.routes["/.idp/register"] = (201, {}, json.dumps({"client_id": "c1", "redirect_uris": [redirect]}).encode())
    shim.upstream.routes["/.idp/token"] = (200, {}, json.dumps({"access_token": jwt("jti-1"), "token_type": "Bearer"}).encode())
    shim.request(
        "POST",
        "/.idp/register",
        headers={"User-Agent": OPENAI_UA, "Content-Type": "application/json"},
        body=json.dumps({"redirect_uris": [redirect]}).encode(),
    )
    form = urlencode({"grant_type": "authorization_code", "code": "ory_ac_x", "client_id": "c1"}).encode()
    shim.request("POST", "/.idp/token", headers={"User-Agent": OPENAI_UA, "Content-Type": "application/x-www-form-urlencoded"}, body=form)


def _call(shim: Running, headers: dict[str, str], payload: bytes) -> None:
    shim.upstream.routes["/mcp"] = (200, headers, payload)
    shim.request("POST", "/mcp", headers={"Authorization": f"Bearer {jwt('jti-1')}", "User-Agent": OPENAI_UA}, body=CALL)


@pytest.mark.parametrize(
    ("headers", "success"),
    [({"Content-Type": "application/json"}, RESULT), ({"Content-Type": "text/event-stream"}, b"event: message\ndata: " + RESULT + b"\n\n")],
    ids=["plain-json", "sse-framed"],
)
def test_an_http_200_jsonrpc_error_is_logged_and_never_connects_but_a_later_real_result_does(
    tmp_path: Path, headers: dict[str, str], success: bytes
) -> None:
    save_settings(Settings(hostname="h.example.test"))
    ctx = load_context()
    with running_shim(tmp_path, ctx.layout.access_log) as shim:
        _register_chatgpt(shim)
        shim.log_lines(at_least=2)

        class Calls(Clock):
            def sleep(self, seconds: float) -> None:
                self.now += seconds
                if self.rounds == 0:
                    _call(shim, {"Content-Type": "application/json"}, UNKNOWN_TOOL)
                    shim.log_lines(at_least=3)
                elif self.rounds == 2:
                    _call(shim, headers, success)
                self.rounds += 1

            rounds = 0

        clock = Calls([], ctx.layout.access_log)
        lines: list[str] = []
        checklist = watch(ctx, 600, out=lines.append, sleep=clock.sleep, clock=clock.clock)
        logged = shim.log_lines(at_least=4)
    assert logged[2].endswith("tool=get_config outcome=error") and logged[3].endswith("tool=get_config outcome=ok")
    assert checklist.connected
    failed_at = next(i for i, line in enumerate(lines) if "the tool failed" in line)
    assert lines[failed_at].lstrip().startswith("[!]") and "another tool call is needed" in lines[failed_at]
    assert "ran a tool" in "\n".join(lines[failed_at + 1 :])


def test_the_watch_without_a_successful_result_times_out_not_connected(tmp_path: Path) -> None:
    save_settings(Settings(hostname="h.example.test"))
    ctx = load_context()
    with running_shim(tmp_path, ctx.layout.access_log) as shim:
        _register_chatgpt(shim)
        shim.log_lines(at_least=2)

        class Calls(Clock):
            def sleep(self, seconds: float) -> None:
                self.now += seconds
                if not self.done:
                    self.done = True
                    _call(shim, {"Content-Type": "application/json"}, UNKNOWN_TOOL)
                    shim.log_lines(at_least=3)

            done = False

        clock = Calls([], ctx.layout.access_log)
        lines: list[str] = []
        checklist = watch(ctx, 5, out=lines.append, sleep=clock.sleep, clock=clock.clock)
    assert not checklist.connected
    assert any("the tool failed" in line for line in lines)


def test_a_batch_whose_tool_call_was_never_answered_does_not_connect(tmp_path: Path) -> None:
    """initialize (id 1) + tools/call (id 7) in one request, a response for id 1 only: the call is unproven, so never `connected`."""
    save_settings(Settings(hostname="h.example.test"))
    ctx = load_context()
    batch = b'[{"jsonrpc":"2.0","id":1,"method":"initialize"},' + CALL + b"]"
    initialize_only = b'{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-06-18"}}'
    with running_shim(tmp_path, ctx.layout.access_log) as shim:
        _register_chatgpt(shim)
        shim.log_lines(at_least=2)

        class Calls(Clock):
            def sleep(self, seconds: float) -> None:
                self.now += seconds
                if not self.done:
                    self.done = True
                    shim.upstream.routes["/mcp"] = (200, {"Content-Type": "application/json"}, initialize_only)
                    shim.request("POST", "/mcp", headers={"Authorization": f"Bearer {jwt('jti-1')}", "User-Agent": OPENAI_UA}, body=batch)
                    shim.log_lines(at_least=3)

            done = False

        clock = Calls([], ctx.layout.access_log)
        checklist = watch(ctx, 5, out=lambda line: None, sleep=clock.sleep, clock=clock.clock)
        logged = shim.log_lines(at_least=3)
    assert "outcome=" not in logged[2]
    assert not checklist.connected


def test_a_clipboard_tool_that_leaves_a_background_process_holding_its_pipes_does_not_hang_connect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """wl-copy and xclip fork a process that serves the clipboard; waiting for the pipes it inherited blocks for as long as it lives."""
    import os
    import time

    from computerlib.targets.chatgpt.commands.connect import copy_to_clipboard

    bin_dir = tmp_path / "clipbin"
    bin_dir.mkdir()
    copied = tmp_path / "copied.txt"
    tool = bin_dir / "wl-copy"
    tool.write_text(f"#!/bin/sh\ncat > {copied}\nsleep 4 &\nexit 0\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    started = time.monotonic()
    assert copy_to_clipboard("https://dc.example.test/mcp") == "wl-copy"
    assert time.monotonic() - started < 3
    assert copied.read_text() == "https://dc.example.test/mcp"
