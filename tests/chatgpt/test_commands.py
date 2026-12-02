"""The commands as a user runs them: init, start, stop, end, status, doctor, logs and connect against a fake systemd and local servers."""

from __future__ import annotations

import json
import stat
from dataclasses import replace

import pytest

from computerlib.targets.chatgpt import lifecycle
from computerlib.targets.chatgpt.settings import config_file, load_settings, save_settings
from tests.chatgpt.cli_helpers import init_args, layout, run_cli, stand_in_for_the_network
from tests.chatgpt.conftest import FakeMachine
from tests.chatgpt.shim_harness import Running, jwt, running_shim

OPENAI_UA = "openai-mcp/1.0.0"


def test_init_shows_the_comparison_table_and_keeps_the_public_default(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand_in_for_the_network(monkeypatch)
    result = run_cli(capsys, *init_args())
    assert result.code == 0
    assert "needs a domain + Cloudflare" in result.out
    assert "Default: public" in result.out
    assert load_settings().mode == "public"


def test_init_in_russian_shows_the_russian_table(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand_in_for_the_network(monkeypatch)
    result = run_cli(capsys, "init", "--hostname", "dc.example.test", "--lang", "ru")
    assert "нужны домен и Cloudflare" in result.out


def test_init_never_prints_the_password_and_keeps_its_file_private(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand_in_for_the_network(monkeypatch)
    result = run_cli(capsys, *init_args())
    password_file = layout().password_file
    secret = password_file.read_text().split("=", 1)[1].strip()
    assert secret and secret not in result.out + result.err
    assert stat.S_IMODE(password_file.stat().st_mode) == 0o600


def test_init_twice_keeps_the_password_and_rewrites_no_unit(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand_in_for_the_network(monkeypatch)
    args = init_args()
    run_cli(capsys, *args)
    first = layout().password_file.read_text()
    second_run = run_cli(capsys, *args)
    assert layout().password_file.read_text() == first
    assert "kept" in second_run.out and "already installed" in second_run.out and "(unchanged)" in second_run.out


def test_init_installs_the_pinned_binary_and_desktop_commander(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand_in_for_the_network(monkeypatch)
    run_cli(capsys, *init_args())
    assert (layout().bin_dir / "mcp-auth-proxy").is_file()
    assert (layout().desktop_commander_dir / "node_modules" / ".bin" / "desktop-commander").exists()


def test_init_with_a_node_older_than_desktop_commander_needs_says_so_before_npm_runs(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand_in_for_the_network(monkeypatch)
    monkeypatch.setenv("FAKE_NODE_VERSION", "v22.11.0")
    result = run_cli(capsys, *init_args())
    assert result.code == 127
    assert "22.11.0" in result.err and "22.12.0" in result.err and "network" not in result.err
    assert not (layout().desktop_commander_dir / "node_modules").exists()


def test_init_without_a_hostname_explains_what_to_pass(capsys: pytest.CaptureFixture[str], machine: FakeMachine) -> None:
    result = run_cli(capsys, "init", "--lang", "en")
    assert result.code == 2
    assert "--hostname" in result.err
    assert not config_file().exists()


def test_the_tunnel_mode_is_refused_without_touching_the_saved_choice(capsys: pytest.CaptureFixture[str], machine: FakeMachine) -> None:
    result = run_cli(capsys, "init", "--hostname", "dc.example.test", "--mode", "tunnel", "--lang", "en")
    assert result.code == 2
    assert "not available" in result.err
    assert not config_file().exists()


def test_commands_before_init_point_at_init(capsys: pytest.CaptureFixture[str], machine: FakeMachine) -> None:
    result = run_cli(capsys, "start")
    assert result.code == 2
    assert "computer chatgpt init" in result.err


def _init(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, shim: Running | None = None) -> None:
    stand_in_for_the_network(monkeypatch)
    run_cli(capsys, *init_args())
    if shim is not None:
        save_settings(replace(load_settings(), shim_port=shim.port, proxy_port=shim.upstream_port))


def test_start_enables_and_starts_every_unit_and_waits_until_it_serves(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    with running_shim(tmp_path_factory.mktemp("shim")) as shim:
        _init(capsys, monkeypatch, shim)
        result = run_cli(capsys, "start")
    assert result.code == 0, result.err
    assert "serving" in result.out
    for name in ("computer-chatgpt-bridge.service", "computer-chatgpt-shim.service"):
        assert machine.unit_state(name, "active") == "active"
        assert machine.unit_state(name, "enabled") == "enabled"
    assert machine.unit_state("", "linger") == "" and (machine.state_dir / "linger").exists()


def test_start_reports_a_stack_that_never_serves(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init(capsys, monkeypatch)
    monkeypatch.setattr(lifecycle, "READY_TIMEOUT_SECONDS", 0.3)
    result = run_cli(capsys, "start")
    assert result.code == 3
    assert "did not start serving" in result.err


def test_stop_stops_the_units_but_leaves_them_enabled(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init(capsys, monkeypatch)
    run_cli(capsys, "start", "--no-wait")
    assert run_cli(capsys, "stop").code == 0
    assert machine.unit_state("computer-chatgpt-shim.service", "active") == "inactive"
    assert machine.unit_state("computer-chatgpt-shim.service", "enabled") == "enabled"


def test_end_disables_the_units_and_keeps_the_oauth_state_unless_asked(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init(capsys, monkeypatch)
    state = layout().data_dir
    state.mkdir(parents=True)
    (state / "db").write_text("clients")
    run_cli(capsys, "start", "--no-wait")
    assert run_cli(capsys, "end").code == 0
    assert machine.unit_state("computer-chatgpt-shim.service", "enabled") == "disabled"
    assert (state / "db").exists()
    assert run_cli(capsys, "end", "--revoke").code == 0
    assert not state.exists()


def test_status_is_unhealthy_with_exit_3_when_nothing_runs(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init(capsys, monkeypatch)
    result = run_cli(capsys, "status")
    assert result.code == 3
    assert "UNHEALTHY" in result.out


def test_status_json_is_healthy_and_counts_only_verified_chatgpt_tool_calls(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    with running_shim(tmp_path_factory.mktemp("shim")) as shim:
        _init(capsys, monkeypatch, shim)
        shim.upstream.routes["/mcp"] = (200, {}, b"{}")
        call = b'{"method":"tools/call","params":{"name":"get_config"}}'
        shim.request("POST", "/mcp", headers={"Authorization": f"Bearer {jwt('x')}", "User-Agent": OPENAI_UA}, body=call)
        shim.log_lines()
        shim_log = layout().access_log
        shim_log.parent.mkdir(parents=True, exist_ok=True)
        shim_log.write_text(
            "2026-11-08T10:00:00.000Z 200 POST /mcp 3ms client=openai-mcp rpc=tools/call tool=get_config outcome=ok\n"
            "2026-11-08T10:00:01.000Z 200 POST /mcp 3ms client=unverified rpc=tools/call tool=start_process outcome=ok\n"
            "2026-11-08T10:00:02.000Z 200 POST /mcp 3ms client=openai-mcp rpc=tools/call tool=nope outcome=error\n"
            "2026-11-08T10:00:03.000Z 200 POST /mcp 3ms client=openai-mcp rpc=tools/call tool=old_line_without_outcome\n"
        )
        run_cli(capsys, "start", "--no-wait")
        result = run_cli(capsys, "status", "--json")
    report = json.loads(result.out)
    assert result.code == 0, result.out
    assert report["healthy"] is True
    assert report["chatgpt_tool_calls"] == 1
    assert report["last_chatgpt_tool_call"] == "2026-11-08T10:00:00.000Z"
    assert report["mode"] == "public"


def test_doctor_names_what_is_wrong_and_how_to_fix_it_without_changing_anything(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init(capsys, monkeypatch)
    before = machine.calls()
    layout().password_file.chmod(0o644)
    result = run_cli(capsys, "doctor", "--local")
    assert result.code == 3
    assert "[FAIL] login password" in result.out and "chmod 600" in result.out
    assert "[FAIL] computer-chatgpt-bridge.service active" in result.out
    assert "run `computer chatgpt start`" in result.out
    assert [c for c in machine.calls()[len(before) :] if not c.startswith("show ")] == []


@pytest.mark.parametrize(
    ("version", "ok"), [("v22.12.0", True), ("v24.1.0", True), ("v22.11.0", False), ("v20.20.1", False), ("garbage", False)]
)
def test_doctor_reports_the_node_version_and_fails_below_the_minimum(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch, version: str, ok: bool
) -> None:
    _init(capsys, monkeypatch)
    monkeypatch.setenv("FAKE_NODE_VERSION", version)
    checks = json.loads(run_cli(capsys, "doctor", "--local", "--json").out)
    node = next(c for c in checks if c["name"] == "node available")
    assert node["ok"] is ok
    if version.startswith("v"):
        assert version in node["detail"]
    if not ok:
        assert "22.12.0" in node["fix"]


def test_doctor_json_lists_every_check(capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch) -> None:
    _init(capsys, monkeypatch)
    checks = json.loads(run_cli(capsys, "doctor", "--local", "--json").out)
    names = {c["name"] for c in checks}
    assert {"mcp-auth-proxy installed", "desktop-commander installed", "login password", "unit files current"} <= names
    assert next(c for c in checks if c["name"] == "unit files current")["ok"]


def test_doctor_passes_the_challenge_check_against_a_serving_shim(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    with running_shim(tmp_path_factory.mktemp("shim")) as shim:
        _init(capsys, monkeypatch, shim)
        shim.upstream.routes["/mcp"] = (401, {}, b"{}")
        run_cli(capsys, "start", "--no-wait")
        checks = json.loads(run_cli(capsys, "doctor", "--local", "--json").out)
    challenge = next(c for c in checks if c["name"] == "401 challenge through the shim")
    assert challenge["ok"], challenge


def test_logs_filters_by_tool_client_and_oauth_step(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init(capsys, monkeypatch)
    log = layout().access_log
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(
        "2026-11-08T10:00:00.000Z 201 POST /.idp/register 1ms client=unverified\n"
        "2026-11-08T10:00:01.000Z 200 POST /mcp 3ms client=openai-mcp rpc=tools/call tool=get_config\n"
        "2026-11-08T10:00:02.000Z 200 POST /mcp 3ms client=unverified rpc=tools/call tool=start_process\n"
        "garbage that is not a log line\n"
    )
    assert run_cli(capsys, "logs", "--tool", "get_config").out.count("\n") == 1
    assert "start_process" in run_cli(capsys, "logs", "--client", "unverified", "--tool", "start_process").out
    assert "/.idp/register" in run_cli(capsys, "logs", "--oauth").out
    assert run_cli(capsys, "logs", "-n", "1").out.strip().endswith("tool=start_process")


def test_logs_before_any_traffic_says_so_with_exit_5(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init(capsys, monkeypatch)
    result = run_cli(capsys, "logs")
    assert result.code == 5
    assert "no log yet" in result.out


def test_connect_prints_every_dialog_field_but_never_the_password(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    with running_shim(tmp_path_factory.mktemp("shim")) as shim:
        _init(capsys, monkeypatch, shim)
        monkeypatch.setenv("PATH", str(machine.bin_dir))  # no clipboard tool, no browser opener
        result = run_cli(capsys, "connect", "--no-wait")
    secret = layout().password_file.read_text().split("=", 1)[1].strip()
    assert result.code == 0, result.err
    for text in (
        "Add custom MCP server",
        "https://dc.example.test/mcp",
        "Authentication",
        "OAuth",
        "I understand and want to continue",
        "Create as a plugin",
    ):
        assert text in result.out
    assert str(layout().password_file) in result.out
    assert secret not in result.out + result.err


def test_connect_needs_a_running_stack(capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch) -> None:
    _init(capsys, monkeypatch)
    result = run_cli(capsys, "connect", "--no-wait", "--no-open", "--no-copy")
    assert result.code == 3
    assert "computer chatgpt start" in result.err


def test_init_that_rewrites_running_units_says_a_restart_applies_it(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rewriting a unit file does not restart a running unit and `start` leaves active units alone: without the hint the next
    `start` waits 45 s for the new port and fails."""
    stand_in_for_the_network(monkeypatch)
    run_cli(capsys, *init_args())
    run_cli(capsys, "start", "--no-wait")
    result = run_cli(capsys, *init_args())  # other free ports than the first run: the unit files change
    assert result.code == 0, result.err
    assert "computer chatgpt restart" in result.out


def test_the_restart_hint_names_only_the_units_that_changed(
    capsys: pytest.CaptureFixture[str], machine: FakeMachine, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand_in_for_the_network(monkeypatch)
    run_cli(capsys, *init_args())
    run_cli(capsys, "start", "--no-wait")
    settings = load_settings()
    result = run_cli(capsys, "init", "--hostname", "dc.example.test", "--lang", "en", "--shim-port", str(settings.shim_port + 1))
    hint = next(line for line in result.out.splitlines() if "running with the old unit files" in line)
    assert "computer-chatgpt-shim.service" in hint
    assert "computer-chatgpt-bridge.service" not in hint
