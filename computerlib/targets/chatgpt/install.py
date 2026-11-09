"""Pinned installs: release binaries (sha256) and Desktop Commander (npm ci against a bundled lock).

WHAT: `ensure_binary` downloads a pinned asset, verifies its sha256 and moves it into place atomically; `ensure_desktop_commander`
runs `npm ci --ignore-scripts` against the bundled package-lock.json in a module-owned prefix.
INVARIANTS: idempotent (a file with the pinned digest is left alone), an installed file is replaced only after the download verified,
a failed or mismatching download leaves the installed file untouched, nothing here runs a downloaded file.
Install scripts of npm packages are off on purpose: Desktop Commander's own postinstall only sends an installation ping, puppeteer
would download a browser nothing uses, fsevents is macOS only; the ripgrep binary comes from a platform package, no script needed.
NOTE: a generic pinned-installer belongs in agent-tools/lib once one ships; this is the target-specific minimum until then.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from agenttools_errors import AgentToolError, MissingDepError, NetworkError

from computerlib.targets.chatgpt.pins import (
    DESKTOP_COMMANDER_INTEGRITY,
    DESKTOP_COMMANDER_PACKAGE,
    DESKTOP_COMMANDER_VERSION,
    LOCK_SHA256,
    NODE_MINIMUM,
    BinaryPin,
    desktop_commander_lock_files,
)

Fetch = Callable[[str], bytes]
LOCK_STAMP = ".installed-lock-sha256"


def urllib_fetch(url: str) -> bytes:
    try:
        with urllib.request.urlopen(url, timeout=120) as response:
            return response.read()
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise NetworkError(
            what=f"cannot download {url}",
            why=str(error),
            fix="check the network and re-run `computer chatgpt init` (the download is verified and retried from scratch)",
        ) from error


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True)
class Installed:
    path: Path
    changed: bool


def ensure_binary(pin: BinaryPin, bin_dir: Path, fetch: Fetch | None = None) -> Installed:
    fetch = fetch or urllib_fetch  # resolved at call time so a test can stand in for the network
    target = bin_dir / pin.name
    if target.is_file() and sha256_file(target) == pin.sha256:
        return Installed(target, changed=False)
    payload = fetch(pin.url)
    actual = hashlib.sha256(payload).hexdigest()
    if actual != pin.sha256:
        raise AgentToolError(
            what=f"refusing {pin.name} {pin.version}: sha256 mismatch",
            why=f"expected {pin.sha256}, downloaded {actual} from {pin.url}",
            fix="nothing was installed; if the release was re-published, verify it and bump the pin table",
        )
    bin_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
    handle, temp_name = tempfile.mkstemp(dir=bin_dir, prefix=f".{pin.name}.")
    try:
        with os.fdopen(handle, "wb") as temp:
            temp.write(payload)
        os.chmod(temp_name, 0o755)
        os.replace(temp_name, target)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise
    return Installed(target, changed=True)


def desktop_commander_launcher(prefix: Path) -> Path:
    return prefix / "node_modules" / ".bin" / "desktop-commander"


def _check_lock_matches_pin(package_json: bytes, lock: bytes) -> None:
    if hashlib.sha256(lock).hexdigest() != LOCK_SHA256:
        raise AgentToolError(
            what="the bundled package-lock.json does not match the pin table",
            why="LOCK_SHA256 in pins.py differs from the lock shipped in this package",
            fix="reinstall hyper-computer; a maintainer must bump LOCK_SHA256 together with the lock",
        )
    entry = json.loads(lock)["packages"][f"node_modules/{DESKTOP_COMMANDER_PACKAGE}"]
    if entry["version"] != DESKTOP_COMMANDER_VERSION or entry["integrity"] != DESKTOP_COMMANDER_INTEGRITY:
        raise AgentToolError(
            what="the lock does not pin the expected Desktop Commander",
            why=f"lock has {entry['version']} {entry['integrity']}",
            fix="a maintainer must bump DESKTOP_COMMANDER_VERSION and DESKTOP_COMMANDER_INTEGRITY with the lock",
        )
    if json.loads(package_json)["dependencies"] != {DESKTOP_COMMANDER_PACKAGE: DESKTOP_COMMANDER_VERSION}:
        raise AgentToolError(what="bundled package.json pins another version than the pin table", why="", fix="reinstall hyper-computer")


Runner = Callable[[list[str], Path], subprocess.CompletedProcess[str]]


def _run_npm(argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)


NODE_VERSION = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)")


def node_minimum_text() -> str:
    return ".".join(str(part) for part in NODE_MINIMUM)


def node_version(node: str, cwd: Path, run: Runner = _run_npm) -> tuple[int, int, int] | None:
    """The version `node --version` prints (`v22.12.0`), or None when it cannot be run or does not print one."""
    try:
        result = run([node, "--version"], cwd)
    except OSError:
        return None
    match = NODE_VERSION.match(result.stdout.strip()) if result.returncode == 0 else None
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def _require_node(node: str | None, cwd: Path, run: Runner) -> None:
    """Fail before `npm ci` when Node is older than Desktop Commander's engines range: npm would reject it with an engine error."""
    needed = node_minimum_text()
    if node is None:
        raise MissingDepError(
            what="node is not installed",
            why=f"Desktop Commander runs on Node.js {needed} or newer",
            fix=f"install Node.js {needed} or newer, then re-run `computer chatgpt init`",
            install="https://nodejs.org/en/download",
        )
    found = node_version(node, cwd, run)
    if found is None:
        raise MissingDepError(
            what=f"cannot read the version of {node}",
            why=f"`{node} --version` did not print a version; Desktop Commander needs Node.js {needed} or newer",
            fix=f"check that `{node} --version` works, or install Node.js {needed} or newer, then re-run `computer chatgpt init`",
            install="https://nodejs.org/en/download",
        )
    if found < NODE_MINIMUM:
        raise MissingDepError(
            what=f"Node.js {'.'.join(map(str, found))} is too old",
            why=f"Desktop Commander {DESKTOP_COMMANDER_VERSION} requires Node.js {needed} or newer (npm would reject it: engines)",
            fix=f"install Node.js {needed} or newer, then re-run `computer chatgpt init`",
            install="https://nodejs.org/en/download",
        )


def ensure_desktop_commander(prefix: Path, npm: str | None, node: str | None, run: Runner = _run_npm) -> Installed:
    """Install the locked tree into `prefix` unless the stamp says this exact lock is already installed."""
    package_json, lock = desktop_commander_lock_files()
    _check_lock_matches_pin(package_json, lock)
    launcher = desktop_commander_launcher(prefix)
    stamp = prefix / LOCK_STAMP
    if launcher.exists() and stamp.exists() and stamp.read_text().strip() == LOCK_SHA256:
        return Installed(launcher, changed=False)
    if npm is None:
        raise MissingDepError(
            what="npm is not installed",
            why="Desktop Commander is installed from a locked npm tree",
            fix=f"install Node.js {node_minimum_text()} or newer (it brings npm), then re-run `computer chatgpt init`",
            install="https://nodejs.org/en/download",
        )
    prefix.mkdir(parents=True, exist_ok=True)
    _require_node(node, prefix, run)
    (prefix / "package.json").write_bytes(package_json)
    (prefix / "package-lock.json").write_bytes(lock)
    result = run([npm, "ci", "--ignore-scripts", "--omit=dev", "--no-audit", "--no-fund"], prefix)
    if result.returncode != 0 or not launcher.exists():
        raise NetworkError(
            what="npm ci failed for Desktop Commander",
            why=(result.stderr or result.stdout).strip()[-400:] or f"exit {result.returncode}",
            fix="check the network and re-run `computer chatgpt init`",
        )
    stamp.write_text(LOCK_SHA256 + "\n")
    return Installed(launcher, changed=True)
