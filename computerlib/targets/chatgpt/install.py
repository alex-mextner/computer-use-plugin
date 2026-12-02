"""Pinned installs: release binaries (sha256) and Desktop Commander (npm ci against a bundled lock).

WHAT: `ensure_binary` downloads a pinned asset, verifies its sha256 and moves it into place atomically; `ensure_zip_member` does the
same for one file inside a pinned zip (digest of the zip checked before it is opened, digest of the member before it is installed,
nothing else is ever extracted); `ensure_desktop_commander`
runs `npm ci --ignore-scripts` against the bundled package-lock.json in a module-owned prefix.
INVARIANTS: idempotent (a file with the pinned digest is left alone), an installed file is replaced only after the download verified,
a failed or mismatching download leaves the installed file untouched, nothing here runs a downloaded file.
Install scripts of npm packages are off on purpose: Desktop Commander's own postinstall only sends an installation ping, puppeteer
would download a browser nothing uses, fsevents is macOS only; the ripgrep binary comes from a platform package, no script needed.
NOTE: a generic pinned-installer belongs in agent-tools/lib once one ships; this is the target-specific minimum until then.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import tempfile
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from agenttools_errors import AgentToolError, MissingDepError, NetworkError

from computerlib.targets.chatgpt.pins import (
    DESKTOP_COMMANDER_INTEGRITY,
    DESKTOP_COMMANDER_PACKAGE,
    DESKTOP_COMMANDER_VERSION,
    LOCK_SHA256,
    BinaryPin,
    ZipMemberPin,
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


def _refuse(subject: str, expected: str, actual: str, url: str) -> AgentToolError:
    return AgentToolError(
        what=f"refusing {subject}: sha256 mismatch",
        why=f"expected {expected}, got {actual} from {url}",
        fix="nothing was installed; if the release was re-published, verify it and bump the pin table",
    )


def _place(payload: bytes, target: Path) -> None:
    """Write `payload` as an executable at `target` through a temp file in the same directory and an atomic rename."""
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    handle, temp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with os.fdopen(handle, "wb") as temp:
            temp.write(payload)
        os.chmod(temp_name, 0o755)
        os.replace(temp_name, target)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise


def ensure_binary(pin: BinaryPin, bin_dir: Path, fetch: Fetch | None = None) -> Installed:
    fetch = fetch or urllib_fetch  # resolved at call time so a test can stand in for the network
    target = bin_dir / pin.name
    if target.is_file() and sha256_file(target) == pin.sha256:
        return Installed(target, changed=False)
    payload = fetch(pin.url)
    actual = hashlib.sha256(payload).hexdigest()
    if actual != pin.sha256:
        raise _refuse(f"{pin.name} {pin.version}", pin.sha256, actual, pin.url)
    _place(payload, target)
    return Installed(target, changed=True)


def ensure_zip_member(pin: ZipMemberPin, bin_dir: Path, fetch: Fetch | None = None) -> Installed:
    """Install `pin.member` of the pinned zip as `bin_dir/<pin.name>`.

    The member is read into memory by its exact name (never extracted to a path the archive names, so a `../x` or absolute member name
    cannot write anywhere), exactly one entry must carry that name, and the other members (bundled cloudflared, licences) are ignored.
    """
    fetch = fetch or urllib_fetch
    target = bin_dir / pin.name
    if target.is_file() and sha256_file(target) == pin.member_sha256:
        return Installed(target, changed=False)
    archive = fetch(pin.url)
    actual = hashlib.sha256(archive).hexdigest()
    if actual != pin.zip_sha256:
        raise _refuse(f"{pin.name} {pin.version} (the zip)", pin.zip_sha256, actual, pin.url)
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as opened:
            matches = [info for info in opened.infolist() if info.filename == pin.member]
            if len(matches) != 1:
                raise AgentToolError(
                    what=f"refusing {pin.name} {pin.version}: the zip has {len(matches)} entries named {pin.member!r}",
                    why="the pinned zip holds exactly one such member",
                    fix="nothing was installed; verify the release and bump the pin table",
                )
            payload = opened.read(matches[0])
    except zipfile.BadZipFile as error:
        raise AgentToolError(
            what=f"refusing {pin.name} {pin.version}: the download is not a readable zip",
            why=str(error),
            fix="nothing was installed; re-run `computer chatgpt init`",
        ) from error
    member_actual = hashlib.sha256(payload).hexdigest()
    if member_actual != pin.member_sha256:
        raise _refuse(f"{pin.name} {pin.version} (member {pin.member!r})", pin.member_sha256, member_actual, pin.url)
    _place(payload, target)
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


def ensure_desktop_commander(prefix: Path, npm: str | None, run: Runner = _run_npm) -> Installed:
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
            fix="install Node.js 20 or newer, then re-run `computer chatgpt init`",
            install="sudo apt install nodejs npm",
        )
    prefix.mkdir(parents=True, exist_ok=True)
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
