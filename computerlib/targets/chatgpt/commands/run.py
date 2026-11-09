"""`computer chatgpt run`: run the stack in the foreground without systemd, until Ctrl-C (development, proofs on scratch ports).

Uses the installed pinned binaries and the configured ports; point it at scratch ports and a scratch HOME to leave a running install
alone. Ctrl-C stops every process.
"""

from __future__ import annotations

import argparse

from agenttools_errors import MissingTargetError

from computerlib.targets.chatgpt.commands import Command
from computerlib.targets.chatgpt.context import load_context
from computerlib.targets.chatgpt.install import desktop_commander_launcher
from computerlib.targets.chatgpt.stack import module_launcher, stack
from computerlib.targets.chatgpt.supervise import run_foreground


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--no-tunnel", action="store_true", help="do not start cloudflared even when a tunnel is configured")


def run(args: argparse.Namespace) -> int:
    ctx = load_context()
    processes = stack(ctx.settings, ctx.layout, module_launcher())
    if args.no_tunnel:
        processes = [p for p in processes if p.name != "tunnel"]
    required = [ctx.layout.bin_dir / "mcp-auth-proxy", desktop_commander_launcher(ctx.layout.desktop_commander_dir)]
    required += [ctx.layout.bin_dir / "cloudflared"] if any(p.name == "tunnel" for p in processes) else []
    missing = [str(path) for path in required if not path.exists()]
    if missing:
        raise MissingTargetError(
            what=f"not installed: {', '.join(missing)}", why="the pinned downloads are missing", fix="run `computer chatgpt init`"
        )
    print("running in the foreground: " + ", ".join(p.name for p in processes) + " (Ctrl-C stops all)", flush=True)
    return run_foreground(processes)


COMMAND = Command("run", "run the stack in the foreground without systemd", configure, run)
