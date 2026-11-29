"""The hub's own bookkeeping, in process, over scripted sessions (tests/fleet/hub_harness.py): cancellation, session lifetime
against fleet.toml edits and the idle reaper, the `list_machines` probe budget, labelled local calls, reply ids, and a hub that
is not active. Races are made deterministic with events; no member process, no sleeps."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import cast

import pytest

from computerlib import dc_relay
from computerlib.fleet import hub as hub_module
from computerlib.fleet import status as fleet_status
from computerlib.fleet.config import Member
from computerlib.fleet.hub import MAX_IN_FLIGHT, Hub
from computerlib.fleet.identity import Identity
from computerlib.fleet.session import UNREACHABLE, CallTimeout, MemberError
from computerlib.jsonvalue import as_dict
from tests.fleet.hub_harness import ScriptedSession, SessionFactory, until, write_fleet


@pytest.fixture
def sessions(monkeypatch: pytest.MonkeyPatch) -> SessionFactory:
    factory = SessionFactory()
    monkeypatch.setattr(hub_module, "MemberSession", factory)

    def argv(member: Member) -> list[str]:
        return [member.ssh]

    monkeypatch.setattr(hub_module, "session_argv", argv)
    monkeypatch.setattr(hub_module, "_RELOAD_SECONDS", 0.0)
    return factory


@pytest.fixture
def hub(sessions: SessionFactory) -> Iterator[Hub]:
    del sessions
    built = Hub(lambda line: line)
    yield built
    built.close()


@dataclass
class Replies:
    lines: list[bytes] = field(default_factory=lambda: cast("list[bytes]", []))
    _seen: threading.Event = field(default_factory=threading.Event)

    def __call__(self, line: bytes) -> None:
        self.lines.append(line)
        self._seen.set()

    def wait(self) -> dict[str, object]:
        assert self._seen.wait(10), "the hub never answered"
        return as_dict(json.loads(self.lines[-1]))

    def text(self) -> str:
        content = cast("list[object]", as_dict(self.wait()["result"])["content"])
        return str(as_dict(content[0])["text"])


def _call(request_id: object, tool: str = "whoami", arguments: dict[str, object] | None = None) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": {"name": tool, "arguments": arguments or {}}}


def _dispatch(hub: Hub, message: dict[str, object], replies: Replies) -> bytes | bytearray | None:
    return hub.dispatch(message, json.dumps(message).encode() + b"\n", replies)


def _cancel(hub: Hub, request_id: object) -> bytes | bytearray | None:
    message: dict[str, object] = {
        "jsonrpc": "2.0",
        "method": "notifications/cancelled",
        "params": {"requestId": request_id},
    }
    return hub.dispatch(message, json.dumps(message).encode() + b"\n", Replies())


class Log:
    """What the hub wrote to fd 2 so far (it logs one line per finished forwarded call), taken from the hub's `os.write` itself:
    pytest's own capture re-points fd 2 around each test phase, and a snapshot-and-truncate reader loses concurrent writes."""

    def __init__(self) -> None:
        self.text = ""

    def write(self, fd: int, data: bytes | memoryview) -> int:
        assert fd == 2, "the hub wrote somewhere else than stderr"
        self.text += bytes(data).decode()
        return len(data)

    def has(self, wanted: str) -> bool:
        return wanted in self.text


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> Log:
    stderr = Log()
    monkeypatch.setattr(hub_module, "os", stderr)
    return stderr


# ---- cancellation (C1, Q3) ----------------------------------------------------------------------------------------------------


def test_cancelling_a_running_remote_call_frees_it_at_once_and_sends_no_reply(
    hub: Hub, sessions: SessionFactory, log: Log
) -> None:
    write_fleet({"alpha": "alpha"})
    sessions.hold_calls = True
    replies = Replies()
    assert _dispatch(hub, _call(7, "sleep", {"machine": "alpha"}), replies) is None
    until(lambda: bool(sessions.made) and bool(sessions.made[0].requests), "the call reached the member")
    member = sessions.made[0]
    assert _cancel(hub, 7) is None  # not forwarded to the local Desktop Commander: it never saw this id
    until(lambda: bool(member.notifications), "the cancel was forwarded to the member")
    assert member.notifications == [("notifications/cancelled", {"requestId": 1, "reason": "cancelled by the client"})]
    assert member.abandoned == [1]
    until(lambda: log.has("tool=sleep status=cancelled"), "the cancelled call ended")
    assert replies.lines == []
    assert member.inflight == 0, "the cancelled call still counts as running, so the idle reaper would never close the session"


def test_a_cancel_that_arrives_while_the_session_starts_stops_the_call_before_it_is_sent(
    hub: Hub, sessions: SessionFactory, log: Log
) -> None:
    write_fleet({"alpha": "alpha"})
    sessions.start_gate = threading.Event()
    replies = Replies()
    assert _dispatch(hub, _call(8, "start_process", {"machine": "alpha", "command": "reboot"}), replies) is None
    until(lambda: bool(sessions.made), "the session started")
    assert _cancel(hub, 8) is None, "a cancel for a call that runs on a member must not go to the local Desktop Commander"
    sessions.start_gate.set()
    until(lambda: log.has("tool=start_process status=cancelled"), "the cancelled call ended")
    assert [method for _, method, _ in sessions.made[0].requests] == []
    assert replies.lines == []


def test_a_cancel_for_a_call_that_runs_locally_still_goes_to_the_local_desktop_commander(hub: Hub) -> None:
    write_fleet({"alpha": "alpha"})
    assert _cancel(hub, 99) is not None


# ---- sessions against fleet.toml edits, the reaper (C4, C11, Q8) -------------------------------------------------------------


def _answered(hub: Hub, sessions: SessionFactory, request_id: object, machine: str = "alpha") -> str:
    del sessions
    replies = Replies()
    _dispatch(hub, _call(request_id, "whoami", {"machine": machine}), replies)
    return replies.text()


def test_a_member_whose_ssh_target_changed_gets_a_new_session_and_the_old_one_is_closed(
    hub: Hub, sessions: SessionFactory
) -> None:
    write_fleet({"alpha": "old-host"})
    assert _answered(hub, sessions, 1) == "done by alpha"
    write_fleet({"alpha": "new-host-name"})
    assert _answered(hub, sessions, 2) == "done by alpha"
    assert [made.argv for made in sessions.made] == [["old-host"], ["new-host-name"]]
    assert sessions.made[0].closed.is_set()


def test_only_what_decides_where_a_session_connects_replaces_it(hub: Hub, sessions: SessionFactory) -> None:
    def write(extra: str) -> None:
        path = hub_module.fleet_config.config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'[members.alpha]\nssh = "alpha"\n{extra}\n')

    write("")
    assert _answered(hub, sessions, 1) == "done by alpha"
    for extra in ('note = "moved"', "idle_seconds = 5", "max_output = 100"):
        write(extra)
        assert _answered(hub, sessions, 2) == "done by alpha"
        assert len(sessions.made) == 1 and not sessions.made[0].closed.is_set(), (
            f"{extra} replaced the session (its PIDs are gone)"
        )
    for count, extra in enumerate(('user = "bob"', 'user = "bob"\ncomputer = "/opt/computer"'), start=2):
        write(extra)
        assert _answered(hub, sessions, 3) == "done by alpha"
        assert len(sessions.made) == count and sessions.made[count - 2].closed.is_set()


def test_a_session_that_finishes_starting_after_its_member_left_fleet_toml_is_closed_not_kept(
    hub: Hub, sessions: SessionFactory
) -> None:
    write_fleet({"alpha": "alpha", "beta": "beta"})
    sessions.start_gate = threading.Event()
    replies = Replies()
    _dispatch(hub, _call(1, "whoami", {"machine": "alpha"}), replies)
    until(lambda: bool(sessions.made), "the session started")
    write_fleet({"beta": "beta"})
    hub.config()
    sessions.start_gate.set()
    text = replies.text()
    assert "alpha" in text and "fleet.toml" in text
    until(sessions.made[0].closed.is_set, "the orphan session was closed")
    again = Replies()
    _dispatch(hub, _call(2, "whoami", {"machine": "alpha"}), again)
    assert "unknown machine" in again.text()


def test_closing_removed_sessions_does_not_hold_the_config_lock(hub: Hub, sessions: SessionFactory) -> None:
    write_fleet({"alpha": "alpha", "beta": "beta"})
    assert _answered(hub, sessions, 1) == "done by alpha"
    sessions.close_gate = threading.Event()
    write_fleet({"beta": "beta"})
    reload = threading.Thread(target=hub.config, daemon=True)
    reload.start()
    until(sessions.made[0].closing.is_set, "the removed session started closing")
    other = threading.Thread(target=hub.config, daemon=True)
    other.start()
    other.join(5)
    stuck = other.is_alive()
    sessions.close_gate.set()
    reload.join(5)
    assert not stuck, "a session being closed (up to 3 s) held every dispatch behind the config lock"


def test_a_session_is_in_use_from_the_moment_it_is_handed_out(hub: Hub, sessions: SessionFactory) -> None:
    write_fleet({"alpha": "alpha"})
    member = hub.config().members[0]
    first = cast("ScriptedSession", hub.acquire_session(member))
    assert first.inflight == 1, "the reaper may close a freshly started session before its call counts as running"
    again = cast("ScriptedSession", hub.acquire_session(member))
    assert again is first and first.inflight == 2
    assert len(sessions.made) == 1


# ---- unexpected failures still answer (C5, Q9) -------------------------------------------------------------------------------


def test_an_unexpected_error_inside_a_remote_call_is_answered_not_swallowed(hub: Hub, sessions: SessionFactory, log: Log) -> None:
    write_fleet({"alpha": "alpha"})
    sessions.fail_calls_with = OverflowError("timestamp too large")
    replies = Replies()
    _dispatch(hub, _call(3, "whoami", {"machine": "alpha"}), replies)
    answer = replies.wait()
    assert as_dict(answer["result"])["isError"] is True and "alpha" in replies.text()
    until(lambda: log.has("tool=whoami status=error"), "the failed call was logged")


def test_a_call_that_cannot_get_a_thread_is_answered_and_gives_its_slot_back(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    write_fleet({"alpha": "alpha"})

    def no_thread(_self: Hub, _work: object) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(Hub, "_spawn", no_thread)
    for request_id in range(MAX_IN_FLIGHT + 6):
        replies = Replies()
        assert _dispatch(hub, _call(request_id, "whoami", {"machine": "alpha"}), replies) is None
        assert "too many calls" not in replies.text(), f"slot {request_id} was never given back"


def test_the_relay_answers_a_message_the_hub_cannot_handle_and_keeps_reading() -> None:
    class Broken(Hub):
        def dispatch(
            self, message: dict[str, object], raw: bytes | bytearray, reply: Callable[[bytes], None]
        ) -> bytes | bytearray | None:
            del message, raw, reply
            raise AssertionError("the config changed between two reads")

    client_read, client_write = os.pipe()
    server_read, server_write = os.pipe()
    out_read, out_write = os.pipe()
    write_fleet({"alpha": "alpha"})
    pump = threading.Thread(
        target=dc_relay.pump_client,
        args=(client_read, server_write, dc_relay.Output(out_write), False, Broken(lambda line: line)),
        daemon=True,
    )
    pump.start()
    os.write(client_write, json.dumps(_call(5, "whoami", {"machine": "alpha"})).encode() + b"\n")
    os.write(client_write, b'{"jsonrpc":"2.0","id":6,"method":"ping"}\n')
    os.close(client_write)
    pump.join(10)
    assert not pump.is_alive()
    os.close(out_write)  # the reader below sees end of file instead of waiting for an answer that never comes
    data = os.read(out_read, 65536)
    assert data, "the client got no answer: the thread that reads it died"
    answer = as_dict(json.loads(data.splitlines()[0]))
    assert answer["id"] == 5 and as_dict(answer["error"])["code"] == -32603
    for fd in (client_read, server_read, out_read):
        os.close(fd)


# ---- list_machines (K2, C13) -------------------------------------------------------------------------------------------------


@pytest.fixture
def probes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    def probe(member: Member, timeout: float, previous: fleet_status.MemberStatus | None = None) -> fleet_status.MemberStatus:
        del timeout, previous
        seen.append(member.name)
        threading.Event().wait(0.2)  # long enough for the other callers of a burst to be in flight too
        return fleet_status.MemberStatus(name=member.name, state="online", checked_at=hub_module.time.time())

    monkeypatch.setattr(fleet_status, "probe", probe)
    return seen


def _identity(write_pdf: str = "ok") -> Identity:
    return Identity("1.0", "hubhost", "Linux 6", "x86_64", 1000, 500, 40, write_pdf)


def test_a_burst_of_list_machines_starts_one_probe_per_member_and_the_next_calls_reuse_it(
    hub: Hub, probes: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    gathered: list[int] = []
    monkeypatch.setattr(hub_module, "gather", lambda: gathered.append(1) or _identity())
    write_fleet({"alpha": "alpha", "beta": "beta"})
    replies = [Replies() for _ in range(6)]
    threads = [threading.Thread(target=_dispatch, args=(hub, _call(n, "list_machines"), r)) for n, r in enumerate(replies)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)
    for reply in replies:
        reply.wait()
    assert sorted(probes) == ["alpha", "beta"], "every list_machines started its own Desktop Commander on every member"
    again = Replies()
    _dispatch(hub, _call(50, "list_machines"), again)
    again.wait()
    assert sorted(probes) == ["alpha", "beta"], "a status younger than the cache age was probed again"
    assert len(gathered) == 1, "the local identity (it parses AppArmor) was gathered again"


def test_the_local_row_carries_everything_the_tool_promises(hub: Hub, probes: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hub_module, "gather", lambda: _identity("unavailable: no Chrome for Testing is installed"))
    write_fleet({"alpha": "alpha"})
    replies = Replies()
    _dispatch(hub, _call(1, "list_machines"), replies)
    local = as_dict(cast("list[object]", json.loads(replies.text())["machines"])[0])
    assert local["write_pdf"] == "unavailable: no Chrome for Testing is installed"
    assert local["session_memory_mb"] == 40 and local["memory_available_mb"] == 500
    assert probes == ["alpha"]


def test_list_machines_never_keeps_an_idle_session_alive(
    hub: Hub, sessions: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_fleet({"alpha": "alpha"})
    assert _answered(hub, sessions, 1) == "done by alpha"
    member = sessions.made[0]
    member.last_used = 12.5
    monkeypatch.setattr(fleet_status, "CACHE_MAX_AGE", 0.0)  # the cached status is stale: the open session is pinged
    replies = Replies()
    _dispatch(hub, _call(2, "list_machines"), replies)
    replies.wait()
    assert any(method == "ping" for _, method, _ in member.requests)
    assert member.last_used == 12.5, "a list_machines refreshed the idle clock of a session nobody used"


# ---- labelled local calls (K7) -----------------------------------------------------------------------------------------------


def _local_start(hub: Hub, request_id: int) -> None:
    write_fleet({"alpha": "alpha"})
    forwarded = _dispatch(hub, _call(request_id, "start_process", {"command": "true"}), Replies())
    assert forwarded is not None


def _result_line() -> bytes:
    return b'{"jsonrpc":"2.0","id":1,"result":{"content":[]}}\n'


@pytest.mark.parametrize("ending", ["an error", "a cancel"])
def test_a_local_call_that_ends_without_a_result_stops_costing_a_parse_per_answer(hub: Hub, ending: str) -> None:
    _local_start(hub, 1)
    assert hub.wants_local_answer(_result_line())
    if ending == "an error":
        error = b'{"jsonrpc":"2.0","id":1,"error":{"code":-32603,"message":"boom"}}\n'
        assert dc_relay.filtered_server_line(error, fleet=hub) == error
    else:
        assert _cancel(hub, 1) is not None
    assert not hub.wants_local_answer(_result_line())


def test_only_the_newest_labelled_local_calls_are_remembered(hub: Hub) -> None:
    write_fleet({"alpha": "alpha"})
    for request_id in range(3000):
        _dispatch(hub, _call(request_id, "start_process", {"command": "true"}), Replies())
    result: dict[str, object] = {"content": []}
    assert hub.annotate_local(2999, result) is not result
    assert hub.annotate_local(0, result) is result


# ---- reply ids (K8, Q10) -----------------------------------------------------------------------------------------------------


def test_replies_and_rewritten_lines_never_carry_a_non_json_id(hub: Hub) -> None:
    write_fleet({"alpha": "alpha"})
    huge = float("inf")  # what the relay's parse of `1e400` gives
    refused = Replies()
    assert _dispatch(hub, _call(huge, "whoami", {"machine": "gamma"}), refused) is None
    assert b"Infinity" not in refused.lines[0] and json.loads(refused.lines[0])["id"] is None
    rewritten = _dispatch(hub, _call(huge, "whoami", {"machine": "local"}), Replies())
    assert rewritten is not None and b"Infinity" not in rewritten
    served = Replies()
    _dispatch(hub, _call(huge, "whoami", {"machine": "alpha"}), served)
    served.wait()
    assert b"Infinity" not in served.lines[0]


# ---- a hub that is not active (Q1, C12) --------------------------------------------------------------------------------------


def test_without_members_a_call_for_another_machine_is_refused_by_name(hub: Hub) -> None:
    replies = Replies()
    assert _dispatch(hub, _call(1, "start_process", {"machine": "alpha", "command": "sudo reboot"}), replies) is None
    text = replies.text()
    assert "alpha" in text and "no fleet is configured" in text
    assert as_dict(replies.wait()["result"])["isError"] is True


def test_without_members_machine_local_runs_locally_and_a_call_without_machine_is_untouched(hub: Hub) -> None:
    local = _dispatch(hub, _call(1, "whoami", {"machine": "local", "x": 1}), Replies())
    assert local is not None and as_dict(as_dict(json.loads(local)["params"])["arguments"]) == {"x": 1}
    plain = _call(2, "whoami", {"x": 1})
    raw = json.dumps(plain).encode() + b"\n"
    assert hub.dispatch(plain, raw, Replies()) is raw


def test_a_fleet_toml_that_never_parsed_refuses_calls_for_another_machine(hub: Hub) -> None:
    path = hub_module.fleet_config.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('[members.alpha]\nssh = "alpha"\nenabled = "no"\n')
    replies = Replies()
    assert _dispatch(hub, _call(1, "start_process", {"machine": "alpha", "command": "id"}), replies) is None
    assert "alpha" in replies.text() and "fleet.toml" in replies.text() and "could not be read" in replies.text()
    plain = _call(2, "whoami")
    assert hub.dispatch(plain, b"raw\n", Replies()) == b"raw\n"


def test_a_batch_naming_another_machine_is_refused_when_no_fleet_is_active(hub: Hub) -> None:
    batch = [_call(1, "whoami", {"machine": "alpha"})]
    assert hub.refuses_batch(batch) is not None
    assert hub.refuses_batch([_call(1, "whoami", {"machine": "local"})]) is None
    assert hub.refuses_batch([_call(1, "whoami")]) is None


def test_list_machines_is_the_hubs_own_tool_only_while_there_are_members(hub: Hub) -> None:
    assert hub.own_tools() == frozenset()
    write_fleet({"alpha": "alpha"})
    assert hub.own_tools() == frozenset({"list_machines"})


def test_a_failed_session_start_is_reported_to_the_caller(hub: Hub, sessions: SessionFactory) -> None:
    write_fleet({"alpha": "alpha"})
    sessions.start_error = MemberError(UNREACHABLE, "cannot be reached")
    replies = Replies()
    _dispatch(hub, _call(1, "whoami", {"machine": "alpha"}), replies)
    assert "cannot be reached" in replies.text()


# ---- second review: cancel windows, stale snapshots, busy probes, logging, non-finite numbers ---------------------------------


def test_a_cancel_between_publishing_the_member_id_and_writing_the_request_sends_no_request(
    hub: Hub, sessions: SessionFactory, log: Log
) -> None:
    write_fleet({"alpha": "alpha"})
    sessions.after_id = threading.Event()
    replies = Replies()
    _dispatch(hub, _call(30, "start_process", {"machine": "alpha", "command": "reboot"}), replies)
    until(lambda: bool(sessions.made) and sessions.made[0].id_published.is_set(), "the id was published")
    assert _cancel(hub, 30) is None
    sessions.after_id.set()
    until(lambda: log.has("tool=start_process status=cancelled"), "the cancelled call ended")
    assert sessions.made[0].requests == [], "the request ran on the member after its cancel"
    assert replies.lines == []


def test_a_cancel_while_the_session_waits_behind_a_failing_start_does_not_start_another_session(
    hub: Hub, sessions: SessionFactory, log: Log
) -> None:
    write_fleet({"alpha": "alpha"})
    sessions.start_gate = threading.Event()
    sessions.start_error = MemberError(UNREACHABLE, "boom")
    first, second = Replies(), Replies()
    _dispatch(hub, _call(31, "whoami", {"machine": "alpha"}), first)
    until(lambda: bool(sessions.made), "the first start began")
    _dispatch(hub, _call(32, "whoami", {"machine": "alpha"}), second)
    until(lambda: hub_module.threading.active_count() > 2, "the second call is waiting")
    assert _cancel(hub, 32) is None
    sessions.start_gate.set()
    assert "boom" in first.text()
    until(lambda: log.has("status=cancelled"), "the second call ended as cancelled")
    assert len(sessions.made) == 1, "a cancelled call ran a whole handshake of its own"
    assert second.lines == []


def test_a_cancelled_call_whose_start_fails_gets_no_error_reply(hub: Hub, sessions: SessionFactory, log: Log) -> None:
    write_fleet({"alpha": "alpha"})
    sessions.start_gate = threading.Event()
    sessions.start_error = MemberError(UNREACHABLE, "boom")
    replies = Replies()
    _dispatch(hub, _call(33, "whoami", {"machine": "alpha"}), replies)
    until(lambda: bool(sessions.made), "the start began")
    assert _cancel(hub, 33) is None
    sessions.start_gate.set()
    until(lambda: log.has("status=cancelled"), "the call ended as cancelled")
    assert replies.lines == []


def test_a_caller_with_an_old_config_snapshot_cannot_close_the_session_of_the_new_route(
    hub: Hub, sessions: SessionFactory
) -> None:
    write_fleet({"alpha": "old-host"})
    old = hub.config().member("alpha")
    assert old is not None
    write_fleet({"alpha": "new-host"})
    assert _answered(hub, sessions, 1) == "done by alpha"
    fresh = sessions.made[-1]
    with pytest.raises(MemberError) as caught:
        hub.acquire_session(old)
    assert "fleet.toml" in caught.value.reason
    assert not fresh.closed.is_set(), "a call that read fleet.toml before the edit closed the new route's session"
    assert len(sessions.made) == 1


def test_a_blocked_member_does_not_freeze_the_client_reader_on_cancel(hub: Hub, sessions: SessionFactory) -> None:
    write_fleet({"alpha": "alpha"})
    sessions.hold_calls = True
    replies = Replies()
    _dispatch(hub, _call(34, "sleep", {"machine": "alpha"}), replies)
    until(lambda: bool(sessions.made) and bool(sessions.made[0].requests), "the call reached the member")
    sessions.notify_gate = threading.Event()  # the member stopped reading its stdin
    done = threading.Event()
    threading.Thread(target=lambda: (_cancel(hub, 34), done.set()), daemon=True).start()
    blocked = not done.wait(5)
    sessions.notify_gate.set()
    assert not blocked, "the cancel wrote to the member's pipe on the client reader thread"
    until(lambda: bool(sessions.made[0].notifications), "the cancel reached the member once it read again")
    assert sessions.made[0].abandoned == [1]


def test_a_ping_that_times_out_on_a_busy_session_reports_it_busy_and_does_not_close_it(
    hub: Hub, sessions: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_fleet({"alpha": "alpha"})
    assert _answered(hub, sessions, 1) == "done by alpha"
    member = sessions.made[0]
    member.inflight = 1  # a call is running there
    sessions.ping_error = CallTimeout()
    monkeypatch.setattr(fleet_status, "CACHE_MAX_AGE", 0.0)
    replies = Replies()
    _dispatch(hub, _call(2, "list_machines"), replies)
    rows = cast("list[object]", json.loads(replies.text())["machines"])
    row = as_dict(rows[1])
    assert not member.closed.is_set(), "list_machines killed a session with a call running on it"
    assert row["state"] == "online" and "busy" in str(row["reason"])


def test_logged_tool_names_cannot_inject_lines_or_escapes(hub: Hub, sessions: SessionFactory, log: Log) -> None:
    write_fleet({"alpha": "alpha"})
    replies = Replies()
    _dispatch(hub, _call(40, "evil\nfleet: forged\x1b[2J", {"machine": "alpha"}), replies)
    replies.wait()
    until(lambda: log.has("status=ok"), "the call was logged")
    assert "\x1b" not in log.text and "evil\nfleet: forged" not in log.text


def test_a_non_finite_argument_is_refused_not_forwarded_as_infinity(hub: Hub, sessions: SessionFactory) -> None:
    write_fleet({"alpha": "alpha"})
    huge = float("inf")  # what a 1e999 literal parses to
    remote = Replies()
    assert _dispatch(hub, _call(50, "whoami", {"machine": "alpha", "n": huge}), remote) is None
    assert "finite" in remote.text()
    assert sessions.made == [] or sessions.made[0].requests == []
    local = Replies()
    assert _dispatch(hub, _call(51, "whoami", {"machine": "local", "n": huge}), local) is None
    assert "finite" in local.text()


def test_without_a_fleet_a_non_finite_argument_for_local_is_refused(hub: Hub) -> None:
    replies = Replies()
    assert _dispatch(hub, _call(52, "whoami", {"machine": "local", "n": float("inf")}), replies) is None
    assert "finite" in replies.text()


def test_an_output_cap_drops_the_text_items_after_the_cut(hub: Hub) -> None:
    write_fleet({"alpha": "alpha"}, settings="max_output = 5")
    config = hub.config()
    member = config.members[0]
    result: dict[str, object] = {
        "content": [
            {"type": "text", "text": "abcdefgh"},
            {"type": "image", "data": "x"},
            {"type": "text", "text": "later"},
        ]
    }
    kept = cast("list[dict[str, object]]", hub._remote_result(config, member, "whoami", result)["content"])  # pyright: ignore[reportPrivateUsage]
    assert next(item.get("text") for item in kept if item["type"] == "text") == "abcde"
    assert all(item.get("text") != "" for item in kept) and not any(item.get("text") == "later" for item in kept)
    assert any(item["type"] == "image" for item in kept)
