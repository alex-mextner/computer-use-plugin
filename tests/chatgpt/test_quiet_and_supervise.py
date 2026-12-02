from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from computerlib.targets.chatgpt import supervise
from computerlib.targets.chatgpt.commands.quiet import keep_line
from computerlib.targets.chatgpt.stack import Process
from computerlib.targets.chatgpt.supervise import run_foreground


def test_the_journal_keeps_problems_and_drops_per_request_chatter() -> None:
    assert not keep_line('{"severity":"INFO","message":"request"}\n')
    assert not keep_line("[supergateway] StreamableHttp message: {...tool arguments...}\n")
    assert not keep_line("[supergateway] Child stdout: {...}\n")
    assert not keep_line("[supergateway] listening on 8000\n")
    assert keep_line("[supergateway] fatal: cannot bind port\n")
    assert keep_line('{"severity":"ERROR","message":"boom"}\n')
    assert keep_line("panic: runtime error\n")


def test_quiet_passes_only_worth_while_lines_and_the_exit_status_of_the_command() -> None:
    script = 'print("{\\"severity\\":\\"INFO\\"}"); print("a warning"); raise SystemExit(3)'
    result = subprocess.run(
        [sys.executable, "-m", "computerlib.cli", "chatgpt", "quiet", "--", sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.stdout == "a warning\n"
    assert result.returncode == 3


def test_quiet_filters_stderr_too_because_the_proxy_logs_access_records_there() -> None:
    access = '{"severity":"INFO","msg":"access","uri":"/.idp/auth?code=SYNTHETIC&state=SYNTHETIC"}'
    script = (
        "import sys\n"
        "for stream in (sys.stdout, sys.stderr):\n"
        f"    print({access!r}, file=stream)\n"
        'print(\'{"severity":"ERROR","msg":"boom"}\', file=sys.stderr)\n'
        "print('out-warning', file=sys.stdout)\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "computerlib.cli", "chatgpt", "quiet", "--", sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert "SYNTHETIC" not in result.stdout + result.stderr
    assert result.stderr == '{"severity":"ERROR","msg":"boom"}\n'
    assert result.stdout == "out-warning\n"
    assert result.returncode == 0


def test_a_dash_dash_inside_the_command_is_left_alone() -> None:
    script = "import sys; print(' '.join(sys.argv[1:]))"
    result = subprocess.run(
        [sys.executable, "-m", "computerlib.cli", "chatgpt", "quiet", "--", sys.executable, "-c", script, "a", "--", "b"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.stdout == "a -- b\n"


def test_the_foreground_run_stops_everything_when_one_process_exits(tmp_path: object) -> None:
    long = Process("long", "d", (sys.executable, "-c", "import time; time.sleep(60)"))
    short = Process("short", "d", (sys.executable, "-c", "raise SystemExit(7)"))
    started = time.monotonic()
    assert run_foreground([long, short], settle_seconds=0.05) == 7
    assert time.monotonic() - started < 10


def _alive(pid: int) -> bool:
    """Alive and not a zombie (an orphan reaped late by a container's init still shows up for kill(pid, 0))."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return False
    return state != "Z"


def _read_pid(path: Path) -> int | None:
    text = path.read_text().strip() if path.exists() else ""
    return int(text) if text.isdigit() else None


STUBBORN_CHILD = """
import os, signal, subprocess, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
grandchild = (
    "import os, signal, sys, time\\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\\n"
    "open(sys.argv[1], 'w').write(str(os.getpid()))\\n"
    "time.sleep(60)\\n"
)
subprocess.Popen([sys.executable, "-c", grandchild, sys.argv[2]])
open(sys.argv[1], "w").write(str(os.getpid()))
time.sleep(60)
"""

WAIT_THEN_EXIT = """
import pathlib, sys, time
paths = [pathlib.Path(p) for p in sys.argv[1:]]
deadline = time.monotonic() + 20
while time.monotonic() < deadline and not all(p.exists() and p.read_text().strip().isdigit() for p in paths):
    time.sleep(0.05)
"""


def test_shutdown_kills_descendants_that_ignore_sigterm_once_the_grace_is_over(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(supervise, "STOP_GRACE_SECONDS", 0.5)
    child_pid_file = tmp_path / "child.pid"
    grandchild_pid_file = tmp_path / "grandchild.pid"
    child_script = tmp_path / "stubborn.py"
    child_script.write_text(STUBBORN_CHILD)
    # The real quiet wrapper is the direct child, like the bridge unit: the stubborn process and its own child sit below it.
    wrapper = Process(
        "wrapper",
        "d",
        (
            sys.executable,
            "-m",
            "computerlib.cli",
            "chatgpt",
            "quiet",
            "--",
            sys.executable,
            str(child_script),
            str(child_pid_file),
            str(grandchild_pid_file),
        ),
    )
    trigger = Process("trigger", "d", (sys.executable, "-c", WAIT_THEN_EXIT, str(child_pid_file), str(grandchild_pid_file)))
    try:
        assert run_foreground([wrapper, trigger], settle_seconds=0.05) == 0
        pids = [_read_pid(child_pid_file), _read_pid(grandchild_pid_file)]
        assert None not in pids
        survivors = [pid for pid in pids if pid is not None]
        deadline = time.monotonic() + 10
        while any(_alive(pid) for pid in survivors) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert [pid for pid in survivors if _alive(pid)] == []
    finally:
        for path in (child_pid_file, grandchild_pid_file):
            pid = _read_pid(path)
            if pid is not None and _alive(pid):
                os.kill(pid, signal.SIGKILL)


def test_the_password_reaches_a_process_environment_not_its_argv(tmp_path: object) -> None:
    secret_file = Path(str(tmp_path)) / "auth.env"
    secret_file.write_text("PASSWORD=s3cret\n")
    out = Path(str(tmp_path)) / "seen"
    code = f"import os, sys; open({str(out)!r}, 'w').write(os.environ.get('PASSWORD', '') + '|' + ' '.join(sys.argv))"
    process = Process("p", "d", (sys.executable, "-c", code), env_files=(secret_file,))
    assert run_foreground([process], settle_seconds=0.05) == 0
    seen = out.read_text()
    assert seen.startswith("s3cret|")
    assert "s3cret" not in seen.split("|", 1)[1]


HOLDS_THE_PIPES = """
import subprocess, sys
grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"])  # inherits both pipes of this process
print(grandchild.pid, flush=True)
print("last words", file=sys.stderr, flush=True)
raise SystemExit(7)
"""


def test_quiet_exits_with_the_childs_status_even_when_a_descendant_keeps_the_pipes_open() -> None:
    """The bridge unit relies on this: a wrapper stuck behind an orphaned pipe holder never lets systemd see the proxy die."""
    grandchild: int | None = None
    started = time.monotonic()
    try:
        result = subprocess.run(
            [sys.executable, "-m", "computerlib.cli", "chatgpt", "quiet", "--", sys.executable, "-c", HOLDS_THE_PIPES],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        grandchild = int(result.stdout.split()[0])
        assert result.returncode == 7
        assert time.monotonic() - started < 15
        assert result.stderr == "last words\n"  # what was already in the pipe still got through
    finally:
        if grandchild is not None and _alive(grandchild):
            os.kill(grandchild, signal.SIGKILL)


def test_quiet_reports_a_child_ended_by_a_signal_as_128_plus_the_signal() -> None:
    """`Popen.wait()` returns -N for a signal death; `sys.exit(-15)` would exit with status 241, which no tool reads as SIGTERM."""
    script = "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"
    result = subprocess.run(
        [sys.executable, "-m", "computerlib.cli", "chatgpt", "quiet", "--", sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 143
