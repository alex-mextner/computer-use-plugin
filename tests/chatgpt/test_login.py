"""`computer chatgpt login` against a fake cloudflared in a scratch HOME (the real ~/.cloudflared is never involved)."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from computerlib.targets.chatgpt.settings import Settings, load_settings, save_settings
from tests.chatgpt.cli_helpers import layout, run_cli

FAKE_CLOUDFLARED = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
home = Path(os.environ["HOME"])
state = home / ".cloudflared"
state.mkdir(exist_ok=True)
tunnels = state / "fake-tunnels.json"
routes = state / "fake-routes.json"
known = json.loads(tunnels.read_text()) if tunnels.exists() else []
args = sys.argv[1:]
with (state / "fake-calls.log").open("a") as log:
    log.write(" ".join(args) + "\\n")
if args[:2] == ["tunnel", "login"]:
    if os.environ.get("FAKE_CF_LOGIN") != "fail":
        (state / "cert.pem").write_text("fake account certificate\\n")
elif args[:2] == ["tunnel", "list"]:
    print(json.dumps([{"id": "00000000-0000-0000-0000-000000000000", "name": n} for n in known if n == args[-1]]))
elif args[:2] == ["tunnel", "create"]:
    known.append(args[2])
    tunnels.write_text(json.dumps(known))
    print("Created tunnel " + args[2] + " with id 00000000-0000-0000-0000-000000000000")
elif args[:3] == ["tunnel", "route", "dns"]:
    seen = json.loads(routes.read_text()) if routes.exists() else []
    if args[4] in seen:
        print("An A, AAAA, or CNAME record with that host already exists", file=sys.stderr)
        sys.exit(1)
    routes.write_text(json.dumps(seen + [args[4]]))
"""


def _install_fake(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **env: str) -> Path:
    save_settings(Settings(hostname="dc.example.test", tunnel_name="my-tunnel"))
    binary = layout().bin_dir / "cloudflared"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text(FAKE_CLOUDFLARED)
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return Path(os.environ["HOME"]) / ".cloudflared"


def _calls(state: Path) -> list[str]:
    log = state / "fake-calls.log"
    return log.read_text().splitlines() if log.exists() else []


def test_login_logs_in_creates_the_tunnel_and_routes_the_hostname(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state = _install_fake(monkeypatch, tmp_path)
    result = run_cli(capsys, "login", "--yes")
    assert result.code == 0, result.err
    assert (state / "cert.pem").exists()
    assert json.loads((state / "fake-tunnels.json").read_text()) == ["my-tunnel"]
    assert json.loads((state / "fake-routes.json").read_text()) == ["dc.example.test"]
    assert "00000000-0000" not in result.out + result.err


def test_running_login_again_changes_nothing(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    state = _install_fake(monkeypatch, tmp_path)
    run_cli(capsys, "login", "--yes")
    before = _calls(state)
    again = run_cli(capsys, "login", "--yes")
    assert again.code == 0
    new = _calls(state)[len(before) :]
    assert not any(call.startswith(("tunnel login", "tunnel create")) for call in new)
    assert "already logged in" in again.out and "exists" in again.out and "already routed" in again.out


def test_dns_is_left_alone_without_consent(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    state = _install_fake(monkeypatch, tmp_path)
    result = run_cli(capsys, "login")
    assert result.code == 0
    assert "skipped" in result.out and "cloudflared tunnel route dns my-tunnel dc.example.test" in result.out
    assert not (state / "fake-routes.json").exists()


def test_skip_dns_never_touches_the_zone(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    state = _install_fake(monkeypatch, tmp_path)
    run_cli(capsys, "login", "--yes", "--skip-dns")
    assert not any(call.startswith("tunnel route") for call in _calls(state))


def test_an_unfinished_browser_login_is_reported_with_exit_8(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install_fake(monkeypatch, tmp_path, FAKE_CF_LOGIN="fail")
    result = run_cli(capsys, "login", "--yes")
    assert result.code == 8
    assert "login did not finish" in result.err


def test_a_new_tunnel_name_is_saved_to_the_config(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install_fake(monkeypatch, tmp_path)
    run_cli(capsys, "login", "--yes", "--tunnel-name", "other")
    assert load_settings().tunnel_name == "other"


def test_without_the_pinned_binary_login_says_how_to_get_it(capsys: pytest.CaptureFixture[str]) -> None:
    save_settings(Settings(hostname="dc.example.test"))
    result = run_cli(capsys, "login")
    assert result.code == 5
    assert "computer chatgpt init --tunnel-name" in result.err
