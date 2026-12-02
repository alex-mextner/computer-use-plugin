"""Rehearsal of CUTOVER.md steps 2 and 3 on a scratch HOME shaped like the live machine.

The `config.toml` is read out of CUTOVER.md itself, so the document and the behaviour cannot drift apart. What is proven: `init` adopts the
live paths, ports and unit names, keeps the OAuth data, the password and the access log byte for byte, replaces the unit symlinks of the
`.files` checkout with regular files without writing through them, and starts, stops or restarts nothing. What is NOT proven here: the real
processes (no live stack is touched).
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path

import pytest

from computerlib.targets.chatgpt.password import PASSWORD_VARIABLE
from computerlib.targets.chatgpt.settings import config_file
from tests.chatgpt.cli_helpers import run_cli, stand_in_for_the_network
from tests.chatgpt.conftest import FakeMachine

CUTOVER = (Path(__file__).parent.parent.parent / "CUTOVER.md").read_text()
LIVE_UNIT = "[Unit]\nDescription=old hand-written unit {name}\n[Service]\nExecStart=/old/{name}\nRestart=always\n"
NAMES = ("bridge", "shim", "tunnel")
LIVE_VALUE = "placeholder-not-a-credential"
PASSWORD_LINE = f"{PASSWORD_VARIABLE}={LIVE_VALUE}\n"


def _documented_config() -> str:
    blocks = re.findall(r"```toml\n(.*?)```", CUTOVER, re.DOTALL)
    assert len(blocks) == 1, "CUTOVER.md must carry exactly one config.toml block"
    return blocks[0]


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _live_machine(home: Path) -> dict[str, Path]:
    dotfiles = home / ".files" / "ubuntu" / "files" / ".config" / "systemd" / "user"
    dotfiles.mkdir(parents=True)
    units = home / ".config" / "systemd" / "user"
    units.mkdir(parents=True)
    for name in NAMES:
        (dotfiles / f"dc-mcp-{name}.service").write_text(LIVE_UNIT.format(name=name))
        (units / f"dc-mcp-{name}.service").symlink_to(dotfiles / f"dc-mcp-{name}.service")
    data = home / ".local" / "share" / "mcp-auth-proxy"
    data.mkdir(parents=True)
    (data / "db").write_bytes(b"boltdb-pages")
    (data / "private_key.pem").write_text("key")
    state = home / ".local" / "state" / "dc-mcp"
    state.mkdir(parents=True)
    (state / "access.log").write_text("2026-11-08T10:00:00.000Z 200 POST /mcp 3ms client=openai-mcp rpc=tools/call tool=get_config\n")
    password = home / ".config" / "dc-mcp-auth.env"
    password.write_text(PASSWORD_LINE)
    password.chmod(0o640)
    return {"dotfiles": dotfiles, "units": units, "data": data, "state": state, "password": password}


def _write_documented_config() -> None:
    config_file().parent.mkdir(parents=True)
    config_file().write_text(_documented_config())


def test_init_adopts_the_live_layout_and_touches_none_of_its_state(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = _live_machine(Path(os.environ["HOME"]))
    watched = [live["data"] / "db", live["data"] / "private_key.pem", live["state"] / "access.log"]
    before = {path: _digest(path) for path in watched}
    old_targets = {name: _digest(live["dotfiles"] / f"dc-mcp-{name}.service") for name in NAMES}
    _write_documented_config()
    stand_in_for_the_network(monkeypatch)

    result = run_cli(capsys, "init", "--lang", "en")

    assert result.code == 0, result.err
    assert LIVE_VALUE not in result.out + result.err
    assert "password: kept" in result.out
    assert "units: dc-mcp-bridge.service, dc-mcp-shim.service, dc-mcp-tunnel.service (written)" in result.out
    for path in watched:
        assert _digest(path) == before[path], f"{path} was modified"
    assert live["password"].read_text() == PASSWORD_LINE
    assert stat.S_IMODE(live["password"].stat().st_mode) == 0o600
    for name in NAMES:
        unit = live["units"] / f"dc-mcp-{name}.service"
        assert not unit.is_symlink(), "the link into the .files checkout must be replaced"
        assert _digest(live["dotfiles"] / f"dc-mcp-{name}.service") == old_targets[name], "the .files checkout must not be written through"
        assert "Restart=always" in unit.read_text() and "StartLimitIntervalSec=0" in unit.read_text()
    assert not list(live["units"].glob("computer-chatgpt-*"))


def test_the_adopted_units_carry_the_live_ports_paths_and_tunnel(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = _live_machine(Path(os.environ["HOME"]))
    _write_documented_config()
    stand_in_for_the_network(monkeypatch)
    assert run_cli(capsys, "init", "--lang", "en").code == 0
    bridge = (live["units"] / "dc-mcp-bridge.service").read_text()
    shim = (live["units"] / "dc-mcp-shim.service").read_text()
    tunnel = (live["units"] / "dc-mcp-tunnel.service").read_text()
    assert "--listen 127.0.0.1:8766" in bridge and f"--data-path {live['data']}" in bridge
    assert "--external-url https://dc-mcp.mextner.com" in bridge and f"EnvironmentFile={live['password']}" in bridge
    assert "--listen-port 8767" in shim and "--upstream-port 8766" in shim and f"--log-file {live['state'] / 'access.log'}" in shim
    assert "After=dc-mcp-bridge.service" in shim and "After=dc-mcp-shim.service" in tunnel
    assert "--metrics 127.0.0.1:20241" in tunnel and "http://127.0.0.1:8767" in tunnel
    assert re.search(r"^ExecStart=.* dc-local$", tunnel, re.MULTILINE)


def test_init_on_the_live_machine_starts_stops_and_restarts_nothing(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _live_machine(Path(os.environ["HOME"]))
    _write_documented_config()
    stand_in_for_the_network(monkeypatch)
    assert run_cli(capsys, "init", "--lang", "en").code == 0
    assert [call for call in machine.calls() if not call.startswith("show ")] == ["daemon-reload"]  # state reads are not changes
