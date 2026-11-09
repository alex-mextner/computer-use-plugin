from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest
from agenttools_errors import AgentToolError, MissingDepError, NetworkError

from computerlib.targets.chatgpt.install import LOCK_STAMP, desktop_commander_launcher, ensure_binary, ensure_desktop_commander
from computerlib.targets.chatgpt.pins import BinaryPin, binary_pin


def _pin(payload: bytes) -> BinaryPin:
    return BinaryPin("tool", "v1", "x86_64", hashlib.sha256(payload).hexdigest(), "https://example.invalid/tool")


def test_a_verified_download_is_installed_executable(tmp_path: Path) -> None:
    payload = b"#!/bin/sh\necho hi\n"
    result = ensure_binary(_pin(payload), tmp_path / "bin", fetch=lambda url: payload)
    assert result.changed
    assert result.path.read_bytes() == payload
    assert result.path.stat().st_mode & 0o111


def test_a_second_install_downloads_nothing(tmp_path: Path) -> None:
    payload = b"binary"
    pin = _pin(payload)
    ensure_binary(pin, tmp_path, fetch=lambda url: payload)

    def forbidden(url: str) -> bytes:
        raise AssertionError("downloaded again")

    assert not ensure_binary(pin, tmp_path, fetch=forbidden).changed


def test_a_download_with_the_wrong_digest_is_refused_and_the_installed_file_is_untouched(tmp_path: Path) -> None:
    good = b"good"
    pin = _pin(good)
    target = tmp_path / "bin"
    ensure_binary(pin, target, fetch=lambda url: good)
    other_pin = BinaryPin("tool", "v2", "x86_64", hashlib.sha256(b"v2").hexdigest(), "https://example.invalid/tool")
    with pytest.raises(AgentToolError) as caught:
        ensure_binary(other_pin, target, fetch=lambda url: b"tampered")
    assert "sha256 mismatch" in caught.value.what
    assert (target / "tool").read_bytes() == good
    assert [p.name for p in target.iterdir()] == ["tool"]


def test_a_failed_download_leaves_the_installed_file_untouched(tmp_path: Path) -> None:
    ensure_binary(_pin(b"old"), tmp_path, fetch=lambda url: b"old")
    newer = BinaryPin("tool", "v2", "x86_64", hashlib.sha256(b"new").hexdigest(), "https://example.invalid/tool")

    def offline(url: str) -> bytes:
        raise NetworkError(what="offline")

    with pytest.raises(NetworkError):
        ensure_binary(newer, tmp_path, fetch=offline)
    assert (tmp_path / "tool").read_bytes() == b"old"


def test_every_supported_architecture_has_a_pin_for_each_binary() -> None:
    for name in ("mcp-auth-proxy", "cloudflared"):
        for machine in ("x86_64", "aarch64"):
            pin = binary_pin(name, machine)
            assert pin is not None and len(pin.sha256) == 64 and pin.url.startswith("https://")
    assert binary_pin("mcp-auth-proxy", "riscv64") is None


def _fake_npm(created: list[Path]):
    def run(argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        assert argv[1:3] == ["ci", "--ignore-scripts"]
        launcher = desktop_commander_launcher(cwd)
        launcher.parent.mkdir(parents=True)
        launcher.write_text("#!/bin/sh\n")
        created.append(launcher)
        return subprocess.CompletedProcess(argv, 0, "", "")

    return run


def test_desktop_commander_is_installed_from_the_bundled_lock_once(tmp_path: Path) -> None:
    created: list[Path] = []
    first = ensure_desktop_commander(tmp_path, "npm", _fake_npm(created))
    again = ensure_desktop_commander(tmp_path, "npm", _fake_npm(created))
    assert first.changed and not again.changed
    assert len(created) == 1
    assert (tmp_path / LOCK_STAMP).read_text().strip()


def test_a_changed_lock_stamp_reinstalls(tmp_path: Path) -> None:
    created: list[Path] = []
    ensure_desktop_commander(tmp_path, "npm", _fake_npm(created))
    (tmp_path / LOCK_STAMP).write_text("stale\n")
    (tmp_path / "node_modules").rename(tmp_path / "old_modules")
    assert ensure_desktop_commander(tmp_path, "npm", _fake_npm(created)).changed


def test_a_missing_npm_is_a_missing_dependency_error(tmp_path: Path) -> None:
    with pytest.raises(MissingDepError):
        ensure_desktop_commander(tmp_path, None)


def test_a_failing_npm_ci_is_reported_and_nothing_is_stamped(tmp_path: Path) -> None:
    def failing(argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, "", "ECONNRESET")

    with pytest.raises(NetworkError) as caught:
        ensure_desktop_commander(tmp_path, "npm", failing)
    assert "ECONNRESET" in caught.value.why
    assert not (tmp_path / LOCK_STAMP).exists()
