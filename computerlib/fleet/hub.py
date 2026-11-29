"""The hub side of fleet mode: what `computer mcp serve` does on top of the plain relay when fleet.toml has members.

WHAT it changes, and nothing else (everything it does not name goes through the relay byte for byte):
  * tools/list: every tool's inputSchema gets an optional string `machine` (enum of `local` and the members, default `local`), and
    one tool is added, `list_machines`. The member tool sets are the hub's by construction (the same pinned release), so this
    answer is made from the hub's own Desktop Commander and never waits on a member.
  * tools/call with `machine` = a member: the call, minus `machine`, goes to that member's one persistent stdio session and its
    answer comes back under the caller's own id; `machine` = `local` or absent: the hub's Desktop Commander, as before (minus
    `machine`). An unknown name is refused with the list of valid ones.
  * `list_machines` is answered here.
  * `start_process` and `list_sessions` answers get a last text item `[machine: <name>]`, so a model that later reads a PID knows
    where it lives. The item is appended, DC's own text is never edited.
  * a client cancelling a call that runs on a member ends it at once: the member is told, the hub's wait for the answer stops, and
    nothing is replied (the client no longer wants an answer).
WITHOUT MEMBERS nothing changes for a call that has no `machine`. A call that names a machine other than `local` is refused (never
run on the hub): a client may still hold the schema of a fleet that has since been emptied, or fleet.toml may not parse (a file
that never parsed is "broken", not "no fleet"; a previous good one keeps being served).
INVARIANTS: a member that is down, slow or gone costs only the calls addressed to it: they answer `isError` naming the machine
and the cause, other machines and tools/list are unaffected (calls run on their own threads, sessions are per member and locked
per member). Every call gets one answer unless its client cancelled it: an unexpected error inside the hub is answered as an
error, never left to end the thread that reads the client. Sessions start lazily, restart after a failure, and close after
`idle_seconds` without a call (a memory-tight member keeps no Desktop Commander it is not using; the PIDs of a closed session are
gone, which the README says). A session belongs to the member as fleet.toml described it when it started: another ssh target,
user or `computer` path, or a removal, closes it. One log line per forwarded call goes to stderr (machine, tool, status,
milliseconds; never arguments or output). A fleet.toml edit is picked up within a second, so `fleet add` needs no restart (the
model sees the new `machine` values when the client refreshes the tool list). `list_machines` runs one probe round at a time and
reuses a status younger than fleet_status.CACHE_MAX_AGE; it never counts as a use of a session.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import cast

from computerlib import package_version
from computerlib.dc_relay import encode, error_line, reply_id, result_line, text_result
from computerlib.fleet import config as fleet_config
from computerlib.fleet import status as fleet_status
from computerlib.fleet.config import LOCAL, FleetConfig, Member
from computerlib.fleet.identity import Identity, gather
from computerlib.fleet.session import (
    DISABLED,
    ONLINE,
    UNREACHABLE,
    CallTimeout,
    MemberError,
    MemberSession,
    RequestCancelled,
)
from computerlib.fleet.ssh import session_argv
from computerlib.jsonvalue import as_dict, is_object

LIST_MACHINES = "list_machines"
# Tools whose answers carry an id the model uses later (a PID): their answers say which machine it belongs to.
ANNOTATED = frozenset({"start_process", "list_sessions"})
MAX_IN_FLIGHT = 64
# A local call that is never answered (cancelled, or its answer lost) must not stay remembered forever.
_MAX_LOCAL_CALLS = 1024
_RELOAD_SECONDS = 1.0
_PING_SECONDS = 5.0
_PROBE_SECONDS = 10.0
_REAP_MAX = 5.0
_REAP_MIN = 0.25
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_NOT_FINITE = "an argument is not a finite JSON number (such as 1e999, which overflows to Infinity); nothing was run"

LIST_MACHINES_TOOL: dict[str, object] = {
    "name": LIST_MACHINES,
    "description": (
        "List the machines this connection can run tools on. Every other tool takes an optional `machine` argument naming one of "
        "them (default `local`). Returns, for each machine: name, state (online, offline, pending-auth, unreachable or "
        "disabled), the reason when it is not online, when it was last seen, hostname, OS and CPU, versions, free memory and "
        "whether write_pdf "
        "works. Call it before starting work on another machine, and when a call to a machine fails."
    ),
    "inputSchema": {"type": "object", "properties": {}},
    "annotations": {
        "title": "List machines",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
}


def _write_stderr(text: str) -> None:
    """One log line on fd 2 (raw writes, as dc_relay.Output does for stdout: a buffered stream's lock held at exit aborts the
    interpreter). Control characters are escaped: tool names come from clients and versions from members."""
    clean = _CONTROL.sub(lambda m: f"\\x{ord(m.group()):02x}", text)
    data = memoryview(f"{clean}\n".encode(errors="replace"))
    try:
        while data:
            data = data[os.write(2, data) :]
    except OSError:
        pass  # stderr closed: there is nowhere to log to


def machine_description(names: list[str]) -> str:
    return (
        f"Which machine runs this call: one of {', '.join(names)}. Default `{LOCAL}` (the machine this connection runs on). "
        "Files, commands, processes and PIDs belong to the machine that ran them: pass the same `machine` to "
        "read_process_output, "
        "interact_with_process, force_terminate and list_sessions as to the start_process that created the process. "
        f"`{LIST_MACHINES}` shows which machines are online."
    )


def _iso(epoch: float | None) -> str | None:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if epoch is not None else None


def _same_route(now: Member | None, then: Member) -> bool:
    """Would a session started for `then` still connect where and how `now` says? Only ssh, user and `computer` decide that (a
    note or a limit changing must not cost the member its PIDs; `enabled` is checked by the callers that need it)."""
    return now is not None and now.enabled and (now.ssh, now.user, now.computer) == (then.ssh, then.user, then.computer)


@dataclass
class _Open:
    """A started session and the member as fleet.toml described it then: a session never outlives that description."""

    member: Member
    session: MemberSession


class Hub:
    def __init__(self, finish: Callable[[bytes], bytes]) -> None:
        """`finish` is the relay's own cleaning of a server line (survey text, the terminal profile): what a member's answer goes
        through before the caller sees it, exactly as an answer of the local Desktop Commander does."""
        self._finish = finish
        self._config = FleetConfig()
        self._config_key: tuple[int, int] | None = None
        self._config_checked = 0.0
        self._config_lock = threading.Lock()
        self._broken = False  # fleet.toml exists but does not parse, and no earlier version of it was ever served
        self._sessions: dict[str, _Open] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._status: dict[str, fleet_status.MemberStatus] = fleet_status.load_cache()
        self._pending: dict[str, tuple[MemberSession, int]] = {}
        self._remote: set[str] = set()  # keys of the calls running on a member, from their routing to their end
        self._cancelled: set[str] = set()  # keys of the _remote calls whose client cancelled before the member's id was known
        self._local_calls: dict[str, str] = {}
        self._own_machine: frozenset[str] = frozenset()
        self._state_lock = threading.Lock()
        self._machines_lock = threading.Lock()
        self._local_identity: tuple[float, Identity] | None = None
        self._slots = threading.BoundedSemaphore(MAX_IN_FLIGHT)
        self._reaper: threading.Thread | None = None
        self._closing = threading.Event()
        self._warned: set[str] = set()

    # ---- configuration --------------------------------------------------------------------------------------------------

    def config(self) -> FleetConfig:
        """fleet.toml as of the last second; a file that does not parse keeps the previous good one (and says so once). Sessions
        a reload made stale are closed here after the lock is released: closing takes up to seconds, and every dispatch reads
        the configuration."""
        with self._config_lock:
            stale = self._reload()
            current = self._config
        for session in stale:
            session.close()
        return current

    def _reload(self) -> list[MemberSession]:
        now = time.monotonic()
        if now - self._config_checked < _RELOAD_SECONDS:
            return []
        self._config_checked = now
        path = fleet_config.config_path()
        try:
            stat = path.stat()
        except OSError:
            self._config, self._config_key, self._broken = FleetConfig(), None, False
            return self._take_stale()
        key = (stat.st_mtime_ns, stat.st_size)
        if key == self._config_key:
            return []
        self._config_key = key
        try:
            loaded = fleet_config.parse(path.read_text(encoding="utf-8"))
        except Exception as error:  # noqa: BLE001 - AgentToolError, OSError, ValueError: keep serving the last good fleet
            self._broken = True
            kept = "keeping the previous fleet" if self._config.members else "no machine but local is served until it is fixed"
            self._warn_once(f"fleet.toml ignored, {kept}: {error}")
            return []
        self._config, self._broken = loaded, False
        return self._take_stale()

    def _take_stale(self) -> list[MemberSession]:
        """The sessions of members that left fleet.toml, were disabled or were changed there, taken out of use (to be closed)."""
        current = {member.name: member for member in self._config.members if member.enabled}
        with self._state_lock:
            gone = [name for name, opened in self._sessions.items() if not _same_route(current.get(name), opened.member)]
            return [self._sessions.pop(name).session for name in gone]

    def active(self) -> bool:
        return bool(self.config().members)

    def own_tools(self) -> frozenset[str]:
        """The tools this hub answers itself: `list_machines`, while there are members (without them the relay treats it as the
        unknown tool it always was)."""
        return frozenset({LIST_MACHINES}) if self.active() else frozenset[str]()

    def _warn_once(self, text: str) -> None:
        if text not in self._warned:
            self._warned.add(text)
            _write_stderr(f"fleet: {text}")

    def _log(self, machine: str, tool: str, status: str, started: float) -> None:
        elapsed = round((time.monotonic() - started) * 1000)
        _write_stderr(f"fleet: machine={machine} tool={tool} status={status} ms={elapsed}")

    # ---- tools/list -----------------------------------------------------------------------------------------------------

    def decorate(self, result: dict[str, object]) -> dict[str, object]:
        """`result` with the `machine` parameter on every tool and `list_machines` appended; the same object when `result` is
        no tools list or the fleet has no members."""
        tools = result.get("tools")
        config = self.config()
        if not isinstance(tools, list) or not config.members:
            return result
        names = [LOCAL, *config.names()]
        prop: dict[str, object] = {
            "type": "string",
            "enum": names,
            "default": LOCAL,
            "description": machine_description(names),
        }
        decorated: list[object] = []
        own: set[str] = set()
        for item in cast("list[object]", tools):
            tool = as_dict(item)
            name = tool.get("name")
            schema = as_dict(tool.get("inputSchema"))
            properties = as_dict(schema.get("properties"))
            if name == LIST_MACHINES:
                continue
            if "machine" in properties and properties["machine"] != prop:
                if isinstance(name, str):
                    own.add(name)  # the tool's own `machine`: left alone, never stripped
                decorated.append(item)
                continue
            decorated.append({**tool, "inputSchema": {"type": "object", **schema, "properties": {**properties, "machine": prop}}})
        self._own_machine = frozenset(own)
        return {**result, "tools": [*decorated, LIST_MACHINES_TOOL]}

    # ---- tools/call -----------------------------------------------------------------------------------------------------

    def dispatch(
        self, message: dict[str, object], raw: bytes | bytearray, reply: Callable[[bytes], None]
    ) -> bytes | bytearray | None:
        """What to do with a client message that passed the relay's own checks: the line to hand to the local Desktop Commander
        (`raw`, or a rewrite of it), or None when it was dealt with here (answered, or running on a thread that will reply)."""
        method = message.get("method")
        if method == "notifications/cancelled":
            return self._cancel(message, raw)
        if method != "tools/call":
            return raw
        config = self.config()  # the one snapshot this dispatch decides on: a reload in the middle must not change its mind
        params = as_dict(message.get("params"))
        tool = params.get("name")
        if not isinstance(tool, str):
            return raw
        arguments = as_dict(params.get("arguments"))
        if not config.members:
            return self._without_fleet(message, params, arguments, raw, reply)
        if tool == LIST_MACHINES:
            if "id" in message:
                self._start(message, reply, lambda: self._list_machines(config, message, reply), lambda: None)
            return None
        if "machine" not in arguments or tool in self._own_machine:
            return self._local_line(message, raw, tool)
        return self._route(config, message, params, tool, arguments, reply)

    def _without_fleet(
        self,
        message: dict[str, object],
        params: dict[str, object],
        arguments: dict[str, object],
        raw: bytes | bytearray,
        reply: Callable[[bytes], None],
    ) -> bytes | bytearray | None:
        """A call while no member is configured: a call for a machine other than `local` is refused, never run on the hub."""
        machine = arguments.get("machine")
        if not isinstance(machine, str):
            return raw
        if machine != LOCAL:
            if "id" in message:
                reply(result_line(message, text_result(self._no_such_machine(machine), error=True)))
            return None
        return self._encode_local(self._without_machine(message, params, arguments), reply)

    @staticmethod
    def _encode_local(message: dict[str, object], reply: Callable[[bytes], None]) -> bytes | None:
        """`message` as the line for the local Desktop Commander, or None after answering the caller when it holds a number JSON
        cannot carry (an argument of `1e999` was read as infinity; re-encoded it would become `Infinity`)."""
        try:
            return encode(message, allow_nan=False)
        except ValueError:
            if "id" in message:
                reply(result_line(message, text_result(_NOT_FINITE, error=True)))
            return None

    def _no_such_machine(self, machine: str) -> str:
        why = (
            "fleet.toml could not be read (see this connector's log) and no earlier version of it was loaded"
            if self._broken
            else "no fleet is configured on this hub (fleet.toml has no members)"
        )
        return f"machine {machine!r} is not available: {why}. Nothing was run; only `{LOCAL}` can be used."

    def refuses_batch(self, loaded: object) -> bytes | None:
        """The error that answers a JSON-RPC batch, or None to pass it on: a batch could hide a call for another machine from the
        routing, so none is accepted while a fleet is active; without one, only a batch that names another machine is refused."""
        if self.active():
            return error_line(None, -32600, "Invalid request: a fleet hub accepts single JSON-RPC messages only")
        if not isinstance(loaded, list):
            return None
        for item in cast("list[object]", loaded):
            message = as_dict(item)
            machine = as_dict(as_dict(message.get("params")).get("arguments")).get("machine")
            if message.get("method") == "tools/call" and isinstance(machine, str) and machine != LOCAL:
                return error_line(None, -32600, f"Invalid request: {self._no_such_machine(machine)}")
        return None

    @staticmethod
    def _without_machine(
        message: dict[str, object], params: dict[str, object], arguments: dict[str, object]
    ) -> dict[str, object]:
        """`message` for the local Desktop Commander: its `machine` argument removed, its id one JSON can carry (re-encoding an
        id of `1e400` would write `Infinity`, which Desktop Commander cannot read)."""
        stripped = {k: v for k, v in arguments.items() if k != "machine"}
        rewritten = {**message, "params": {**params, "arguments": stripped}}
        if "id" in message:
            rewritten["id"] = reply_id(message)
        return rewritten

    def _route(
        self,
        config: FleetConfig,
        message: dict[str, object],
        params: dict[str, object],
        tool: str,
        arguments: dict[str, object],
        reply: Callable[[bytes], None],
    ) -> bytes | bytearray | None:
        """A call that names a machine: refused when unknown, the local line when `local`, else started on a member's session."""
        machine = arguments["machine"]
        member = config.member(machine) if isinstance(machine, str) else None
        if machine == LOCAL:
            rewritten = self._without_machine(message, params, arguments)
            line = self._encode_local(rewritten, reply)
            return None if line is None else self._local_line(rewritten, line, tool)
        if member is None:
            if "id" in message:
                text = _unknown_machine(machine, [LOCAL, *config.names()])
                reply(result_line(message, text_result(text, error=True)))
            return None
        if "id" not in message:
            return None  # a notification cannot be answered, and a call nobody waits for is not run
        if not self._slots.acquire(blocking=False):
            busy = f"too many calls are running on remote machines ({MAX_IN_FLIGHT}); retry shortly"
            reply(result_line(message, text_result(busy, error=True)))
            return None
        key = json.dumps(message.get("id"))
        with self._state_lock:
            self._remote.add(key)
        self._start(message, reply, lambda: self._run_remote(config, member, message, reply), lambda: self._release(key))
        return None

    def _start(
        self, message: dict[str, object], reply: Callable[[bytes], None], work: Callable[[], None], undo: Callable[[], None]
    ) -> None:
        """Run `work` on its own thread. A thread that cannot be started ('can't start new thread') is answered as an error and
        `undo` gives back what the call had taken, so the client's reader thread never dies of it."""
        try:
            self._spawn(work)
        except Exception:  # noqa: BLE001 - whatever the platform raises for an exhausted thread limit
            undo()
            if "id" in message:
                text = "the hub could not start a thread for this call (the system is out of threads or memory); retry shortly"
                reply(result_line(message, text_result(text, error=True)))

    def _release(self, key: str) -> None:
        """What a remote call holds, given back when it ends (or never started)."""
        self._slots.release()
        with self._state_lock:
            self._pending.pop(key, None)
            self._remote.discard(key)
            self._cancelled.discard(key)

    def _local_line(self, message: dict[str, object], raw: bytes | bytearray, tool: str) -> bytes | bytearray:
        if tool in ANNOTATED and "id" in message:
            with self._state_lock:
                self._local_calls[json.dumps(message.get("id"))] = tool
                while len(self._local_calls) > _MAX_LOCAL_CALLS:
                    del self._local_calls[next(iter(self._local_calls))]
        return raw

    def annotate_local(self, request_id: object, result: dict[str, object]) -> dict[str, object]:
        """`result` of a local start_process/list_sessions answer with its machine label; unchanged for any other answer."""
        with self._state_lock:
            tool = self._local_calls.pop(json.dumps(request_id), None)
        return self._labelled(result, LOCAL) if tool is not None else result

    def forget_local(self, request_id: object) -> None:
        """A local call that ended without a result (an error answer): its label is not wanted."""
        with self._state_lock:
            self._local_calls.pop(json.dumps(request_id), None)

    def wants_local_answer(self, line: bytes) -> bool:
        """Cheap test before parsing a server line: a tools list, or an answer (result or error) to a labelled local call?"""
        if b'"inputSchema"' in line:
            return True
        with self._state_lock:
            return bool(self._local_calls) and (b'"result"' in line or b'"error"' in line)

    @staticmethod
    def _labelled(result: dict[str, object], machine: str) -> dict[str, object]:
        content = result.get("content")
        if not isinstance(content, list):
            return result
        return {**result, "content": [*cast("list[object]", content), {"type": "text", "text": f"[machine: {machine}]"}]}

    def _spawn(self, work: Callable[[], None]) -> None:
        threading.Thread(target=work, daemon=True, name="fleet-call").start()

    def _cancel(self, message: dict[str, object], raw: bytes | bytearray) -> bytes | bytearray | None:
        """A cancellation of a call that runs on a member ends that call here (nothing is answered for it) and is forwarded to the
        member under its own request id. One that arrives before the member's id is known is remembered: the call is then not
        sent. Any other cancellation belongs to the local Desktop Commander."""
        key = json.dumps(as_dict(message.get("params")).get("requestId"))
        with self._state_lock:
            target = self._pending.get(key)
            if target is None:
                if key in self._remote:
                    self._cancelled.add(key)
                    return None
                self._local_calls.pop(key, None)
                return raw
        session, member_id = target
        session.abandon(member_id)  # first: a request not yet written is then never written (MemberSession._send checks it)
        # On its own thread: this one reads the client, and a member that stopped reading blocks the pipe write. With no thread to
        # spare the call has still ended here; the member finishes it unaware.
        with contextlib.suppress(Exception):
            self._spawn(lambda: self._forward_cancel(session, member_id))
        return None

    @staticmethod
    def _forward_cancel(session: MemberSession, member_id: int) -> None:
        try:
            session.notify("notifications/cancelled", {"requestId": member_id, "reason": "cancelled by the client"})
        except MemberError:
            pass  # the session is gone: nothing runs there any more

    def _run_remote(
        self, config: FleetConfig, member: Member, message: dict[str, object], reply: Callable[[bytes], None]
    ) -> None:
        started = time.monotonic()
        tool = str(as_dict(message.get("params")).get("name"))
        key = json.dumps(message.get("id"))
        status = "ok"
        try:
            try:
                status, line = self._answer_remote(config, member, message, tool, key)
                line = self._finish(line)
            except RequestCancelled:
                status = "cancelled"
                return  # the client cancelled: no answer is wanted, and the finally below gives the slot back
            except Exception as error:  # noqa: BLE001 - the client must get an answer whatever went wrong inside the hub
                status = "error"
                text = (
                    f"machine {member.name}: the hub failed while handling this call ({type(error).__name__}); the command "
                    "may or may not have run"
                )
                line = result_line(message, text_result(text, error=True))
            reply(line)
        finally:
            self._release(key)
            self._log(member.name, tool, status, started)

    def _answer_remote(
        self, config: FleetConfig, member: Member, message: dict[str, object], tool: str, key: str
    ) -> tuple[str, bytes]:
        """The status and the line that answer `message` once run on `member`; RequestCancelled when the client cancelled it."""
        params = as_dict(message.get("params"))
        arguments = {k: v for k, v in as_dict(params.get("arguments")).items() if k != "machine"}
        try:
            json.dumps(arguments, allow_nan=False)
        except ValueError:
            return "error", result_line(message, text_result(f"machine {member.name}: {_NOT_FINITE}", error=True))
        try:
            answer = self._call_member(config, member, {**params, "arguments": arguments}, key)
        except MemberError as error:
            text = f"machine {member.name} ({error.state}): {error.reason}"
            return error.state, result_line(message, text_result(text, error=True))
        except _CallFailed as failure:
            return failure.status, result_line(message, text_result(f"machine {member.name}: {failure.text}", error=True))
        result = answer.get("result")
        if is_object(result):
            return "ok", result_line(message, self._remote_result(config, member, tool, as_dict(result)))
        return "error", encode({"jsonrpc": "2.0", "id": reply_id(message), "error": as_dict(answer.get("error"))})

    @staticmethod
    def _cut_to_cap(content: list[object], cap: int, name: str) -> list[object] | None:
        """`content` with its text kept to `cap` characters in all and a note where it was cut; None when nothing was cut."""
        budget = cap
        kept: list[object] = []
        cut = False
        for item in content:
            entry = as_dict(item)
            text = entry.get("text")
            if entry.get("type") == "text" and isinstance(text, str):
                if cut:
                    continue  # past the cap: later text is dropped, not kept as an empty item
                if len(text) > budget:
                    kept.append({**entry, "text": text[:budget]})
                    cut = True
                    continue
                budget -= len(text)
            kept.append(item)
        if not cut:
            return None
        kept.append({"type": "text", "text": f"[output of {name} cut at {cap} characters (max_output in fleet.toml)]"})
        return kept

    def _remote_result(self, config: FleetConfig, member: Member, tool: str, result: dict[str, object]) -> dict[str, object]:
        """The member's answer, cut to the member's output cap and labelled with its machine where a PID could be read from it."""
        cap = config.output_cap_for(member)
        content = result.get("content")
        if cap > 0 and isinstance(content, list):
            kept = self._cut_to_cap(cast("list[object]", content), cap, member.name)
            if kept is not None:
                result = {**result, "content": kept}
        return self._labelled(result, member.name) if tool in ANNOTATED else result

    # ---- sessions -------------------------------------------------------------------------------------------------------

    def acquire_session(self, member: Member, cancelled: Callable[[], bool] = lambda: False) -> MemberSession:
        """The live session of `member` as fleet.toml describes it now, started if needed, already counted as in use: the idle
        reaper looks at the use count under the same lock, so it cannot close what this hands out. The caller ends the use.
        `member` is the caller's snapshot: when fleet.toml has moved on since, the call is refused rather than closing the session
        started for the new description. RequestCancelled when `cancelled()` turns true before a start would begin."""
        with self._state_lock:
            lock = self._locks.setdefault(member.name, threading.Lock())
        if cancelled():
            raise RequestCancelled
        with lock:  # one start at a time per member; other members are never held back by it
            if cancelled():
                raise RequestCancelled  # it may have waited long behind another start: no handshake for a call nobody wants
            current = self.config().member(member.name)
            if current is None or current.enabled != member.enabled or (member.enabled and not _same_route(current, member)):
                raise MemberError(
                    UNREACHABLE, f"{member.name} was removed or changed in fleet.toml since this call was routed; retry the call"
                )
            stale: MemberSession | None = None
            with self._state_lock:
                opened = self._sessions.get(member.name)
                if opened is not None and _same_route(member, opened.member) and opened.session.alive():
                    return self._use(opened.session)
                if opened is not None:
                    stale = self._sessions.pop(member.name).session  # dead, or started for another description of the member
            if stale is not None:
                stale.close()
            if not member.enabled:
                raise MemberError(DISABLED, member.note or "disabled in fleet.toml (enabled = false)")
            session = MemberSession(member.name, session_argv(member))
            began = time.monotonic()
            try:
                result = session.start(package_version(), self.config().connect_timeout)
            except MemberError as error:
                self._remember(fleet_status.failed(member.name, error, time.time(), self._status.get(member.name)))
                raise
            except Exception:
                session.close()  # whatever else went wrong (an unusable timeout): the ssh process is not left behind
                raise
            if not _same_route(self.config().member(member.name), member):
                session.close()  # fleet.toml changed while it started: this session is of a member that no longer exists
                raise MemberError(
                    UNREACHABLE, f"{member.name} was removed or changed in fleet.toml while its session started; retry the call"
                )
            status = fleet_status.status_of_result(member.name, result, round((time.monotonic() - began) * 1000), time.time())
            self._remember(status)
            if status.drift:
                self._warn_once(f"{member.name} differs from the hub: {'; '.join(status.drift)}")
            with self._state_lock:
                self._sessions[member.name] = _Open(member, session)
                self._use(session)
            self._ensure_reaper()
            return session

    @staticmethod
    def _use(session: MemberSession) -> MemberSession:
        """Count one more call on `session` (the caller holds the state lock)."""
        session.inflight += 1
        session.last_used = time.monotonic()
        return session

    def _remember(self, status: fleet_status.MemberStatus) -> None:
        self._status[status.name] = status
        fleet_status.record(status)

    def _call_member(self, config: FleetConfig, member: Member, params: dict[str, object], key: str) -> dict[str, object]:
        def cancelled() -> bool:
            return self._cancel_requested(key)

        if cancelled():
            raise RequestCancelled
        try:
            session = self.acquire_session(member, cancelled)
        except MemberError:
            if cancelled():
                raise RequestCancelled from None  # the caller is gone: nobody is told the start failed
            raise
        try:
            if cancelled():
                raise RequestCancelled  # cancelled while the session started: nothing was sent, nothing to tell the member
            return session.request(
                "tools/call", params, config.call_timeout, on_id=lambda member_id: self._note_pending(key, session, member_id)
            )
        except CallTimeout:
            raise self._after_timeout(member, session, str(params.get("name")), config.call_timeout) from None
        except MemberError as error:
            raise _CallFailed(
                error.state,
                f"the session ended while {params.get('name')} was running ({error.reason}); the command may or may not have "
                "run, and processes started in that session are gone. The next call starts a new session.",
            ) from error
        finally:
            with self._state_lock:
                session.inflight -= 1
                session.last_used = time.monotonic()

    def _cancel_requested(self, key: str) -> bool:
        with self._state_lock:
            return key in self._cancelled

    def _note_pending(self, key: str, session: MemberSession, member_id: int) -> None:
        """Publish the member's id for `key` so a cancel can find it; a cancel that came first abandons it here, and the request
        is then not written at all."""
        with self._state_lock:
            self._pending[key] = (session, member_id)
            cancelled = key in self._cancelled
        if cancelled:
            session.abandon(member_id)

    def _after_timeout(self, member: Member, session: MemberSession, tool: str, timeout: float) -> _CallFailed:
        """No answer in time: ask the member to ping; a member that does not answer that either has its session closed."""
        try:
            session.request("ping", {}, _PING_SECONDS)
        except (CallTimeout, MemberError):
            session.close()
            return _CallFailed(
                "timeout",
                f"{tool} got no answer within {timeout:g} s and the member did not answer a ping: its session was closed "
                "(processes started in it are gone); the next call starts a new one",
            )
        return _CallFailed(
            "timeout",
            f"{tool} got no answer within {timeout:g} s; the machine is alive and the call may still be running there "
            "(read_process_output on its PID shows progress)",
        )

    def _ensure_reaper(self) -> None:
        with self._state_lock:
            if self._reaper is not None:
                return
            self._reaper = threading.Thread(target=self._reap_loop, daemon=True, name="fleet-reaper")
            self._reaper.start()

    def _reap_loop(self) -> None:
        while not self._closing.wait(self._reap_interval()):
            config = self.config()
            now = time.monotonic()
            idle: list[tuple[str, MemberSession]] = []
            with self._state_lock:
                for name, opened in list(self._sessions.items()):
                    member = config.member(name)
                    session = opened.session
                    # A session of a member that is gone or changed (one that finished starting after the reload that
                    # should have closed it) is closed at once, busy or not: nothing may route to it any more.
                    orphan = not _same_route(member, opened.member)
                    limit = config.idle_for(member) if member is not None else 0
                    if orphan or (limit > 0 and session.inflight == 0 and now - session.last_used > limit):
                        idle.append((name, self._sessions.pop(name).session))
            for name, session in idle:
                session.close()
                _write_stderr(f"fleet: machine={name} session closed after idle")

    def _reap_interval(self) -> float:
        """How often idle sessions are looked for: a quarter of the shortest idle limit in use, so a 90 s limit is honoured to
        within seconds and a 1 s one (tests) within a fraction of a second."""
        config = self.config()
        limits = [config.idle_for(m) for m in config.members if config.idle_for(m) > 0]
        return min(_REAP_MAX, max(_REAP_MIN, min(limits) / 4)) if limits else _REAP_MAX

    def close(self) -> None:
        self._closing.set()
        with self._state_lock:
            sessions = [opened.session for opened in self._sessions.values()]
            self._sessions.clear()
        for session in sessions:
            session.close()

    # ---- list_machines --------------------------------------------------------------------------------------------------

    def _list_machines(self, config: FleetConfig, message: dict[str, object], reply: Callable[[bytes], None]) -> None:
        try:
            result = self._machines_result(config)
        except Exception as error:  # noqa: BLE001 - the model asked; it gets an answer whatever failed
            result = text_result(f"{LIST_MACHINES} failed inside the hub ({type(error).__name__})", error=True)
        reply(result_line(message, result))

    @staticmethod
    def _reusable(status: fleet_status.MemberStatus, session: MemberSession | None, now: float) -> bool:
        """Is `status` recent enough to answer for the member without a probe (as `fleet status` trusts it)? Not while the
        member's session is dead (the status may be stale), nor the status of a member that was disabled."""
        if status.state == DISABLED or not 0 <= now - status.checked_at < fleet_status.CACHE_MAX_AGE:
            return False
        return session is None or session.alive()

    def _machine_row(self, config: FleetConfig, member: Member) -> dict[str, object]:
        now = time.time()
        with self._state_lock:
            opened = self._sessions.get(member.name)
        session = opened.session if opened is not None and _same_route(member, opened.member) else None
        previous = self._status.get(member.name)
        status: fleet_status.MemberStatus
        if not member.enabled:
            status = fleet_status.disabled(member, now)
            self._remember(status)
        elif previous is not None and self._reusable(previous, session, now):
            status = previous  # what `fleet status` also trusts: a probe starts a Desktop Commander on the member
        else:
            status = self._probe(config, member, session, previous, now)
            self._remember(status)
        row: dict[str, object] = {"name": status.name, "state": status.state, "online": status.online}
        if status.reason:
            row["reason"] = status.reason
        optional: dict[str, object] = {
            "last_seen": _iso(status.last_seen),
            "latency_ms": status.latency_ms,
            "hostname": status.hostname,
            "os": status.os,
            "arch": status.arch,
            "computer_version": status.computer_version,
            "desktop_commander_version": status.dc_version,
            "memory_available_mb": status.mem_available_mb,
            "session_memory_mb": status.rss_mb,
            "write_pdf": status.write_pdf,
        }
        row.update({key: value for key, value in optional.items() if value is not None})
        if status.drift:
            row["version_drift"] = list(status.drift)
        return row

    def _probe(
        self,
        config: FleetConfig,
        member: Member,
        session: MemberSession | None,
        previous: fleet_status.MemberStatus | None,
        now: float,
    ) -> fleet_status.MemberStatus:
        # The session's idle clock is not touched: a list_machines is no use of the member, and polling it would keep a session
        # the reaper is there to close.
        if session is not None and session.alive() and previous is not None and previous.online:
            began = time.monotonic()
            try:
                session.request("ping", {}, _PING_SECONDS)
            except CallTimeout:
                if session.inflight > 0:
                    # A call keeps it busy, and a busy member answers a ping late: slow, not dead. Closing would kill that call.
                    busy = f"busy: a call is running and it did not answer a ping within {_PING_SECONDS:g} s (not closed)"
                    return replace(previous, reason=busy)
                session.close()
            except MemberError:
                session.close()
            else:
                return replace(
                    previous, reason="", checked_at=now, last_seen=now, latency_ms=round((time.monotonic() - began) * 1000)
                )
        return fleet_status.probe(member, min(config.connect_timeout, _PROBE_SECONDS), previous)

    def _here(self) -> Identity:
        """This machine's identity, gathered at most once per cache age (it parses AppArmor profiles)."""
        now = time.monotonic()
        if self._local_identity is None or now - self._local_identity[0] >= fleet_status.CACHE_MAX_AGE:
            self._local_identity = (now, gather())
        return self._local_identity[1]

    def _machines_result(self, config: FleetConfig) -> dict[str, object]:
        with self._machines_lock:  # one probe round at a time: calls that queued behind it find its statuses fresh
            here = self._here()
            local: dict[str, object] = {
                "name": LOCAL,
                "state": ONLINE,
                "online": True,
                "note": "the machine this connection runs on (default)",
                "hostname": here.hostname,
                "os": here.os,
                "arch": here.arch,
                "computer_version": here.computer_version,
                "memory_available_mb": here.mem_available_mb,
                "session_memory_mb": here.rss_mb,
                "write_pdf": here.write_pdf,
            }
            rows: list[dict[str, object]] = [{k: v for k, v in local.items() if v is not None}]
            if config.members:
                with ThreadPoolExecutor(max_workers=len(config.members)) as pool:
                    pending = [pool.submit(self._machine_row, config, member) for member in config.members]
                    rows += [row.result() for row in pending]
        return text_result(json.dumps({"default": LOCAL, "machines": rows}, indent=1))


def _unknown_machine(machine: object, names: list[str]) -> str:
    return f"unknown machine {machine!r}: valid machines are {', '.join(names)}. Use list_machines to see which are online."


class _CallFailed(Exception):
    def __init__(self, status: str, text: str) -> None:
        super().__init__(text)
        self.status = status
        self.text = text
