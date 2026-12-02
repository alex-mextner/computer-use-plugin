"""A member that is not reachable yet (sshd not up after a boot, its network not up, a cold board) is retried for a bounded time
before it is reported down, and one that needs the owner (key refused, host key, `computer` missing) is reported at once.
`start_with_retry` over scripted starts, then the whole hub over the fake ssh (`flaky:<n>`: refuses the first n connections)."""

from __future__ import annotations

import re
import threading
import time
from pathlib import Path
from typing import cast

import pytest

from computerlib.fleet import session as session_module
from computerlib.fleet.session import (
    OFFLINE,
    PENDING_AUTH,
    UNREACHABLE,
    MemberError,
    MemberSession,
    RequestCancelled,
    classify_failure,
    start_with_retry,
)
from tests.fleet.hub_harness import start_hub, until
from tests.fleet.world import FleetWorld
from tests.mcp_session import result_texts

REFUSED = MemberError(UNREACHABLE, "late refuses ssh connections (Connection refused)", retryable=True)
NO_ROUTE = MemberError(OFFLINE, "late cannot be reached over the network (No route to host)", retryable=True)
KEY_REFUSED = MemberError(PENDING_AUTH, "the hub's ssh key is not authorised on late")


class Script:
    """What each start does: the failures in order, then success. Stands in for the `MemberSession` of one attempt."""

    name = "script"

    def __init__(self, failures: list[MemberError], forever: MemberError | None = None, make_seconds: float = 0) -> None:
        self.failures = list(failures)
        self.forever = forever
        self.make_seconds = make_seconds
        self.timeouts: list[float] = []
        self.closed = 0

    def make(self) -> MemberSession:
        time.sleep(self.make_seconds)
        return cast("MemberSession", self)

    def start(self, hub_version: str, timeout: float) -> dict[str, object]:
        del hub_version
        self.timeouts.append(timeout)
        if self.failures:
            raise self.failures.pop(0)
        if self.forever is not None:
            raise self.forever
        return {"serverInfo": {"name": "desktop-commander"}}

    def close(self) -> None:
        self.closed += 1


def test_a_start_whose_limit_is_already_used_up_is_not_dialled(monkeypatch: pytest.MonkeyPatch) -> None:
    # A call that queued for most of the connector's ~100 s must not start a session (and run a command) it cannot answer for.
    monkeypatch.setattr(session_module, "_MIN_ATTEMPT", 0.05)
    script = Script([])
    with pytest.raises(MemberError) as caught:
        start_with_retry(script.make, "test", 20, 30, 0.01)
    assert script.timeouts == [] and script.closed == 1 and not caught.value.retryable


@pytest.fixture
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_module, "RETRY_DELAYS", (0.01, 0.02))
    monkeypatch.setattr(session_module, "_MIN_ATTEMPT", 0.05)


@pytest.mark.usefixtures("quick")
def test_a_member_that_comes_up_during_the_wait_is_reached_after_retries() -> None:
    script = Script([REFUSED, NO_ROUTE])
    told: list[tuple[int, float, str]] = []
    started = start_with_retry(
        script.make, "test", 20, 30, 80, lambda attempt, pause, error: told.append((attempt, pause, error.reason))
    )
    assert started.attempts == 3 and started.result == {"serverInfo": {"name": "desktop-commander"}}
    assert [(attempt, pause) for attempt, pause, _ in told] == [(2, 0.01), (3, 0.02)]
    assert told[0][2] == REFUSED.reason
    assert script.timeouts[0] == 20 and all(timeout <= 20 for timeout in script.timeouts)


@pytest.mark.usefixtures("quick")
def test_a_failure_that_needs_the_owner_is_raised_at_once_without_a_retry() -> None:
    script = Script([KEY_REFUSED])
    told: list[int] = []
    with pytest.raises(MemberError) as caught:
        start_with_retry(script.make, "test", 20, 30, 80, lambda attempt, pause, error: told.append(attempt))
    assert caught.value is KEY_REFUSED
    assert len(script.timeouts) == 1 and told == []


@pytest.mark.usefixtures("quick")
def test_the_last_failure_is_raised_when_the_budget_is_used_up() -> None:
    script = Script([], forever=REFUSED)
    began = time.monotonic()
    with pytest.raises(MemberError) as caught:
        start_with_retry(script.make, "test", 20, 0.3, 0.3)
    assert caught.value is REFUSED
    assert 2 < len(script.timeouts) < 40
    assert time.monotonic() - began < 2, "the retries went on past the budget"
    assert all(timeout <= 0.3 for timeout in script.timeouts), "an attempt outran the limit"


@pytest.mark.usefixtures("quick")
def test_a_budget_of_zero_tries_once() -> None:
    script = Script([], forever=REFUSED)
    with pytest.raises(MemberError):
        start_with_retry(script.make, "test", 20, 0, 5)
    assert len(script.timeouts) == 1


def test_a_slow_make_takes_the_time_the_next_attempt_needed(monkeypatch: pytest.MonkeyPatch) -> None:
    # The hub's factory resolves the ssh target (`ssh -G`, up to 10 s) before the attempt: when that leaves less than an attempt
    # needs, the attempt is not begun and the last failure is the answer, rather than an attempt that outruns the limit.
    monkeypatch.setattr(session_module, "RETRY_DELAYS", (0.01,))
    monkeypatch.setattr(session_module, "_MIN_ATTEMPT", 0.15)
    script = Script([], forever=REFUSED, make_seconds=0.2)
    began = time.monotonic()
    with pytest.raises(MemberError) as caught:
        start_with_retry(script.make, "test", 20, 0.7, 0.7)
    assert caught.value is REFUSED
    assert caught.value.attempts == len(script.timeouts) == 2, "the skipped attempt was counted"
    assert time.monotonic() - began < 1.0
    assert 0.15 <= script.timeouts[1] <= 0.7 - 0.4, script.timeouts


@pytest.mark.usefixtures("quick")
def test_a_retry_gets_the_whole_timeout_unless_the_limit_cuts_it() -> None:
    # A cold start after a reboot is the slowest one: cutting a late retry to what the budget has left would kill it.
    uncut = Script([REFUSED])
    started = start_with_retry(uncut.make, "test", 20, 60, 80)
    assert started.attempts == 2 and uncut.timeouts == [20, 20]
    cut = Script([REFUSED])
    start_with_retry(cut.make, "test", 20, 60, 5)
    assert all(0.05 <= timeout <= 5 for timeout in cut.timeouts), cut.timeouts  # the limit cuts every attempt, the first too


def test_a_connect_timeout_below_what_an_attempt_needs_still_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    # The production floor (_MIN_ATTEMPT, 6 s) must not apply to an owner's `connect_timeout = 5`: that attempt is the whole one.
    monkeypatch.setattr(session_module, "RETRY_DELAYS", (0.01,))
    script = Script([REFUSED])
    started = start_with_retry(script.make, "test", 5, 60, 80)
    assert started.attempts == 2 and script.timeouts == [5, 5]


@pytest.mark.usefixtures("quick")
def test_a_cancel_ends_the_wait_between_attempts() -> None:
    script = Script([], forever=REFUSED)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(RequestCancelled):
        start_with_retry(script.make, "test", 20, 30, 80, cancelled=cancel.is_set)
    assert len(script.timeouts) == 1


@pytest.mark.usefixtures("quick")
def test_an_unexpected_error_closes_the_attempt_and_is_not_retried() -> None:
    class Broken(Script):
        def start(self, hub_version: str, timeout: float) -> dict[str, object]:
            raise ValueError("unusable timeout")

    script = Broken([])
    with pytest.raises(ValueError, match="unusable"):
        start_with_retry(script.make, "test", 20, 30, 80)
    assert script.closed == 1


@pytest.mark.parametrize(
    ("stderr", "code", "retryable"),
    [
        ("ssh: connect to host box port 22: Connection refused", 255, True),
        ("ssh: connect to host box port 22: Connection timed out", 255, True),
        ("ssh: connect to host box port 22: No route to host", 255, True),
        ("ssh: connect to host box port 22: Network is unreachable", 255, True),
        ("ssh: Could not resolve hostname box: Name or service not known", 255, True),
        ("kex_exchange_identification: Connection closed by 100.64.0.2 port 22", 255, True),
        ("Connection reset by 100.64.0.2 port 22", 255, True),
        ("something odd", 255, True),
        ("", 255, True),
        ("ultra@box: Permission denied (publickey,password).", 255, False),
        ("Too many authentication failures", 255, False),
        ("Host key verification failed.", 255, False),
        ("WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!", 255, False),
        ("computer: error: unrecognized arguments: --local-only", 2, False),
        ("sh: 1: computer: not found", 127, False),
        ("sh: 1: /home/u/.local/bin/computer: Permission denied", 126, False),
        ("something odd", 1, False),
        ("Unable to negotiate with 10.0.0.5 port 22: no matching key exchange method found.", 255, False),
        ("command-line: line 0: Bad configuration option: foo", 255, False),
        ('Load key "/h/.ssh/id": invalid format', 255, False),
    ],
)
def test_only_what_time_can_cure_is_retryable(stderr: str, code: int, retryable: bool) -> None:
    assert classify_failure("box", stderr, code).retryable is retryable


# ---- the hub over the fake ssh ------------------------------------------------------------------------------------------------


def test_a_call_to_a_member_whose_sshd_is_not_up_yet_succeeds_once_it_is(
    world: FleetWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    late = world.add_member("late", mode="flaky:2")
    with start_hub(world, tmp_path, monkeypatch, [late]) as hub:
        assert "marker=marker-late" in hub.text("whoami", machine="late", timeout=40)
        log = hub.log()
    assert len(world.connections()) == 3, "two refused connections, then the one that worked"
    assert "fleet: machine=late retry=2 in_s=1 state=unreachable" in log
    assert "fleet: machine=late retry=3 in_s=2 state=unreachable" in log
    assert "fleet: machine=late retry=ok attempts=3" in log
    assert "fleet: machine=late tool=whoami status=ok" in log


def test_a_member_whose_key_is_refused_fails_at_once_with_no_retry(
    world: FleetWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refused = world.add_member("locked", mode="denied")
    with start_hub(world, tmp_path, monkeypatch, [refused]) as hub:
        answer = hub.call("whoami", machine="locked")
        log = hub.log()
    assert answer["isError"] is True
    text = " ".join(result_texts(answer))
    assert "pending-auth" in text and "fleet install locked --yes" in text and "attempts" not in text
    assert len(world.connections()) == 1
    assert "retry=" not in log


def test_a_member_that_stays_down_is_reported_after_the_budget_with_the_attempts_it_took(
    world: FleetWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    down = world.add_member("down", mode="refused")
    # A retry begins only while its pause and the 6 s an attempt needs fit in the budget: 10 s allows 2 to 4 attempts.
    with start_hub(world, tmp_path, monkeypatch, [down], settings="connect_retry_seconds = 10") as hub:
        began = time.monotonic()
        answer = hub.call("whoami", machine="down", timeout=40)
        waited = time.monotonic() - began
        log = hub.log()
    assert answer["isError"] is True
    text = " ".join(result_texts(answer))
    assert "down (unreachable)" in text and "refuses ssh connections" in text
    told = re.search(r"still failing after (\d+) attempts", text)
    assert told is not None, text
    attempts = int(told.group(1))
    assert 2 <= attempts <= 4 and len(world.connections()) == attempts
    assert 1 <= waited < 20, "the retries did not stop at the budget"
    assert f"fleet: machine=down retry=gave-up attempts={attempts} state=unreachable" in log


def test_retries_can_be_turned_off(world: FleetWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    down = world.add_member("down", mode="refused")
    with start_hub(world, tmp_path, monkeypatch, [down], settings="connect_retry_seconds = 0") as hub:
        answer = hub.call("whoami", machine="down")
        log = hub.log()
    assert answer["isError"] is True and "attempts" not in " ".join(result_texts(answer))
    assert len(world.connections()) == 1 and "retry=" not in log


def test_list_machines_calls_a_member_that_a_call_is_retrying_starting_not_unreachable(
    world: FleetWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    down = world.add_member("down", mode="refused")
    with start_hub(world, tmp_path, monkeypatch, [down], settings="connect_retry_seconds = 20") as hub:
        call: dict[str, object] = {"name": "whoami", "arguments": {"machine": "down"}}
        hub.session.send({"jsonrpc": "2.0", "id": "waiting", "method": "tools/call", "params": call})
        until(lambda: "fleet: machine=down retry=2" in hub.log(), "the call began retrying")
        row = hub.machines()["down"]
    assert row["state"] == "starting" and row["online"] is False
    reason = str(row["reason"])
    assert "keeps retrying for up to 20 s" in reason and "refuses ssh connections" in reason and "not unreachable" in reason
