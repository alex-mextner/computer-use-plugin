"""The login password of the OAuth page (public mode): generated locally, kept in a 0600 env file, never printed or logged.

The file holds `PASSWORD=<value>` and is read by systemd (`EnvironmentFile=`) or by `run` into the proxy's environment, so the
value is never in an argv. The keychain CLI is the preferred store when the user wants one; this file is the default so the stack
starts at boot without an unlocked keychain.
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path

PASSWORD_VARIABLE = "PASSWORD"


def ensure_password(path: Path) -> bool:
    """Create the env file with a new random password when it has none; returns whether it was created."""
    if read_password(path):
        path.chmod(0o600)
        return False
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # No O_TRUNC: the mode argument of os.open applies only to a NEW file, so an existing 0644 file would keep its mode. The
    # permissions are fixed on the open descriptor BEFORE the secret is written, and the old content (an env file with no
    # PASSWORD line) is truncated only after that.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.ftruncate(fd, 0)
    except OSError:
        os.close(fd)
        raise
    with os.fdopen(fd, "w") as handle:
        handle.write(f"{PASSWORD_VARIABLE}={secrets.token_urlsafe(24)}\n")
    return True


def read_password(path: Path) -> str:
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return ""
    for line in lines:
        name, _, value = line.partition("=")
        if name.strip() == PASSWORD_VARIABLE:
            return value.strip().strip("'\"")
    return ""
