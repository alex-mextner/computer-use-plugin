"""The probe cache: concurrent writers (the hub's worker threads and `fleet status`, a second process) never lose an entry."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from computerlib import package_version
from computerlib.fleet import status
from computerlib.fleet.config import Member, fleet_dir
from computerlib.fleet.session import UNREACHABLE, MemberError
from computerlib.fleet.status import MemberStatus
from computerlib.pins import DESKTOP_COMMANDER_VERSION

REPO = Path(__file__).resolve().parents[2]
PER_WRITER = 12

CHILD = """
import sys
from computerlib.fleet.status import MemberStatus, record

for index in range(int(sys.argv[2])):
    record(MemberStatus(name=f"{sys.argv[1]}-{index}", state="online"))
"""


def _names(prefix: str) -> set[str]:
    return {f"{prefix}-{index}" for index in range(PER_WRITER)}


def _record_online(name: str) -> None:
    status.record(MemberStatus(name=name, state="online"))


def test_parallel_threads_each_keep_their_entry() -> None:
    names = sorted(name for prefix in "abcdefgh" for name in _names(prefix))
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_record_online, names))
    assert set(status.load_cache()) == set(names)


def test_another_process_recording_at_the_same_time_loses_nothing() -> None:
    children = [
        subprocess.Popen(
            [sys.executable, "-c", CHILD, prefix, str(PER_WRITER)], cwd=REPO, env={**os.environ, "PYTHONPATH": str(REPO)}
        )
        for prefix in ("p1", "p2")
    ]
    names = sorted(name for prefix in "abcd" for name in _names(prefix))
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(_record_online, names))
    assert [child.wait(timeout=120) for child in children] == [0, 0]
    assert set(status.load_cache()) == set(names) | _names("p1") | _names("p2")


def test_the_cache_stays_private_and_leaves_no_temporary_file() -> None:
    status.record(MemberStatus(name="solo", state="online"))
    cache = fleet_dir() / "status.json"
    assert stat.S_IMODE(cache.stat().st_mode) == 0o600
    assert not [path for path in fleet_dir().iterdir() if path.name.endswith(".tmp")]


def test_forgetting_a_member_keeps_the_others() -> None:
    status.record(MemberStatus(name="keep", state="online"), MemberStatus(name="drop", state="online"))
    status.forget("drop")
    assert set(status.load_cache()) == {"keep"}


def test_drift_compares_with_the_hubs_pinned_versions() -> None:
    assert status.drift_of(package_version(), DESKTOP_COMMANDER_VERSION) == ()
    assert status.drift_of(package_version(), "0.0.1") == (
        f"Desktop Commander 0.0.1 here, {DESKTOP_COMMANDER_VERSION} pinned by the hub",
    )


class _Clock:
    """What `status` sees as the `time` module: one clock that only the stand-in session moves."""

    def __init__(self) -> None:
        self.now = 1000.0

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.now


class _SlowSession:
    """A `MemberSession` whose handshake takes `takes` seconds of `clock`, then answers or fails."""

    def __init__(self, clock: _Clock, takes: float, fails: bool) -> None:
        self.clock, self.takes, self.fails = clock, takes, fails

    def start(self, hub_version: str, timeout: float) -> dict[str, object]:
        del hub_version, timeout
        self.clock.now += self.takes
        if self.fails:
            raise MemberError(UNREACHABLE, "no answer to the MCP handshake")
        return {"serverInfo": {"name": "desktop-commander", "version": DESKTOP_COMMANDER_VERSION}}

    def close(self) -> None:
        pass


@pytest.mark.parametrize("fails", [False, True])
def test_a_slow_probe_is_stamped_when_its_handshake_ends_so_the_next_look_can_reuse_it(
    monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    clock = _Clock()

    def slow_session(name: str, argv: Sequence[str]) -> _SlowSession:
        del name, argv
        return _SlowSession(clock, 40.0, fails)

    def argv(member: Member) -> list[str]:
        return [member.ssh]

    monkeypatch.setattr(status, "time", clock)
    monkeypatch.setattr(status, "MemberSession", slow_session)
    monkeypatch.setattr(status, "session_argv", argv)
    found = status.probe(Member(name="alpha", ssh="alpha"), 60.0)
    assert found.checked_at == 1040.0, "stamped when the handshake began: a 40 s start is already older than the cache"
    assert found.checked_at + status.CACHE_MAX_AGE > clock.now
    if not fails:
        assert found.state == "online" and found.last_seen == 1040.0 and found.latency_ms == 40000
