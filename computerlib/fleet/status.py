"""What the fleet knows about each member: a probe (a real MCP handshake over the hub's key), the cached result and version drift.

HOW IT IS REACHED: `computer chatgpt fleet status|doctor` probe, the hub's `list_machines` probes members that have no session
open, and the hub records every session start or failure it sees; all of them write the same small JSON cache next to the hub
key, so `fleet status` is cheap and `last seen` survives a restart. The hub's worker threads and `fleet status` (another process)
write it at the same time: every write is a read-modify-replace under a thread lock and an flock, so no entry is lost.
INVARIANTS: a probe starts the member's one allowed command and closes it again (it never leaves a Desktop Commander running on a
memory-tight member); a member that is not enabled is never contacted; a failed probe keeps the previous `last_seen`.
DRIFT: the pinned versions are identical on every machine by construction (`fleet install` installs the hub's release and the
Desktop Commander lock it carries), so every tool set is identical; a member whose `computer` or Desktop Commander version differs
from the hub's is reported, never silently served.
"""

from __future__ import annotations

import fcntl
import json
import os
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import cast

from computerlib import package_version
from computerlib.fileio import atomic_write
from computerlib.fleet.config import Member, fleet_dir
from computerlib.fleet.session import DISABLED, IDENTITY_KEY, ONLINE, STARTING, MemberError, MemberSession
from computerlib.fleet.ssh import session_argv
from computerlib.jsonvalue import as_dict, is_object
from computerlib.pins import DESKTOP_COMMANDER_VERSION

CACHE_MAX_AGE = 30.0


@dataclass(frozen=True)
class MemberStatus:
    name: str
    state: str
    reason: str = ""
    checked_at: float = 0.0
    last_seen: float | None = None
    latency_ms: int | None = None
    computer_version: str | None = None
    dc_version: str | None = None
    hostname: str | None = None
    os: str | None = None
    arch: str | None = None
    mem_total_mb: int | None = None
    mem_available_mb: int | None = None
    rss_mb: int | None = None
    write_pdf: str | None = None
    drift: tuple[str, ...] = field(default=())

    @property
    def online(self) -> bool:
        return self.state == ONLINE


def drift_of(computer_version: str | None, dc_version: str | None) -> tuple[str, ...]:
    """What differs from the hub's pinned versions, as short sentences; empty when the member matches."""
    notes: list[str] = []
    if computer_version is None:
        notes.append("computer version not reported (an older `computer` without fleet support)")
    elif computer_version != package_version():
        notes.append(f"computer {computer_version} here, {package_version()} on the hub")
    if dc_version is not None and dc_version != DESKTOP_COMMANDER_VERSION:
        notes.append(f"Desktop Commander {dc_version} here, {DESKTOP_COMMANDER_VERSION} pinned by the hub")
    return tuple(notes)


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def status_of_result(name: str, result: dict[str, object], latency_ms: int, now: float) -> MemberStatus:
    """The status of a member that just answered `initialize` with `result`."""
    meta = as_dict(as_dict(result.get("_meta")).get(IDENTITY_KEY))
    dc_version = _str(as_dict(result.get("serverInfo")).get("version"))
    computer_version = _str(meta.get("computer_version"))
    return MemberStatus(
        name=name,
        state=ONLINE,
        checked_at=now,
        last_seen=now,
        latency_ms=latency_ms,
        computer_version=computer_version,
        dc_version=dc_version,
        hostname=_str(meta.get("hostname")),
        os=_str(meta.get("os")),
        arch=_str(meta.get("arch")),
        mem_total_mb=_int(meta.get("mem_total_mb")),
        mem_available_mb=_int(meta.get("mem_available_mb")),
        rss_mb=_int(meta.get("rss_mb")),
        write_pdf=_str(meta.get("write_pdf")),
        drift=drift_of(computer_version, dc_version),
    )


def failed(name: str, error: MemberError, now: float, previous: MemberStatus | None) -> MemberStatus:
    """A member that could not serve: its state and reason, the facts of its last good contact kept for reference."""
    base = previous or MemberStatus(name=name, state=error.state)
    return replace(base, state=error.state, reason=error.reason, checked_at=now, latency_ms=None)


def starting(name: str, reason: str, now: float, previous: MemberStatus | None) -> MemberStatus:
    """A member whose handshake has not ended yet: neither up nor failed. The facts of its last good contact stay for reference.
    Never recorded in the cache: it says nothing about the member, only that an answer is still on its way."""
    base = previous or MemberStatus(name=name, state=STARTING)
    return replace(base, state=STARTING, reason=reason, checked_at=now, latency_ms=None)


def disabled(member: Member, now: float) -> MemberStatus:
    return MemberStatus(
        name=member.name, state=DISABLED, reason=member.note or "disabled in fleet.toml (enabled = false)", checked_at=now
    )


def probe(member: Member, timeout: float, previous: MemberStatus | None = None) -> MemberStatus:
    """Start the member's session, shake hands and close it: one real round trip over the hub's key. The status is stamped when
    the handshake ends, not when it began: a cold start of 40 s must not hand back a status that is already past CACHE_MAX_AGE."""
    if not member.enabled:
        return disabled(member, time.time())
    session = MemberSession(member.name, session_argv(member))
    began = time.monotonic()
    try:
        result = session.start(package_version(), timeout)
    except MemberError as error:
        return failed(member.name, error, time.time(), previous)
    finally:
        session.close()
    return status_of_result(member.name, result, round((time.monotonic() - began) * 1000), time.time())


# ---- the cache ------------------------------------------------------------------------------------------------------------


def _cache_file() -> Path:
    return fleet_dir() / "status.json"


def _from_json(name: str, raw: dict[str, object]) -> MemberStatus | None:
    values = {key: raw[key] for key in MemberStatus.__dataclass_fields__ if key in raw and key != "drift"}
    drift = raw.get("drift")
    notes = tuple(str(item) for item in cast("list[object]", drift)) if isinstance(drift, list) else ()
    try:
        return MemberStatus(**{**values, "name": name, "drift": notes})  # pyright: ignore[reportArgumentType]
    except TypeError:
        return None


def load_cache() -> dict[str, MemberStatus]:
    try:
        loaded: object = json.loads(_cache_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    found: dict[str, MemberStatus] = {}
    for name, raw in as_dict(as_dict(loaded).get("members")).items():
        if is_object(raw) and (status := _from_json(name, as_dict(raw))) is not None:
            found[name] = status
    return found


def _write_cache(cache: dict[str, MemberStatus]) -> None:
    body = {"members": {name: asdict(status) for name, status in sorted(cache.items())}}
    atomic_write(_cache_file(), json.dumps(body, indent=1) + "\n", mode=0o600)


_cache_lock = threading.Lock()


@contextmanager
def _exclusive() -> Generator[None]:
    """Hold the cache against every other writer: this process's worker threads (the lock) and the hub or `fleet status` running
    in another process (flock on a file next to the cache; the cache itself is replaced, so it cannot carry the lock)."""
    with _cache_lock:
        fleet_dir().mkdir(parents=True, exist_ok=True)
        fd = os.open(fleet_dir() / "status.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)  # closing releases the flock


def record(*statuses: MemberStatus) -> None:
    try:
        with _exclusive():
            cache = load_cache()  # read under the lock: another writer's entries must survive this write
            for status in statuses:
                cache[status.name] = status
            _write_cache(cache)
    except OSError:
        pass  # a cache that cannot be written only costs a probe next time


def forget(name: str) -> None:
    with _exclusive():
        cache = load_cache()
        if cache.pop(name, None) is not None:
            _write_cache(cache)
