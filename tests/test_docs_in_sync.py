"""The README documents exactly what the CLI has: every command and every flag, and the same comparison table `init` prints."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from computerlib.targets.chatgpt import compare
from computerlib.targets.chatgpt.commands import discover_commands

README = (Path(__file__).parent.parent / "README.md").read_text()


def _help_of(command_name: str) -> str:
    command = next(c for c in discover_commands() if c.name == command_name)
    parser = argparse.ArgumentParser(prog=command_name)
    command.configure(parser)
    return parser.format_help()


def test_every_command_is_in_the_readme_table() -> None:
    for command in discover_commands():
        assert f"`{command.name}`" in README, command.name


def test_every_flag_of_every_command_is_in_the_readme() -> None:
    missing = [
        f"{command.name} {flag}"
        for command in discover_commands()
        for flag in sorted(set(re.findall(r"--[a-z][a-z-]*", _help_of(command.name))) - {"--help"})
        if flag not in README
    ]
    assert missing == []


def test_the_readme_table_is_the_one_init_prints() -> None:
    printed = compare.render("en").split("\n\n")[1]
    assert printed in README
