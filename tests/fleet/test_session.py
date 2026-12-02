"""MemberSession against the stub member (tests/fleet/stub_member.py) directly, without a hub: framing limits, a reader that must
never die silently, cancellation, and cleanup after a failed start."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from typing import cast

import pytest

from computerlib.fleet.session import MAX_LINE_BYTES, UNREACHABLE, MemberError, MemberSession, RequestCancelled
from tests.fleet.world import STUB_MEMBER


@pytest.fixture
def session() -> Iterator[MemberSession]:
    member = MemberSession("stub", [sys.executable, str(STUB_MEMBER)])
    member.start("test", 10)
    yield member
    member.close()


def _call(session: MemberSession, name: str, arguments: dict[str, object], timeout: float = 20) -> dict[str, object]:
    return session.request("tools/call", {"name": name, "arguments": arguments}, timeout)


def _text(answer: dict[str, object]) -> str:
    result = cast("dict[str, list[dict[str, str]]]", answer["result"])
    return result["content"][0]["text"]


def test_a_large_single_line_answer_round_trips_promptly(session: MemberSession) -> None:
    # Unbuffered pipes read one byte per syscall; a megabytes-long line then takes seconds instead of milliseconds.
    size = 8 * 2**20
    started = time.monotonic()
    answer = _call(session, "big", {"size": size})
    assert len(_text(answer)) == size
    assert time.monotonic() - started < 3


def test_a_line_over_the_limit_ends_the_session(session: MemberSession) -> None:
    with pytest.raises(MemberError) as caught:
        _call(session, "big", {"size": MAX_LINE_BYTES + 1024})
    assert "MiB" in caught.value.reason
    assert not session.alive()


def test_a_deeply_nested_line_is_dropped_and_the_reader_keeps_going(session: MemberSession) -> None:
    # json.loads raises RecursionError on it; if that escaped, the reader would die and the answer below would never arrive.
    assert _text(_call(session, "nested", {"depth": 200000}, timeout=10)) == "after nested"
    assert session.alive()


def test_abandon_releases_a_blocked_request_and_drops_the_late_answer(session: MemberSession) -> None:
    ids: list[int] = []
    outcome: list[BaseException] = []

    def blocked() -> None:
        try:
            session.request("tools/call", {"name": "sleep", "arguments": {"seconds": 1.5}}, 30, on_id=ids.append)
        except BaseException as error:  # noqa: BLE001 - the test reports whatever ended the request
            outcome.append(error)

    thread = threading.Thread(target=blocked)
    thread.start()
    deadline = time.monotonic() + 5
    while not ids and time.monotonic() < deadline:
        time.sleep(0.01)
    started = time.monotonic()
    session.abandon(ids[0])
    thread.join(5)
    assert not thread.is_alive()
    assert time.monotonic() - started < 1
    assert len(outcome) == 1 and isinstance(outcome[0], RequestCancelled)
    # The member answers the abandoned id later; the session stays usable and nothing waits for it.
    time.sleep(1.8)
    assert session.alive()
    assert _text(_call(session, "echo_args", {"a": 1})) == '{"a": 1}'


def test_abandoning_an_unknown_request_is_harmless(session: MemberSession) -> None:
    session.abandon(987654)
    assert session.alive()


def test_a_failed_start_closes_the_spawned_process(monkeypatch: pytest.MonkeyPatch) -> None:
    member = MemberSession("stub", [sys.executable, str(STUB_MEMBER)])

    def refuse(_self: MemberSession, _method: str, _params: dict[str, object]) -> None:
        raise MemberError(UNREACHABLE, "the connection closed while sending")

    spawned: list[subprocess.Popen[bytes]] = []

    class RecordingPopen(subprocess.Popen[bytes]):
        """The session's own Popen call, remembered: the process is only reachable through the session that must close it."""

        def __init__(self, argv: Sequence[str], *, stdin: int, stdout: int, stderr: int, bufsize: int) -> None:
            super().__init__(argv, stdin=stdin, stdout=stdout, stderr=stderr, bufsize=bufsize)
            spawned.append(self)

    monkeypatch.setattr(MemberSession, "notify", refuse)
    monkeypatch.setattr(subprocess, "Popen", RecordingPopen)
    with pytest.raises(MemberError):
        member.start("test", 10)
    assert len(spawned) == 1 and spawned[0].poll() is not None


def test_a_crash_after_the_handshake_is_not_blamed_on_what_the_member_logged(session: MemberSession) -> None:
    with pytest.raises(MemberError) as caught:
        _call(session, "log_then_crash", {"message": "ENOENT: No such file or directory, open 'x'"}, timeout=10)
    assert caught.value.state == UNREACHABLE
    assert "fleet install" not in caught.value.reason
    assert "was not found" not in caught.value.reason


def test_a_request_abandoned_before_it_is_sent_is_never_written(session: MemberSession, monkeypatch: pytest.MonkeyPatch) -> None:
    # on_id publishes the id to whoever may cancel; a cancel landing right then must not be followed by the request itself.
    proc = session._proc  # pyright: ignore[reportPrivateUsage]
    assert proc is not None and proc.stdin is not None
    stdin = proc.stdin
    written: list[bytes] = []

    class Spy:
        def write(self, data: memoryview) -> int:
            written.append(bytes(data))
            return stdin.write(data) or 0

    monkeypatch.setattr(proc, "stdin", Spy())
    with pytest.raises(RequestCancelled):
        session.request("tools/call", {"name": "echo_args", "arguments": {}}, 10, on_id=session.abandon)
    assert written == []
    monkeypatch.undo()
    assert session.alive()


def test_a_handshake_timeout_names_the_timeout_even_when_the_member_logged_before_going_quiet() -> None:
    # A log line with a phrase the ssh rules know ("timed out") must not turn the silence into a network verdict that hides it.
    quiet = (
        "import sys, time; sys.stderr.write('desktop-commander: timed out loading configuration\\n'); "
        "sys.stderr.flush(); time.sleep(30)"
    )
    member = MemberSession("noisy", [sys.executable, "-c", quiet])
    with pytest.raises(MemberError) as caught:
        member.start("1", 1.0)
    assert "no answer to the MCP handshake within 1 s" in caught.value.reason
    assert caught.value.state == "unreachable"
    assert not member.alive()
