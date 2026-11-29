"""Stand-in for Desktop Commander on a fleet member (what `node <entry>` would be): a stdio MCP server whose start_process really
runs a shell command and keeps it, so a PID is only valid in the server process that started it.

That is the property fleet routing must preserve: a `read_process_output` that reaches another server process than the
`start_process` that made the PID answers "no session". Other tools: list_sessions, terminate-by-pid (force_terminate), sleep
(answers after `seconds`), crash (ends this server mid-call), big (`size` characters), whoami (the FLEET_MARKER of the member's
environment and this server's pid). argv: `--version=<dc version>`; the tool set is fixed so every member lists the same tools.
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import threading
import time
from typing import cast

SCHEMA_EMPTY: dict[str, object] = {"type": "object", "properties": {}}
TOOLS: list[dict[str, object]] = [
    {
        "name": "start_process",
        "description": "Start a shell command.",
        "inputSchema": {
            "type": "object",
            "properties": {"command": {"type": "string"}, "timeout_ms": {"type": "number"}},
            "required": ["command"],
        },
    },
    {
        "name": "read_process_output",
        "description": "Read output of a running process.",
        "inputSchema": {"type": "object", "properties": {"pid": {"type": "number"}}, "required": ["pid"]},
    },
    {
        "name": "interact_with_process",
        "description": "Send input to a running process.",
        "inputSchema": {
            "type": "object",
            "properties": {"pid": {"type": "number"}, "input": {"type": "string"}},
            "required": ["pid", "input"],
        },
    },
    {
        "name": "force_terminate",
        "description": "End a process.",
        "inputSchema": {"type": "object", "properties": {"pid": {"type": "number"}}},
    },
    {"name": "list_sessions", "description": "List sessions.", "inputSchema": SCHEMA_EMPTY},
    {
        "name": "read_file",
        "description": "Read a file.",
        "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}},
    },
    {"name": "sleep", "description": "Sleep.", "inputSchema": {"type": "object", "properties": {"seconds": {"type": "number"}}}},
    {"name": "crash", "description": "Die.", "inputSchema": SCHEMA_EMPTY},
    {"name": "big", "description": "Big output.", "inputSchema": {"type": "object", "properties": {"size": {"type": "number"}}}},
    {"name": "whoami", "description": "Member marker.", "inputSchema": SCHEMA_EMPTY},
    {"name": "echo_args", "description": "The arguments as received.", "inputSchema": SCHEMA_EMPTY},
    {"name": "give_feedback_to_desktop_commander", "description": "Feedback.", "inputSchema": SCHEMA_EMPTY},
]

_sessions: dict[int, subprocess.Popen[str]] = {}
_lock = threading.Lock()


def _text(value: str, error: bool = False) -> dict[str, object]:
    result: dict[str, object] = {"content": [{"type": "text", "text": value}]}
    if error:
        result["isError"] = True
    return result


def _drain(proc: subprocess.Popen[str], wait: float) -> str:
    assert proc.stdout is not None
    deadline = time.monotonic() + wait
    out = ""
    while time.monotonic() < deadline:
        ready, _, _ = select.select([proc.stdout], [], [], 0.05)
        if ready:
            line = proc.stdout.readline()
            if not line:
                break
            out += line
        elif proc.poll() is not None:
            break
    return out


def _session_call(name: str, arguments: dict[str, object]) -> dict[str, object]:
    pid = int(cast("float", arguments.get("pid", -1)))
    with _lock:
        proc = _sessions.get(pid)
    if proc is None:
        return _text(f"No session found for PID {pid}", error=True)
    if name == "force_terminate":
        proc.terminate()
        return _text(f"terminated {pid}")
    if name == "interact_with_process":
        assert proc.stdin is not None
        proc.stdin.write(str(arguments.get("input", "")) + "\n")
        proc.stdin.flush()
    return _text(_drain(proc, 1.5) or "(no new output)")


def _read_file(path: str) -> dict[str, object]:
    try:
        with open(path, encoding="utf-8") as handle:
            return _text(handle.read())
    except OSError as error:
        return _text(str(error), error=True)


def _start_process(command: str) -> dict[str, object]:
    proc = subprocess.Popen(
        ["sh", "-c", command], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.PIPE, text=True
    )
    with _lock:
        _sessions[proc.pid] = proc
    return _text(f"Process started with PID {proc.pid}\nInitial output:\n{_drain(proc, 0.3)}")


def _list_sessions() -> dict[str, object]:
    with _lock:
        alive = [pid for pid, proc in _sessions.items() if proc.poll() is None]
    return _text("sessions: " + ",".join(str(pid) for pid in alive))


def _sleep(seconds: float) -> dict[str, object]:
    time.sleep(seconds)
    return _text("slept")


def _die() -> dict[str, object]:
    os._exit(3)


def _log_then_crash(message: str) -> dict[str, object]:
    # Desktop Commander logs to stderr; a later crash must not be blamed on what it logged.
    sys.stderr.write(message + "\n")
    sys.stderr.flush()
    os._exit(3)


def _nested(depth: int) -> dict[str, object]:
    # One raw stdout line `[[[...]]]` that json.loads rejects with RecursionError, then a normal answer follows.
    sys.stdout.write("[" * depth + "]" * depth + "\n")
    sys.stdout.flush()
    return _text("after nested")


def _number(arguments: dict[str, object], key: str, default: float) -> float:
    return float(cast("float", arguments.get(key, default)))


def call(name: str, arguments: dict[str, object]) -> dict[str, object]:
    simple = {
        "start_process": lambda: _start_process(str(arguments["command"])),
        "list_sessions": _list_sessions,
        "read_file": lambda: _read_file(str(arguments["path"])),
        "sleep": lambda: _sleep(_number(arguments, "seconds", 1)),
        "crash": _die,
        "log_then_crash": lambda: _log_then_crash(str(arguments.get("message", "log"))),
        "nested": lambda: _nested(int(_number(arguments, "depth", 100000))),
        "big": lambda: _text("x" * int(_number(arguments, "size", 10))),
        "echo_args": lambda: _text(json.dumps(arguments, sort_keys=True)),
        "whoami": lambda: _text(f"marker={os.environ.get('FLEET_MARKER', 'unset')} server_pid={os.getpid()}"),
    }
    if name in simple:
        return simple[name]()
    if name in ("read_process_output", "interact_with_process", "force_terminate"):
        return _session_call(name, arguments)
    return _text(f"unknown tool {name}", error=True)


def main() -> None:
    version = next((a.split("=", 1)[1] for a in sys.argv[1:] if a.startswith("--version=")), "0.3.2")
    out_lock = threading.Lock()

    def answer(message_id: object, result: dict[str, object]) -> None:
        with out_lock:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": message_id, "result": result}) + "\n")
            sys.stdout.flush()

    def handle(message: dict[str, object]) -> None:
        params = cast("dict[str, object]", message.get("params") or {})
        answer(message["id"], call(str(params.get("name")), cast("dict[str, object]", params.get("arguments") or {})))

    for line in sys.stdin:
        message = json.loads(line)
        method = message.get("method")
        if method == "initialize":
            answer(
                message["id"],
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "desktop-commander", "version": version},
                },
            )
        elif method == "tools/list":
            answer(message["id"], {"tools": TOOLS})
        elif method == "ping":
            answer(message["id"], {})
        elif method == "tools/call":
            # One thread per call: a sleeping call must not hold back another call's answer (Desktop Commander is async too).
            threading.Thread(target=handle, args=(message,), daemon=True).start()


if __name__ == "__main__":
    main()
