from __future__ import annotations

from pathlib import Path

import pytest

from computerlib.targets.chatgpt.settings import Layout, Settings
from computerlib.targets.chatgpt.stack import Process, node_path, stack
from computerlib.targets.chatgpt.units import exec_quote, render_unit, unit_name

LAUNCHER = ("/opt/tools/computer",)


def _units(settings: Settings) -> dict[str, str]:
    layout = Layout.of(settings)
    return {unit_name(settings.unit_prefix, p.name): render_unit(p, settings.unit_prefix) for p in stack(settings, layout, LAUNCHER)}


def test_the_stack_without_a_tunnel_is_bridge_and_shim_only() -> None:
    assert list(_units(Settings(hostname="h.example.test"))) == ["computer-chatgpt-bridge.service", "computer-chatgpt-shim.service"]


def test_a_tunnel_name_adds_the_cloudflared_unit_last() -> None:
    units = _units(Settings(hostname="h.example.test", tunnel_name="dc-local"))
    assert list(units)[-1] == "computer-chatgpt-tunnel.service"
    assert "run --url http://127.0.0.1:8767 dc-local" in units["computer-chatgpt-tunnel.service"]


def test_every_unit_keeps_retrying_for_ever_and_starts_at_boot() -> None:
    for text in _units(Settings(hostname="h.example.test", tunnel_name="t")).values():
        assert "Restart=always" in text
        assert "StartLimitIntervalSec=0" in text
        assert "WantedBy=default.target" in text


def test_units_are_ordered_bridge_then_shim_then_tunnel() -> None:
    units = _units(Settings(hostname="h.example.test", tunnel_name="t", unit_prefix="x"))
    assert "After=" not in units["x-bridge.service"]
    assert "After=x-bridge.service" in units["x-shim.service"]
    assert "After=x-shim.service" in units["x-tunnel.service"]


def test_the_password_reaches_the_bridge_only_through_its_env_file() -> None:
    settings = Settings(hostname="h.example.test")
    bridge = _units(settings)["computer-chatgpt-bridge.service"]
    assert f"EnvironmentFile={Layout.of(settings).password_file}" in bridge
    assert "--password" not in bridge


def test_the_bridge_listens_on_loopback_and_serves_the_configured_public_url() -> None:
    bridge = _units(Settings(hostname="h.example.test", proxy_port=9100))["computer-chatgpt-bridge.service"]
    assert "--listen 127.0.0.1:9100" in bridge
    assert "--external-url https://h.example.test" in bridge


def test_arguments_with_spaces_and_systemd_specials_are_quoted_and_escaped() -> None:
    assert exec_quote("/plain/path-1.2") == "/plain/path-1.2"
    assert exec_quote("a b") == '"a b"'
    assert exec_quote("100%") == '"100%%"'
    assert exec_quote("$HOME") == '"$$HOME"'
    assert exec_quote('say "hi"') == '"say \\"hi\\""'
    assert exec_quote("") == '""'


def test_a_process_environment_is_rendered_quoted() -> None:
    text = render_unit(Process("p", "d", ("/bin/true",), env=(("PATH", "/a b:/c"),)), "x")
    assert 'Environment="PATH=/a b:/c"' in text


def test_a_percent_sign_in_the_password_path_is_escaped_for_systemd() -> None:
    """systemd expands %H, %h and friends in EnvironmentFile=: a literal path `/scratch/pct%H/auth.env` must be written `%%H`."""
    settings = Settings(hostname="h.example.test", password_file="/scratch/pct%H/auth.env")
    bridge = _units(settings)["computer-chatgpt-bridge.service"]
    assert "EnvironmentFile=/scratch/pct%%H/auth.env" in bridge
    assert "pct%H" not in bridge


def test_only_the_shim_is_memory_capped_because_it_buffers_unauthenticated_bodies() -> None:
    units = _units(Settings(hostname="h.example.test", tunnel_name="t"))
    assert "MemoryMax=1G" in units["computer-chatgpt-shim.service"]
    assert "MemoryMax" not in units["computer-chatgpt-bridge.service"]
    assert "MemoryMax" not in units["computer-chatgpt-tunnel.service"]


def test_the_bridge_path_keeps_the_users_local_bin_like_the_unit_it_replaces(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Desktop Commander's `start_process` children inherit this PATH; the unit this replaces had ~/.local/bin on it (uv, node tools)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    path = node_path().split(":")
    assert str(tmp_path / ".local" / "bin") in path
    assert path.index(str(tmp_path / ".local" / "bin")) < path.index("/usr/bin")
