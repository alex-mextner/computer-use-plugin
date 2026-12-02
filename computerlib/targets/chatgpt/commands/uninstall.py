"""`computer chatgpt uninstall`: stop the stack, remove the unit files, and with `--purge` also every file this target created.

Without `--purge` the OAuth state, the password, the access log and the installed binaries are kept (a re-install resumes with the
same sessions). `--purge` removes them; Cloudflare credentials (~/.cloudflared) are never touched.
"""

from __future__ import annotations

import argparse

from computerlib.targets.chatgpt.commands import Command
from computerlib.targets.chatgpt.context import load_context
from computerlib.targets.chatgpt.lifecycle import installed_unit_names
from computerlib.targets.chatgpt.removal import remove_tree
from computerlib.targets.chatgpt.settings import config_dir


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--purge", action="store_true", help="also delete config, password, OAuth state, access log and installed binaries")


def run(args: argparse.Namespace) -> int:
    ctx = load_context()
    names = list(reversed(installed_unit_names(ctx)))
    ctx.systemd.disable_now(names)
    ctx.systemd.remove(names)
    print(f"removed units: {', '.join(names) or 'none installed'}")
    if args.purge:
        # The password file first and the config (which names it) last: a purge that stops half way can be run again.
        for path in (ctx.layout.install_dir, ctx.layout.data_dir, ctx.layout.state_dir, ctx.layout.password_file, config_dir()):
            print(f"deleted {path}" if remove_tree(path) else f"already absent: {path}")
    return 0


COMMAND = Command("uninstall", "remove the units (--purge also all data and binaries)", configure, run)
