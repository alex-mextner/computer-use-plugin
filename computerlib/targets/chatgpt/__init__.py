"""Target `chatgpt`: give ChatGPT a shell and files on this PC (Desktop Commander behind an OAuth proxy, reached through a Cloudflare
tunnel). `computer chatgpt <command>`; the commands live in `commands/` and register themselves."""

from __future__ import annotations

import argparse

from computerlib.targets import Target
from computerlib.targets.chatgpt.commands import Command, discover_commands

NAME = "chatgpt"
HELP = "connect ChatGPT to this PC (init, start, status, connect, logs, doctor, ...)"


def _configure(parser: argparse.ArgumentParser) -> None:
    subs = parser.add_subparsers(dest="command", metavar="<command>")
    for command in discover_commands():
        sub = subs.add_parser(command.name, help=command.help, description=command.help, allow_abbrev=False)
        command.configure(sub)
        sub.set_defaults(chosen_command=command)
    parser.set_defaults(target_parser=parser)


def _run(args: argparse.Namespace) -> int:
    command: Command | None = getattr(args, "chosen_command", None)
    if command is None:
        args.target_parser.print_help()
        return 0
    return command.run(args)


TARGET = Target(NAME, HELP, _configure, _run)
