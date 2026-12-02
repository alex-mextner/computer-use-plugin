"""Cloudflare named-tunnel setup around the pinned `cloudflared`: login, create the tunnel, route the hostname.

WHAT: three idempotent steps, each skipped when it is already done. cloudflared keeps its own state in `~/.cloudflared` (the account
certificate `cert.pem` and one `<tunnel id>.json` credentials file per tunnel); this module never reads or prints those secrets and
never prints a tunnel id (ids and credentials identify the account).
INVARIANTS: only the pinned binary is run; `login` is interactive by nature (cloudflared prints a URL and waits for the browser) so
its output goes straight to the terminal; creating the DNS route changes the user's zone, so the caller asks first.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from agenttools_errors import AgentToolError, NetworkError, PermissionDeniedError

Runner = Callable[[list[str], bool], subprocess.CompletedProcess[str]]


def cloudflared_dir() -> Path:
    return Path(os.environ.get("HOME") or Path.home()) / ".cloudflared"


def _run(argv: list[str], interactive: bool) -> subprocess.CompletedProcess[str]:
    if interactive:
        return subprocess.run(argv, text=True, check=False)
    return subprocess.run(argv, capture_output=True, text=True, check=False)


@dataclass(frozen=True)
class Cloudflare:
    binary: Path
    runner: Runner = _run

    def logged_in(self) -> bool:
        return (cloudflared_dir() / "cert.pem").is_file()

    def login(self) -> None:
        result = self.runner([str(self.binary), "tunnel", "login"], True)
        if result.returncode != 0 or not self.logged_in():
            raise PermissionDeniedError(
                what="the Cloudflare login did not finish",
                why="no account certificate was written to ~/.cloudflared",
                fix="run `computer chatgpt login` again and authorize the domain in the browser page cloudflared shows",
            )

    def tunnel_exists(self, name: str) -> bool:
        result = self.runner([str(self.binary), "tunnel", "list", "--output", "json", "--name", name], False)
        if result.returncode != 0:
            raise NetworkError(
                what="cannot list Cloudflare tunnels",
                why=(result.stderr or result.stdout).strip()[-300:],
                fix="check the login and the network",
            )
        try:
            listed: object = json.loads(result.stdout or "[]")
        except ValueError:
            return False
        return isinstance(listed, list) and any(isinstance(item, dict) and item.get("name") == name for item in listed)  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]

    def create_tunnel(self, name: str) -> None:
        result = self.runner([str(self.binary), "tunnel", "create", name], False)
        if result.returncode != 0:
            raise AgentToolError(
                what=f"cannot create the tunnel {name!r}",
                why=(result.stderr or result.stdout).strip()[-300:],
                fix="check the Cloudflare login",
            )

    def route_dns(self, name: str, hostname: str) -> bool:
        """Point `hostname` at the tunnel; returns False when the record already exists (nothing changed)."""
        result = self.runner([str(self.binary), "tunnel", "route", "dns", name, hostname], False)
        text = (result.stderr or "") + (result.stdout or "")
        if result.returncode == 0:
            return True
        if "already exists" in text.lower():
            return False
        raise AgentToolError(
            what=f"cannot route {hostname} to the tunnel",
            why=text.strip()[-300:],
            fix="the domain must be on the logged-in Cloudflare account",
        )
