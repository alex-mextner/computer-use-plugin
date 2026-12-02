"""A real `computer mcp serve` hub (this checkout, a stub Desktop Commander under it) wired to the fake members of a FleetWorld.

Everything above the node boundary is real: the relay, the fleet hub, the ssh session code, the member's own
`computer mcp serve --local-only`. `start_hub` leaves the hub's key authorised on every member whose name is in `authorized`.
`ScriptedSession`/`SessionFactory` are the other way in: an in-process `Hub` over sessions the test scripts (races, no processes).
"""

from __future__ import annotations

import itertools
import json
import os
import sys
import threading
import time
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest

from computerlib.cli import main
from computerlib.fleet import config as fleet_config
from computerlib.fleet import ssh
from computerlib.fleet.session import IDENTITY_KEY, UNREACHABLE, CallTimeout, MemberError, RequestCancelled
from computerlib.jsonvalue import as_dict
from tests.fakes import MINIMAL_PATH, fake_node, fake_npm
from tests.fleet.world import STUB_MEMBER, FakeMember, FleetWorld
from tests.mcp_session import McpSession, items, result_texts

SERVE = [sys.executable, "-m", "computerlib.cli", "mcp", "serve"]
HUB_MARKER = "marker-hub"


def install_stub_dc(directory: Path, monkeypatch: pytest.MonkeyPatch, shims: Path, version: str = "0.3.2") -> None:
    """The hub machine's own Desktop Commander: `computer mcp install` of this checkout with the stub as node."""
    fake_node(directory, f"--version={version}", stub=STUB_MEMBER)
    fake_npm(directory)
    monkeypatch.setenv("PATH", f"{directory}:{shims}:{MINIMAL_PATH}")
    assert main(["mcp", "install"]) == 0


def authorize(member: FakeMember, public_key: str, computer: str = "computer") -> None:
    line = ssh.authorized_line(fleet_config.Member(name=member.name, ssh=member.name, computer=computer), public_key)
    member.authorized_keys.parent.mkdir(parents=True, exist_ok=True)
    member.authorized_keys.write_text(line + "\n")


def pin_host_key(member: FakeMember) -> None:
    ssh.pin_host_keys([f"{member.name} {member.host_key_line}"])


@dataclass
class RunningHub:
    session: McpSession
    stderr_path: Path

    def tools(self, timeout: float = 10) -> list[dict[str, object]]:
        return [as_dict(tool) for tool in items(self.session.request("tools/list", {}, timeout), "tools")]

    def call(
        self, name: str, arguments: dict[str, object] | None = None, machine: str | None = None, timeout: float = 30
    ) -> dict[str, object]:
        given = dict(arguments or {})
        if machine is not None:
            given["machine"] = machine
        return self.session.call(name, given, timeout)

    def text(self, name: str, arguments: dict[str, object] | None = None, machine: str | None = None, timeout: float = 30) -> str:
        return "\n".join(result_texts(self.call(name, arguments, machine, timeout)))

    def machines(self) -> dict[str, dict[str, object]]:
        listed = json.loads(self.text("list_machines"))
        return {str(as_dict(row)["name"]): as_dict(row) for row in listed["machines"]}

    def log(self) -> str:
        return self.stderr_path.read_text()


@contextmanager
def start_hub(
    world: FleetWorld,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    members: Sequence[FakeMember],
    *,
    authorized: Sequence[str] | None = None,
    settings: str = "",
    extra_member_toml: dict[str, str] | None = None,
    terminal_only: bool = False,
    raw_toml: str | None = None,
) -> Generator[RunningHub]:
    install_stub_dc(tmp_path / "hubbin", monkeypatch, world.shims)
    ssh.ensure_key("test-hub")
    public = ssh.public_key()
    allowed = {m.name for m in members} if authorized is None else set(authorized)
    for member in members:
        pin_host_key(member)
        if member.name in allowed:
            authorize(member, public)
    toml = ["[settings]", settings]
    for member in members:
        toml += ["", f"[members.{member.name}]", f'ssh = "{member.name}"', (extra_member_toml or {}).get(member.name, "")]
    fleet_config.config_path().parent.mkdir(parents=True, exist_ok=True)
    fleet_config.config_path().write_text(raw_toml if raw_toml is not None else "\n".join(toml) + "\n")
    stderr_path = tmp_path / "hub.stderr"
    env = {**os.environ, "FLEET_MARKER": HUB_MARKER}
    with (
        stderr_path.open("wb") as stderr,
        McpSession([*SERVE, *(["--terminal-only"] if terminal_only else [])], env, stderr) as session,
    ):
        session.initialize(timeout=20)
        yield RunningHub(session, stderr_path)


class ScriptedSession:
    """In-process stand-in for `MemberSession` (the hub's `MemberSession` name is replaced by a `SessionFactory`): a session
    whose start, calls and close the test controls with events, so races of the hub's own bookkeeping are exercised without
    processes or sleeps. A tools/call is answered `done` when `release` is called for its id (at once unless the factory holds
    calls), and raises RequestCancelled once `abandon` was called for it, as the real session does."""

    def __init__(self, factory: SessionFactory, name: str, argv: Sequence[str]) -> None:
        self.factory = factory
        self.name = name
        self.argv = list(argv)
        self.inflight = 0
        self.last_used = time.monotonic()
        self.closed = threading.Event()
        self.closing = threading.Event()
        self.starting = threading.Event()  # set once the hub is inside `start`: the handshake is in flight
        self.requests: list[tuple[int, str, dict[str, object]]] = []
        self.arrived = threading.Event()
        self.id_published = threading.Event()
        self.notifications: list[tuple[str, dict[str, object]]] = []
        self.abandoned: list[int] = []
        self._ids = itertools.count(1)
        self._gates: dict[int, threading.Event] = {}
        self._lock = threading.Lock()

    def start(self, hub_version: str, timeout: float) -> dict[str, object]:
        del hub_version
        self.factory.start_timeouts.append(timeout)
        self.starting.set()
        if self.factory.start_gate is not None:
            assert self.factory.start_gate.wait(30), "the test never released the session start"
        if self.factory.start_errors:
            raise self.factory.start_errors.pop(0)
        if self.factory.start_error is not None:
            raise self.factory.start_error
        if self.factory.handshake_seconds > timeout:  # a member that cold-starts slower than the hub waits: no answer in time
            raise MemberError(
                UNREACHABLE, f"the session to {self.name} failed: no answer to the MCP handshake within {timeout:g} s"
            )
        return {"serverInfo": {"name": "desktop-commander", "version": "0.3.2"}, "_meta": {IDENTITY_KEY: {"hostname": self.name}}}

    def alive(self) -> bool:
        return not self.closed.is_set()

    def close(self) -> None:
        self.closing.set()
        if self.factory.close_gate is not None:
            assert self.factory.close_gate.wait(30), "the test never released the session close"
        self.closed.set()
        with self._lock:
            for gate in self._gates.values():
                gate.set()

    def request(
        self, method: str, params: dict[str, object], timeout: float, on_id: Callable[[int], None] | None = None
    ) -> dict[str, object]:
        request_id = next(self._ids)
        gate = threading.Event()
        with self._lock:
            self._gates[request_id] = gate
        if on_id is not None:
            on_id(request_id)
        if self.factory.after_id is not None:  # the window between publishing the id and writing the request
            self.id_published.set()
            assert self.factory.after_id.wait(30), "the test never released the request"
        if request_id in self.abandoned:
            raise RequestCancelled  # abandoned before it was written: like the real session, it is never sent
        self.requests.append((request_id, method, params))
        self.arrived.set()
        if method == "tools/call" and self.factory.hold_calls and not gate.wait(timeout):
            raise CallTimeout
        if request_id in self.abandoned:
            raise RequestCancelled
        if self.closed.is_set():
            raise MemberError(UNREACHABLE, "closed")
        if method == "ping" and self.factory.ping_error is not None:
            raise self.factory.ping_error
        if self.factory.fail_calls_with is not None:
            raise self.factory.fail_calls_with
        result: dict[str, object] = {} if method == "ping" else {"content": [{"type": "text", "text": f"done by {self.name}"}]}
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def notify(self, method: str, params: dict[str, object]) -> None:
        if self.factory.notify_gate is not None:  # a member that stopped reading: the write blocks
            assert self.factory.notify_gate.wait(30), "the test never released the notify"
        self.notifications.append((method, params))

    def abandon(self, request_id: int) -> None:
        self.abandoned.append(request_id)
        with self._lock:
            gate = self._gates.get(request_id)
        if gate is not None:
            gate.set()

    def release(self, request_id: int) -> None:
        with self._lock:
            self._gates[request_id].set()


class SessionFactory:
    """What the hub calls instead of the `MemberSession` class; keeps every session it made, in order."""

    def __init__(self) -> None:
        self.made: list[ScriptedSession] = []
        self.hold_calls = False
        self.start_gate: threading.Event | None = None
        self.start_timeouts: list[float] = []  # the timeout every `start` was given, in order
        self.handshake_seconds = (
            0.0  # simulated time a cold start takes: longer than the timeout it was given fails like a real one
        )
        self.close_gate: threading.Event | None = None
        self.start_error: MemberError | None = None
        self.start_errors: list[MemberError] = []  # failures the next starts raise, one each, in order; then starts succeed
        self.fail_calls_with: Exception | None = None
        self.after_id: threading.Event | None = None
        self.notify_gate: threading.Event | None = None
        self.ping_error: CallTimeout | MemberError | None = None

    def __call__(self, name: str, argv: Sequence[str]) -> ScriptedSession:
        made = ScriptedSession(self, name, argv)
        self.made.append(made)
        return made


def write_fleet(members: dict[str, str], settings: str = "") -> None:
    """fleet.toml of the hermetic config home: `members` maps a name to its ssh target."""
    lines = ["[settings]", settings]
    for name, target in members.items():
        lines += ["", f"[members.{name}]", f'ssh = "{target}"']
    path = fleet_config.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")


def until(condition: Callable[[], bool], what: str, timeout: float = 10.0) -> None:
    """Fail the test unless `condition` becomes true within `timeout` seconds (polling: the hub's threads give no hook)."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"never happened: {what}"
        time.sleep(0.01)
