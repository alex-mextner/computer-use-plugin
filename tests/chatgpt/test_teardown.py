"""`stop`, `end`, `end --revoke`, `uninstall`: access must really be off, and a command that could not do it must say so and fail.

Regression targets: systemctl failures were swallowed (exit 0, "stopped and disabled"), `--revoke` ignored every deletion error
(a symlinked data dir stayed intact and was reported revoked), and a password file that already existed with mode 0644 kept it.
"""

from __future__ import annotations

import json
import os
import stat
from dataclasses import replace
from pathlib import Path

import pytest
from agenttools_errors import AgentToolError

from computerlib.targets.chatgpt.password import ensure_password, read_password
from computerlib.targets.chatgpt.removal import remove_tree
from computerlib.targets.chatgpt.settings import Settings, load_settings, save_settings
from tests.chatgpt.cli_helpers import init_args, layout, run_cli, stand_in_for_the_network
from tests.chatgpt.conftest import FakeMachine

BRIDGE = "computer-chatgpt-bridge.service"
SHIM = "computer-chatgpt-shim.service"


def _running_stack(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> Path:
    stand_in_for_the_network(monkeypatch)
    run_cli(capsys, *init_args())
    data = layout().data_dir
    data.mkdir(parents=True)
    (data / "db").write_text("clients")
    assert run_cli(capsys, "start", "--no-wait").code == 0
    return data


@pytest.mark.parametrize("command", ["stop", "end", "uninstall"])
def test_a_failing_systemctl_is_a_failure_not_a_success(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    _running_stack(capsys, monkeypatch)
    monkeypatch.setenv("FAKE_SYSTEMD_FAIL", "stop,disable")
    result = run_cli(capsys, command)
    assert result.code == 1
    assert "still on" in result.err and SHIM in result.err and "Access denied" in result.err
    assert "stopped" not in result.out and "removed units" not in result.out
    assert machine.unit_state(SHIM, "active") == "active"


def test_a_failed_end_never_goes_on_to_revoke(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _running_stack(capsys, monkeypatch)
    monkeypatch.setenv("FAKE_SYSTEMD_FAIL", "disable")
    result = run_cli(capsys, "end", "--revoke")
    assert result.code == 1 and "revoked" not in result.out
    assert (data / "db").exists()


def test_an_unreachable_manager_is_not_mistaken_for_stopped_units(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _running_stack(capsys, monkeypatch)
    monkeypatch.setenv("FAKE_SYSTEMD_FAIL", "stop,disable,show")
    result = run_cli(capsys, "end")
    assert result.code == 1 and "unknown" in result.err


def test_units_that_are_already_off_make_a_failing_systemctl_harmless(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand_in_for_the_network(monkeypatch)
    run_cli(capsys, *init_args())
    monkeypatch.setenv("FAKE_SYSTEMD_FAIL", "stop,disable")
    # `show` still works and reports the never-started units as inactive and disabled, so nothing is left on
    assert run_cli(capsys, "end").code == 0


def test_revoke_deletes_the_oauth_state_and_the_client_table(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _running_stack(capsys, monkeypatch)
    clients = layout().clients_file
    clients.parent.mkdir(parents=True, exist_ok=True)
    clients.write_text("{}")
    result = run_cli(capsys, "end", "--revoke")
    assert result.code == 0 and "revoked" in result.out
    assert not data.exists() and not clients.exists()


def test_revoke_refuses_a_symlinked_data_dir_and_deletes_nothing(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _running_stack(capsys, monkeypatch)
    real = tmp_path / "elsewhere"
    data.rename(real)
    data.symlink_to(real)
    result = run_cli(capsys, "end", "--revoke")
    assert result.code == 1
    assert "symbolic link" in result.err and "revoked" not in result.out
    assert (real / "db").read_text() == "clients"
    assert data.is_symlink()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_revoke_that_cannot_delete_fails_with_the_permission_exit_code(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _running_stack(capsys, monkeypatch)
    data.chmod(0o500)  # entries cannot be unlinked
    try:
        result = run_cli(capsys, "end", "--revoke")
    finally:
        data.chmod(0o700)
    assert result.code == 8
    assert "could not remove" in result.err and "revoked" not in result.out
    assert (data / "db").exists()


def test_remove_tree_never_removes_home_root_or_a_parent_of_home(tmp_path: Path) -> None:
    home = Path(os.environ["HOME"])
    for unsafe in (home, home.parent, Path("/")):
        with pytest.raises(AgentToolError, match="refusing to remove"):
            remove_tree(unsafe)
    assert home.exists()


def test_remove_tree_reports_whether_anything_was_there(tmp_path: Path) -> None:
    (tmp_path / "d" / "sub").mkdir(parents=True)
    assert remove_tree(tmp_path / "d") is True
    assert remove_tree(tmp_path / "d") is False


def test_an_existing_world_readable_env_file_becomes_private_before_the_password_is_written(tmp_path: Path) -> None:
    path = tmp_path / "auth.env"
    path.write_text("OTHER=1\n")
    path.chmod(0o644)
    assert ensure_password(path) is True
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert read_password(path)


def test_purge_deletes_a_password_file_kept_outside_the_config_directory(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The cutover keeps the live password at its old path (`password_file` in config.toml); purge must not leave it behind."""
    stand_in_for_the_network(monkeypatch)
    external = Path(os.environ["HOME"]) / ".config" / "dc-mcp-auth.env"
    save_settings(Settings(password_file=str(external)))
    run_cli(capsys, *init_args())
    assert external.exists()
    result = run_cli(capsys, "uninstall", "--purge")
    assert result.code == 0, result.err
    assert not external.exists()
    assert f"deleted {external}" in result.out


def test_end_stops_a_tunnel_unit_that_the_config_no_longer_names(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`init --tunnel-name ""` drops the tunnel from the config, but its unit stays installed and `Wants=` the shim and bridge: at the next
    boot it would bring remote access back. Teardown follows the installed units."""
    stand_in_for_the_network(monkeypatch)
    run_cli(capsys, *init_args(tunnel_name="dc-local"))
    assert run_cli(capsys, "start", "--no-wait").code == 0
    tunnel = "computer-chatgpt-tunnel.service"
    assert machine.unit_state(tunnel, "active") == "active"
    run_cli(capsys, "init", "--tunnel-name", "")
    assert run_cli(capsys, "end").code == 0
    for name in (BRIDGE, SHIM, tunnel):
        assert machine.unit_state(name, "active") == "inactive", name
        assert machine.unit_state(name, "enabled") == "disabled", name


def test_stop_and_uninstall_follow_the_installed_units_too(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand_in_for_the_network(monkeypatch)
    run_cli(capsys, *init_args(tunnel_name="dc-local"))
    run_cli(capsys, "start", "--no-wait")
    run_cli(capsys, "init", "--tunnel-name", "")
    tunnel = "computer-chatgpt-tunnel.service"
    assert run_cli(capsys, "stop").code == 0
    assert machine.unit_state(tunnel, "active") == "inactive"
    assert run_cli(capsys, "uninstall").code == 0
    assert not list(layout().unit_dir.glob("computer-chatgpt-*.service"))
    assert machine.unit_state(tunnel, "enabled") == "disabled"


def test_teardown_of_a_machine_with_no_unit_installed_says_so_and_succeeds(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand_in_for_the_network(monkeypatch)
    run_cli(capsys, *init_args(), "--no-units")
    for command in ("stop", "end", "uninstall"):
        result = run_cli(capsys, command)
        assert result.code == 0, (command, result.err)
    assert [call for call in machine.calls() if call.startswith(("stop", "disable"))] == []


def test_init_without_a_tunnel_name_takes_down_the_tunnel_unit_it_no_longer_lists(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tunnel unit keeps the PC reachable from the internet and `Wants=` the shim and bridge at every boot: dropping the tunnel from
    the config must stop, disable and remove it, not leave it running behind a status that shows two healthy units."""
    stand_in_for_the_network(monkeypatch)
    run_cli(capsys, *init_args(tunnel_name="dc-local"))
    run_cli(capsys, "start", "--no-wait")
    tunnel = "computer-chatgpt-tunnel.service"
    assert machine.unit_state(tunnel, "active") == "active"
    result = run_cli(capsys, "init", "--tunnel-name", "")
    assert result.code == 0, result.err
    assert machine.unit_state(tunnel, "active") == "inactive"
    assert machine.unit_state(tunnel, "enabled") == "disabled"
    assert not (layout().unit_dir / tunnel).exists()
    assert tunnel in result.out
    assert machine.unit_state(BRIDGE, "active") == "active"


def test_doctor_flags_a_unit_of_the_stack_that_the_configuration_does_not_name(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand_in_for_the_network(monkeypatch)
    run_cli(capsys, *init_args())
    (layout().unit_dir / "computer-chatgpt-tunnel.service").write_text("[Service]\nExecStart=/bin/true\n")
    result = run_cli(capsys, "doctor", "--json")
    checks = {check["name"]: check for check in json.loads(result.out)}
    current = checks["unit files current"]
    assert not current["ok"]
    assert "computer-chatgpt-tunnel.service" in current["detail"]


def test_the_doctor_hint_for_a_silent_proxy_names_the_unit_that_runs_it(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand_in_for_the_network(monkeypatch)
    run_cli(capsys, *init_args())
    result = run_cli(capsys, "doctor", "--local", "--json")
    checks = {check["name"]: check for check in json.loads(result.out)}
    assert not checks["proxy answers"]["ok"]
    assert "computer-chatgpt-bridge.service" in checks["proxy answers"]["fix"]
    assert "computer-chatgpt-shim.service" in checks["shim answers"]["fix"]


@pytest.mark.parametrize("relative", [".local", ".local/share", ".config", ".local/bin"])
def test_a_directory_shared_with_other_tools_is_never_purged(relative: str) -> None:
    """`install_dir = "~/.local"` is a plausible config (the live binaries sit in ~/.local/bin): purging it deletes uv tools and node."""
    shared = Path(os.environ["HOME"]) / relative
    shared.mkdir(parents=True)
    (shared / "keep").write_text("x")
    with pytest.raises(AgentToolError, match="refusing to remove"):
        remove_tree(shared)
    assert (shared / "keep").exists()


def test_a_dedicated_directory_below_home_is_still_removed() -> None:
    own = Path(os.environ["HOME"]) / ".local" / "share" / "mcp-auth-proxy"
    own.mkdir(parents=True)
    assert remove_tree(own) is True


def test_a_changed_unit_prefix_does_not_orphan_the_old_units(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The units carry a marker: those of an earlier prefix (an internet-facing tunnel among them) are still this tool's to stop."""
    stand_in_for_the_network(monkeypatch)
    run_cli(capsys, *init_args(tunnel_name="dc-local"))
    run_cli(capsys, "start", "--no-wait")
    old_tunnel = "computer-chatgpt-tunnel.service"
    assert machine.unit_state(old_tunnel, "active") == "active"
    save_settings(replace(load_settings(), unit_prefix="other"))
    result = run_cli(capsys, "init")
    assert result.code == 0, result.err
    assert machine.unit_state(old_tunnel, "active") == "inactive"
    assert not list(layout().unit_dir.glob("computer-chatgpt-*.service"))
    assert (layout().unit_dir / "other-bridge.service").exists()
    assert "other-tunnel.service" in result.out
