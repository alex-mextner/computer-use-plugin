"""`computer chatgpt quiet -- COMMAND [ARGS...]` (internal; the bridge unit runs it): run COMMAND with its stdout AND stderr cut down to
what is worth a journal line. The streams stay separate on the way out and the exit status is the command's own.

Why: mcp-auth-proxy writes one JSON access line per request (raw OAuth query strings included) and the supergateway it starts for the
stdio backend writes a copy of EVERY JSON-RPC message (tool arguments and results included) plus chatter per request. The journal is no
place for that (disk, privacy); the shim's access log keeps the compact record.
  dropped: the proxy's INFO access lines; supergateway's message copies; other supergateway lines unless they mention
           error, warn, fail, exception, fatal, panic, refused or timeout
  kept:    everything else (startup problems, warnings, errors, panics)

Both streams go through the same filter: the proxy's production logger (zap) writes its access records to STDERR, so filtering only
stdout let query strings reach the journal. One pump thread per stream, so an idle stream never blocks the other and a full pipe
never stalls the child. SIGTERM/SIGINT are forwarded to the child. The wrapper exits as soon as the child does (status = the child's
own): output pumps get a short bounded drain, so a descendant holding the pipes open cannot keep the unit alive past a proxy crash.
"""

from __future__ import annotations

import argparse
import signal
import subprocess
import sys
import threading
import time
from typing import TextIO

from agenttools_errors import UsageError

from computerlib.targets.chatgpt.commands import Command

TROUBLE_WORDS = ("error", "warn", "fail", "exception", "fatal", "panic", "refused", "timeout")
DRAIN_SECONDS = 3.0


def keep_line(line: str) -> bool:
    """Whether an output line of the bridge (either stream) belongs in the journal."""
    if '"severity":"INFO"' in line:
        return False
    if line.startswith("[supergateway] "):
        if line.startswith(("[supergateway] StreamableHttp ", "[supergateway] Child ")):
            return False
        return any(word in line.lower() for word in TROUBLE_WORDS)
    return True


def _pump(source: TextIO, sink: TextIO) -> None:
    for line in source:
        if keep_line(line):
            sink.write(line)
            sink.flush()


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("argv", nargs=argparse.REMAINDER, help="the command to run, after --")


def run(args: argparse.Namespace) -> int:
    argv: list[str] = list(args.argv)
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        raise UsageError(what="no command to run", why="quiet needs a command after --", fix="computer chatgpt quiet -- <command> [args]")
    child = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace", bufsize=1)

    def forward(signum: int, _frame: object) -> None:
        child.send_signal(signum)

    signal.signal(signal.SIGTERM, forward)
    signal.signal(signal.SIGINT, forward)
    assert child.stdout is not None and child.stderr is not None
    pumps = [
        threading.Thread(target=_pump, args=(child.stdout, sys.stdout), daemon=True),
        threading.Thread(target=_pump, args=(child.stderr, sys.stderr), daemon=True),
    ]
    for pump in pumps:
        pump.start()
    # The child's exit decides the wrapper's: a descendant that inherited a pipe and outlives it keeps the pumps from ever seeing EOF,
    # and waiting for them first would hide the exit from systemd (`Restart=always` never fires). Drain what is already in the pipes
    # for a short shared deadline, then leave; the pumps are daemon threads.
    status = child.wait()
    deadline = time.monotonic() + DRAIN_SECONDS
    for pump in pumps:
        pump.join(max(0.0, deadline - time.monotonic()))
    return status if status >= 0 else 128 - status  # a signal death is -N: report it the way a shell does, 128+N


COMMAND = Command("quiet", "(internal) run a command with its noisy output filtered, for the journal", configure, run)
