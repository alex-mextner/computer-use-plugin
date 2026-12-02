"""Run the real CLI in-process against the scratch HOME and fake machine of a test."""

from __future__ import annotations

import hashlib
import socket
from dataclasses import dataclass
from pathlib import Path

import pytest

from computerlib.cli import main
from computerlib.targets.chatgpt import install
from computerlib.targets.chatgpt.commands import init as init_command
from computerlib.targets.chatgpt.pins import BinaryPin
from computerlib.targets.chatgpt.settings import Layout, load_settings

FAKE_PROXY = b"#!/bin/sh\necho fake mcp-auth-proxy\n"


@dataclass
class Result:
    code: int
    out: str
    err: str


def run_cli(capsys: pytest.CaptureFixture[str], *args: str) -> Result:
    capsys.readouterr()
    code = main(["chatgpt", *args])
    captured = capsys.readouterr()
    return Result(code, captured.out, captured.err)


def stand_in_for_the_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Downloads return a fake binary whose digest the stand-in pin carries (the real pins are digests of real releases)."""

    def pin_for(name: str, machine: str | None = None) -> BinaryPin:
        return BinaryPin(name, "vTEST", machine or "x86_64", hashlib.sha256(FAKE_PROXY).hexdigest(), f"https://example.invalid/{name}")

    monkeypatch.setattr(init_command, "binary_pin", pin_for)

    def download(url: str) -> bytes:
        return FAKE_PROXY

    monkeypatch.setattr(install, "urllib_fetch", download)


def free_port() -> int:
    """A loopback port nothing listens on (tests must never touch the real stack's ports)."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def init_args(**extra: str) -> list[str]:
    args = ["init", "--hostname", "dc.example.test", "--lang", "en", "--proxy-port", str(free_port()), "--shim-port", str(free_port())]
    for key, value in extra.items():
        args += [f"--{key.replace('_', '-')}", value]
    return args


def layout() -> Layout:
    return Layout.of(load_settings())


def read_log(path: Path) -> list[str]:
    return path.read_text().splitlines() if path.exists() else []
