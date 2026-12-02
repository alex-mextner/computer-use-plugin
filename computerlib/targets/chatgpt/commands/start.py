"""`computer chatgpt start`: enable the units (they also start at boot) and wait until the stack serves (tunnel mode: until tunnel-client is
ready and polling the control plane)."""

from __future__ import annotations

import argparse
import getpass

from agenttools_errors import DriftError, MissingTargetError

from computerlib.targets.chatgpt.commands import Command
from computerlib.targets.chatgpt.context import load_context
from computerlib.targets.chatgpt.lifecycle import not_serving_reason, unit_names, wait_until_serving
from computerlib.targets.chatgpt.tunnel import has_key, require_tunnel_id


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--no-wait", action="store_true", help="return as soon as the units are started")
    parser.add_argument("--no-linger", action="store_true", help="do not enable lingering (the stack then stops when you log out)")


def run(args: argparse.Namespace) -> int:
    ctx = load_context()
    if ctx.settings.mode == "tunnel":
        require_tunnel_id(ctx.settings.tunnel_id)
        if not has_key(ctx.layout.tunnel_key_file):
            raise MissingTargetError(
                what="the tunnel runtime key is not stored",
                why=f"{ctx.layout.tunnel_key_file} is missing or empty, so tunnel-client could not authenticate",
                fix="run `computer chatgpt login --key-stdin` (or without the flag for a hidden prompt)",
            )
    names = unit_names(ctx)
    missing = [n for n in names if not (ctx.layout.unit_dir / n).exists()]
    if missing:
        raise MissingTargetError(
            what=f"unit file missing: {', '.join(missing)}",
            why=f"not found in {ctx.layout.unit_dir}",
            fix="run `computer chatgpt init`",
        )
    if not args.no_linger and not ctx.systemd.lingering(getpass.getuser()):
        ctx.systemd.enable_lingering(getpass.getuser())
        print("lingering enabled: the stack starts at boot without a login")
    ctx.systemd.enable_now(names)
    print(f"started: {', '.join(names)}")
    if args.no_wait:
        return 0
    if not wait_until_serving(ctx):
        raise DriftError(
            what="the stack did not start serving in time",
            why=not_serving_reason(ctx),
            fix="run `computer chatgpt doctor` and `journalctl --user -u " + names[0] + "`",
        )
    print("serving")
    return 0


COMMAND = Command("start", "enable and start the stack, wait until it serves", configure, run)
