"""One connector, two machines, through the real mcp-auth-proxy on scratch ports (#81).

Opt-in (real processes): COMPUTER_INTEGRATION=1 and COMPUTER_PROXY_BIN=<the pinned mcp-auth-proxy v2.10.2>; the second test also
needs COMPUTER_DC_TREE=<an installed Desktop Commander tree> and runs the REAL Desktop Commander on the hub and on the member.
`computer chatgpt run` starts the proxy, the shim and `computer mcp serve --terminal-only` (the hub); the member is a scratch HOME
reached through the fake ssh of tests/fleet/fake_ssh.py, whose `computer mcp serve --local-only` is this checkout's code. The
OAuth flow is the repo's own driver: register, log in with the generated password, exchange the code, then ChatGPT-shaped calls.
Proves: tools/list shows `machine` (enum local + member) on start_process and `list_machines`; a call with machine=<member> runs
THERE (a marker only that machine's environment has), the same call without `machine` runs on the hub; list_machines answers.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path

import pytest

from computerlib.fleet import config as fleet_config
from computerlib.fleet import ssh
from computerlib.jsonvalue import as_dict
from computerlib.pins import binary_pin
from computerlib.targets.chatgpt.install import sha256_file
from computerlib.targets.chatgpt.password import ensure_password, read_password
from computerlib.targets.chatgpt.settings import Layout, Settings, save_settings
from tests.chatgpt.cli_helpers import free_ports
from tests.chatgpt.oauth_driver import Driver
from tests.fakes import write_executable
from tests.fleet.hub_harness import authorize, install_stub_dc, pin_host_key
from tests.fleet.world import FakeMember, FleetWorld
from tests.mcp_session import items
from tests.real_dc import DC_TREE, real_dc_home

PROXY_BIN = os.environ.get("COMPUTER_PROXY_BIN", "")
INTEGRATION = os.environ.get("COMPUTER_INTEGRATION") == "1"
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (INTEGRATION and PROXY_BIN),
        reason="set COMPUTER_INTEGRATION=1 and COMPUTER_PROXY_BIN=<mcp-auth-proxy v2.10.2> to run the real-binary proofs",
    ),
]
# Where the real node is, read before the `world` fixture narrows PATH: the real Desktop Commander needs it.
NODE_DIR = str(Path(shutil.which("node") or "/nonexistent/node").parent)
real_dc = pytest.mark.skipif(not DC_TREE, reason="set COMPUTER_DC_TREE=<an installed Desktop Commander tree> for the real server")


@dataclass
class Fleet:
    port: int
    driver: Driver
    password: str

    def rpc(self, request_id: int, method: str, params: dict[str, object] | None = None) -> dict[str, object]:
        reply = self.driver.rpc({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}})
        assert reply.status == 200, reply.body
        return as_dict(reply.json())

    def call(self, request_id: int, tool: str, arguments: dict[str, object]) -> str:
        result = as_dict(self.rpc(request_id, "tools/call", {"name": tool, "arguments": arguments})["result"])
        return "\n".join(str(as_dict(item).get("text")) for item in items(result, "content"))


def _stop(process: subprocess.Popen[bytes]) -> None:
    process.terminate()
    try:
        process.wait(20)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _serving(port: int, process: subprocess.Popen[bytes], output: Path) -> None:
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        try:
            if Driver(port).request("POST", "/mcp", "{}").status == 401:
                return
        except OSError:
            pass
        time.sleep(0.3)
    _stop(process)
    raise AssertionError(f"the stack did not come up: {output.read_text(errors='replace')[-2000:]}")


def _computer_shim(directory: Path, marker: str, env: dict[str, str]) -> Path:
    """The member's `computer`: this checkout's CLI with its marker and `env` (its HOME, Desktop Commander's switches)."""
    exports = "".join(f'{name}="{value}"; export {name}; ' for name, value in env.items() if name != "PATH")
    return write_executable(
        directory / "computer", f'#!/bin/sh\n{exports}FLEET_MARKER={marker} exec "{sys.executable}" -m computerlib.cli "$@"\n'
    )


def _start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hub_marker: str, hub_env: dict[str, str]) -> Generator[Fleet]:
    pin = binary_pin("mcp-auth-proxy")
    assert pin is not None
    assert sha256_file(Path(PROXY_BIN)) == pin.sha256, "COMPUTER_PROXY_BIN is not the pinned mcp-auth-proxy build"
    shim_port, proxy_port = free_ports(2)
    settings = Settings(scheme="http", hostname=f"127.0.0.1:{shim_port}", shim_port=shim_port, proxy_port=proxy_port)
    save_settings(settings)
    layout = Layout.of(settings)
    layout.bin_dir.mkdir(parents=True)
    shutil.copy(PROXY_BIN, layout.bin_dir / "mcp-auth-proxy")
    ensure_password(layout.password_file)
    output = tmp_path / "run-output.log"
    with output.open("wb") as sink:
        process = subprocess.Popen(
            [sys.executable, "-m", "computerlib.cli", "chatgpt", "run"],
            stdout=sink,
            stderr=sink,
            env={**os.environ, **hub_env, "FLEET_MARKER": hub_marker},
        )
    try:
        _serving(shim_port, process, output)
        driver = Driver(shim_port)
        driver.authorize(read_password(layout.password_file))
        hello = {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "openai-mcp", "version": "1.0.0"}}
        driver.rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": hello})
        driver.rpc({"jsonrpc": "2.0", "method": "notifications/initialized"})
        yield Fleet(shim_port, driver, read_password(layout.password_file))
    finally:
        _stop(process)


def _assert_machine_routing(fleet: Fleet, member_marker: str, hub_marker: str) -> None:
    listed = as_dict(as_dict(fleet.rpc(2, "tools/list")["result"]))
    tools = {str(as_dict(tool)["name"]): as_dict(tool) for tool in items(listed, "tools")}
    start = as_dict(as_dict(tools["start_process"]["inputSchema"])["properties"])
    machine = as_dict(start["machine"])
    assert machine["enum"] == ["local", "alpha"] and machine["default"] == "local" and machine["type"] == "string"
    assert "list_machines" in tools and "read_file" not in tools
    echo: dict[str, object] = {"command": "echo MARK=$FLEET_MARKER", "timeout_ms": 5000}
    there = fleet.call(3, "start_process", {**echo, "machine": "alpha"})
    here = fleet.call(4, "start_process", echo)
    assert f"MARK={member_marker}" in there and f"MARK={hub_marker}" not in there
    assert f"MARK={hub_marker}" in here and f"MARK={member_marker}" not in here
    assert "[machine: alpha]" in there and "[machine: local]" in here
    machines = fleet.call(5, "list_machines", {})
    assert '"name": "alpha"' in machines and '"state": "online"' in machines and '"name": "local"' in machines
    unknown = fleet.call(6, "start_process", {**echo, "machine": "nowhere"})
    assert "unknown machine" in unknown and "local, alpha" in unknown and "MARK=" not in unknown


def test_one_connector_reaches_the_hub_and_a_member_through_the_real_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: FleetWorld
) -> None:
    install_stub_dc(tmp_path / "hubbin", monkeypatch, world.shims)
    member = world.add_member("alpha", marker="MEMBER-ALPHA")
    ssh.ensure_key("e2e-hub")
    pin_host_key(member)
    authorize(member, ssh.public_key())
    fleet_config.save(fleet_config.FleetConfig(members=(fleet_config.Member(name="alpha", ssh="alpha"),)))
    for fleet in _start(tmp_path, monkeypatch, "HUB-LOCAL", {}):
        _assert_machine_routing(fleet, "MEMBER-ALPHA", "HUB-LOCAL")


@real_dc
def test_the_real_desktop_commander_answers_on_the_hub_and_on_the_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: FleetWorld
) -> None:
    monkeypatch.setenv("PATH", f"{NODE_DIR}:{os.environ['PATH']}")
    hub = real_dc_home(tmp_path / "hub", {})
    member_dir = world.root / "members" / "alpha"
    member_dc = real_dc_home(member_dir, {})
    monkeypatch.setenv("HOME", hub.env["HOME"])
    monkeypatch.setenv("PATH", f"{world.shims}:{hub.env['PATH']}")
    world.owner_home = Path(hub.env["HOME"])
    # The member is laid out by hand (its HOME is a real-DC scratch HOME), the way FleetWorld.add_member lays out a stub one.
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(member_dir / "host_key")], check=True)
    _computer_shim(member_dir / "bin", "MEMBER-REAL", member_dc.env)
    member = FakeMember("alpha", member_dir)
    world.owner_trusts(member)
    ssh.ensure_key("e2e-hub")
    pin_host_key(member)
    authorize(member, ssh.public_key())
    fleet_config.save(fleet_config.FleetConfig(members=(fleet_config.Member(name="alpha", ssh="alpha"),)))
    for fleet in _start(tmp_path, monkeypatch, "HUB-REAL", {k: v for k, v in hub.env.items() if k != "PATH"}):
        _assert_machine_routing(fleet, "MEMBER-REAL", "HUB-REAL")
