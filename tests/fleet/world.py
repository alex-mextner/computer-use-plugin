"""A fleet of fake machines on local directories, reached through the fake `ssh` of tests/fleet/fake_ssh.py.

A member is a HOME with a real `computer mcp install` (fake node = tests/fleet/stub_member.py, fake npm) and a `computer` on its
PATH that runs this checkout's CLI, so the member side of every test is the real `computer mcp serve --local-only` in front of
the stub. `hub_env()` is what the hub's relay process needs to find the fake ssh.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from tests.fakes import MINIMAL_PATH, fake_node, fake_npm, write_executable

FAKE_SSH = Path(__file__).with_name("fake_ssh.py")
STUB_MEMBER = Path(__file__).with_name("stub_member.py")
# The member is the real CLI in a subprocess of its own, which sees the HOST's Chrome (CI images ship one): a member has none, so
# `write_pdf` is `unavailable` there whatever machine the tests run on. (The root conftest patches only the pytest process.)
MEMBER_BOOT = (
    "import sys; from computerlib import pdf_sandbox; pdf_sandbox.SYSTEM_CHROMES = (); "
    "from computerlib.cli import main; sys.exit(main())"
)


@dataclass(frozen=True)
class FakeMember:
    name: str
    path: Path

    @property
    def home(self) -> Path:
        return self.path / "home"

    @property
    def bin_dir(self) -> Path:
        return self.path / "bin"

    @property
    def authorized_keys(self) -> Path:
        return self.home / ".ssh" / "authorized_keys"

    @property
    def host_key_line(self) -> str:
        return (self.path / "host_key.pub").read_text().strip()

    def set_mode(self, mode: str) -> None:
        (self.path / "mode").write_text(mode)

    def env(self) -> dict[str, str]:
        return {"HOME": str(self.home), "PATH": f"{self.bin_dir}:{MINIMAL_PATH}"}


class FleetWorld:
    def __init__(self, root: Path, owner_home: Path) -> None:
        self.root = root
        self.owner_home = owner_home
        self.shims = root / "shims"
        (root / "members").mkdir(parents=True)
        write_executable(self.shims / "ssh", f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_SSH}" "$@"\n')
        write_executable(
            self.shims / "ssh-keyscan", f'#!/bin/sh\nFAKE_AS=ssh-keyscan exec "{sys.executable}" "{FAKE_SSH}" "$@"\n'
        )

    def hub_env(self) -> dict[str, str]:
        return {"FAKE_FLEET_ROOT": str(self.root), "PATH": f"{self.shims}:{MINIMAL_PATH}"}

    def ssh_calls(self) -> list[str]:
        log = self.root / "ssh.log"
        return log.read_text().splitlines() if log.exists() else []

    def connections(self) -> list[str]:
        """The ssh invocations that connect somewhere: `ssh -G` (what a session start resolves first) only reads configuration."""
        return [line for line in self.ssh_calls() if "-G" not in json.loads(line)["argv"]]

    def keyscan_calls(self) -> list[str]:
        """The hosts `ssh-keyscan` was asked about (it contacts the machine: `fleet add --disabled` must not)."""
        log = self.root / "keyscan.log"
        return log.read_text().splitlines() if log.exists() else []

    def add_member(
        self, name: str, *, dc_version: str = "0.3.2", marker: str | None = None, trusted: bool = True, mode: str = "ok"
    ) -> FakeMember:
        """A machine called `name` (also its ssh target). `trusted`: the owner's known_hosts has its host key, as after a first
        manual `ssh`. The hub's key is NOT authorised on it: that is what `fleet install` / `fleet add --yes` does."""
        path = self.root / "members" / name
        member = FakeMember(name, path)
        member.home.mkdir(parents=True)
        member.bin_dir.mkdir()
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"host-{name}", "-f", str(path / "host_key")], check=True
        )
        marker = marker or f"marker-{name}"
        fake_node(member.bin_dir, f"--version={dc_version}", stub=STUB_MEMBER)
        fake_npm(member.bin_dir)
        write_executable(
            member.bin_dir / "computer",
            f'#!/bin/sh\nFLEET_MARKER={marker} exec "{sys.executable}" -c \'{MEMBER_BOOT}\' "$@"\n',
        )
        done = subprocess.run(
            [str(member.bin_dir / "computer"), "mcp", "install"],
            env={**os.environ, **member.env()},
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == 0, done.stderr
        if mode != "ok":
            member.set_mode(mode)
        if trusted:
            self.owner_trusts(member)
        return member

    def owner_key(self, name: str = "id_owner") -> Path:
        """A passphrase-less private key in the owner's ~/.ssh (what `Host * / IdentityFile` points at); the private path."""
        key = self.owner_home / ".ssh" / name
        key.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "owner@laptop", "-f", str(key)], check=True)
        return key

    def owner_config(self, text: str) -> None:
        """The owner's own ~/.ssh/config, the one `ssh` reads unless told `-F` something else."""
        config = self.owner_home / ".ssh" / "config"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(text)

    def owner_trusts(self, member: FakeMember) -> None:
        known = self.owner_home / ".ssh" / "known_hosts"
        known.parent.mkdir(parents=True, exist_ok=True)
        with known.open("a", encoding="utf-8") as handle:
            handle.write(f"{member.name} {member.host_key_line}\n")
