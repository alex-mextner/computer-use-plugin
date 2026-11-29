"""The probe cache: concurrent writers (the hub's worker threads and `fleet status`, a second process) never lose an entry."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from computerlib import package_version
from computerlib.fleet import status
from computerlib.fleet.config import fleet_dir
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
