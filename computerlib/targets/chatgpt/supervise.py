"""Run the stack in the foreground without systemd (`computer chatgpt run`): start every process, stop all when one exits or on a signal.

No restarts here: this is for development and for proving the stack on scratch ports; systemd (Restart=always) is the supervisor of
a real install.

Every process runs in its own session, hence its own process group, and shutdown signals the GROUP: a process is usually a wrapper
(`quiet`, a node launcher) with descendants, and killing only the direct child left a SIGTERM-ignoring grandchild running after the
grace period. SIGTERM goes to every group first, then whatever still lives in a group once the grace is over gets SIGKILL. A separate
session also means a terminal Ctrl-C reaches only this supervisor, which then stops the groups itself.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path

from computerlib.targets.chatgpt.password import PASSWORD_VARIABLE, read_password
from computerlib.targets.chatgpt.stack import Process

STOP_GRACE_SECONDS = 8.0


def _environment(process: Process, base: dict[str, str]) -> dict[str, str]:
    env = dict(base)
    env.update(process.env)
    for path in process.env_files:
        value = read_password(Path(path))
        if value:
            env[PASSWORD_VARIABLE] = value
    return env


def run_foreground(processes: Sequence[Process], settle_seconds: float = 0.3) -> int:
    """Start the processes in order; return when the first one exits (after stopping the rest) with its exit status, or 0 on a signal."""
    children: list[subprocess.Popen[bytes]] = []
    stopping = False

    def request_stop(_signum: int, _frame: object) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    try:
        for process in processes:
            children.append(subprocess.Popen(list(process.argv), env=_environment(process, dict(os.environ)), start_new_session=True))
            time.sleep(settle_seconds)
        while not stopping and all(child.poll() is None for child in children):
            time.sleep(0.2)
        exited = [c.returncode for c in children if c.poll() is not None]
        return 0 if stopping or not exited else exited[0]
    finally:
        _stop_all(children)


def _signal_group(pgid: int, signum: int) -> bool:
    """Send `signum` to the process group; False when the group is gone (or is not ours to signal)."""
    try:
        os.killpg(pgid, signum)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _stop_all(children: Sequence[subprocess.Popen[bytes]]) -> None:
    # A leader that already exited still gets the signal: its descendants may live on in the group. The child is its group's leader
    # (start_new_session), so its pid is the group id; while any member lives the kernel does not recycle that id.
    for child in reversed(children):
        _signal_group(child.pid, signal.SIGTERM)
    deadline = time.monotonic() + STOP_GRACE_SECONDS
    while time.monotonic() < deadline:
        # poll() reaps an exited leader, otherwise its zombie would keep the group "alive" for the check below.
        for child in children:
            child.poll()
        if not any(_signal_group(child.pid, 0) for child in children):
            break
        time.sleep(0.05)
    for child in children:
        _signal_group(child.pid, signal.SIGKILL)
        child.wait()
