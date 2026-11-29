"""`computer chatgpt fleet add|remove|list|status|doctor` on a scratch HOME against fake members."""

from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
from collections.abc import Callable
from dataclasses import replace

import pytest
from agenttools_errors import AgentToolError, NetworkError

from computerlib import package_version
from computerlib.cli import main
from computerlib.fleet import config as fleet_config
from computerlib.fleet import install, ssh
from computerlib.fleet import status as fleet_status
from computerlib.targets.chatgpt.commands import fleet as fleet_command
from tests.fleet.hub_harness import authorize
from tests.fleet.world import FakeMember, FleetWorld


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str]:
    capsys.readouterr()
    code = main(["chatgpt", "fleet", *argv])
    return code, capsys.readouterr().out


def test_add_makes_the_key_pins_the_trusted_host_key_and_prints_only_the_public_key(
    world: FleetWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    world.add_member("alpha")
    code, out = run(capsys, "add", "alpha", "alpha", "--user", "ultra", "--computer", "/home/u/.local/bin/computer")
    assert code == 0
    private = ssh.key_path()
    assert stat.S_IMODE(private.stat().st_mode) == 0o600
    assert ssh.public_key() in out
    assert "PRIVATE KEY" not in out and private.read_text().splitlines()[1] not in out
    assert "pinned 1 key(s) your own ssh already trusts" in out
    assert f'command="/home/u/.local/bin/computer mcp serve --local-only",restrict {ssh.public_key()}' in out
    member = fleet_config.load().member("alpha")
    assert member is not None and member.user == "ultra" and member.computer == "/home/u/.local/bin/computer"
    assert ssh.host_keys_known(ssh.route_of(member))


def test_add_twice_updates_the_member_and_keeps_the_same_key(world: FleetWorld, capsys: pytest.CaptureFixture[str]) -> None:
    world.add_member("alpha")
    run(capsys, "add", "alpha", "alpha")
    first = ssh.public_key()
    code, out = run(capsys, "add", "alpha", "alpha", "--idle-seconds", "90")
    assert code == 0 and "exists at" in out and ssh.public_key() == first
    config = fleet_config.load()
    assert len(config.members) == 1 and config.members[0].idle_seconds == 90


def test_an_untrusted_host_key_is_shown_and_pinned_only_with_yes(world: FleetWorld, capsys: pytest.CaptureFixture[str]) -> None:
    world.add_member("newbie", trusted=False)
    code, out = run(capsys, "add", "newbie", "newbie")
    assert code == 0 and "NOT pinned" in out and "SHA256:" in out
    assert not ssh.host_keys_known(ssh.route_of(fleet_config.Member(name="newbie", ssh="newbie")))
    _, out = run(capsys, "add", "newbie", "newbie", "--yes")
    assert "pinned (--yes)" in out
    assert ssh.host_keys_known(ssh.route_of(fleet_config.Member(name="newbie", ssh="newbie")))


def test_a_member_that_cannot_be_named_safely_is_refused_before_anything_is_written(
    world: FleetWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["chatgpt", "fleet", "add", "local", "somewhere"])
    assert code == 2
    assert not fleet_config.config_path().exists() and not ssh.key_path().exists()


def test_status_reports_every_kind_of_member_and_exits_3_when_one_is_not_healthy(
    world: FleetWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    alpha = world.add_member("alpha")
    world.add_member("gone", mode="down")
    fresh = world.add_member("fresh")
    run(capsys, "add", "alpha", "alpha")
    run(capsys, "add", "gone", "gone")
    run(capsys, "add", "fresh", "fresh")
    run(capsys, "add", "parked", "parked-host", "--disabled", "--note", "unplugged")
    authorize(alpha, ssh.public_key())
    code, out = run(capsys, "status", "--json")
    report = {row["name"]: row for row in json.loads(out)["members"]}
    assert code == 3 and json.loads(out)["healthy"] is False
    assert report["alpha"]["state"] == "online" and report["alpha"]["latency_ms"] >= 0
    assert report["alpha"]["drift"] == [] and report["alpha"]["dc_version"] == "0.3.2"
    assert report["gone"]["state"] == "offline" and "timed out" in report["gone"]["reason"]
    assert report["fresh"]["state"] == "pending-auth" and "fleet install fresh" in report["fresh"]["reason"]
    assert report["parked"]["state"] == "disabled" and report["parked"]["reason"] == "unplugged"
    assert fresh.name == "fresh"


def test_status_text_lists_a_table_and_the_reasons(world: FleetWorld, capsys: pytest.CaptureFixture[str]) -> None:
    alpha = world.add_member("alpha")
    run(capsys, "add", "alpha", "alpha")
    authorize(alpha, ssh.public_key())
    code, out = run(capsys, "status")
    assert code == 0
    assert out.splitlines()[0].split()[:2] == ["name", "state"]
    assert "alpha" in out and "online" in out and "0.3.2" in out


def test_status_uses_a_fresh_probe_from_the_cache_and_refresh_probes_again(
    world: FleetWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    alpha = world.add_member("alpha")
    run(capsys, "add", "alpha", "alpha")
    authorize(alpha, ssh.public_key())
    run(capsys, "status")
    probes = len(world.connections())
    run(capsys, "status")
    assert len(world.connections()) == probes, "a probe under 30 s old must be served from the cache"
    run(capsys, "status", "--refresh")
    assert len(world.connections()) == probes + 1


def test_status_reports_version_drift_and_fails(world: FleetWorld, capsys: pytest.CaptureFixture[str]) -> None:
    old = world.add_member("old", dc_version="0.3.1")
    run(capsys, "add", "old", "old")
    authorize(old, ssh.public_key())
    code, out = run(capsys, "status")
    assert code == 3
    assert "DRIFT Desktop Commander 0.3.1 here, 0.3.2 pinned by the hub" in out
    assert "fleet install old --yes" in out


def test_status_names_what_write_pdf_cannot_do_instead_of_failing(world: FleetWorld, capsys: pytest.CaptureFixture[str]) -> None:
    alpha = world.add_member("alpha")
    run(capsys, "add", "alpha", "alpha")
    authorize(alpha, ssh.public_key())
    code, out = run(capsys, "status", "--json")
    row = json.loads(out)["members"][0]
    assert code == 0 and row["write_pdf"].startswith("unavailable: no Chrome")


def test_list_shows_members_without_touching_the_network(world: FleetWorld, capsys: pytest.CaptureFixture[str]) -> None:
    world.add_member("alpha")
    run(capsys, "add", "alpha", "alpha", "--user", "ultra")
    calls = len(world.ssh_calls())
    code, out = run(capsys, "list")
    assert code == 0 and "ultra@alpha" in out
    listed = json.loads(run(capsys, "list", "--json")[1])
    assert [m["name"] for m in listed["members"]] == ["alpha"]
    assert len(world.ssh_calls()) == calls


def test_remove_forgets_the_member_and_says_the_key_is_still_authorised(
    world: FleetWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    alpha = world.add_member("alpha")
    run(capsys, "add", "alpha", "alpha")
    authorize(alpha, ssh.public_key())
    code, out = run(capsys, "remove", "alpha")
    assert code == 0 and fleet_config.load().members == ()
    assert "still lists the hub key" in out
    assert alpha.authorized_keys.exists() and ssh.public_key().split()[1] in alpha.authorized_keys.read_text()


def test_remove_revoke_takes_only_the_hub_key_off_the_member(world: FleetWorld, capsys: pytest.CaptureFixture[str]) -> None:
    alpha = world.add_member("alpha")
    run(capsys, "add", "alpha", "alpha")
    authorize(alpha, ssh.public_key())
    other = "ssh-rsa AAAAB3Other owner@laptop"
    alpha.authorized_keys.write_text(alpha.authorized_keys.read_text() + other + "\n")
    code, out = run(capsys, "remove", "alpha", "--revoke")
    assert code == 0 and "re-run with --yes" in out and ssh.public_key().split()[1] in alpha.authorized_keys.read_text()
    code, out = run(capsys, "remove", "alpha", "--revoke", "--yes")
    assert code == 0 and "revoked" in out
    assert alpha.authorized_keys.read_text() == other + "\n"
    assert fleet_config.load().members == ()


def test_removing_an_unknown_member_names_the_known_ones(world: FleetWorld, capsys: pytest.CaptureFixture[str]) -> None:
    world.add_member("alpha")
    run(capsys, "add", "alpha", "alpha")
    assert main(["chatgpt", "fleet", "remove", "nope"]) == 2
    assert "alpha" in capsys.readouterr().err


def test_doctor_names_the_fix_for_every_problem_and_passes_when_there_is_none(
    world: FleetWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    alpha = world.add_member("alpha")
    world.add_member("fresh")
    run(capsys, "add", "alpha", "alpha")
    run(capsys, "add", "fresh", "fresh")
    authorize(alpha, ssh.public_key())
    ssh.key_path().chmod(0o644)
    code, out = run(capsys, "doctor", "--json")
    problems = json.loads(out)["problems"]
    texts = " | ".join(f"{p['what']} -> {p['fix']}" for p in problems)
    assert code == 3
    assert "readable by others" in texts and f"chmod 600 {ssh.key_path()}" in texts
    assert "fresh: pending-auth" in texts and "fleet install fresh --yes" in texts
    assert "alpha" not in "".join(p["what"] for p in problems)
    ssh.key_path().chmod(0o600)
    fleet_config.save(fleet_config.without_member(fleet_config.load(), "fresh"))
    code, out = run(capsys, "doctor")
    assert code == 0 and "fleet healthy" in out


def test_doctor_with_no_members_says_the_hub_serves_only_itself(world: FleetWorld, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run(capsys, "doctor")
    assert code == 3 and "no members" in out


def _engine_that_authorises(
    member: FakeMember, authorised: bool, suggested: int | None
) -> Callable[..., install.InstallReport | None]:
    """Stands in for the install engine (tested in test_install.py): it leaves the member as a finished install would."""

    def engine(
        chosen: fleet_config.Member, *, hub_version: str, yes: bool, say: Callable[[str], None]
    ) -> install.InstallReport | None:
        say(f"engine called for {chosen.name} at {hub_version}")
        if not yes:
            return None
        computer = str(member.bin_dir / "computer")
        if authorised:
            authorize(member, ssh.public_key(), computer)
        return install.InstallReport(
            computer_path=computer,
            computer_version=package_version(),
            actions=("did the work",),
            warnings=("write_pdf is unavailable here",),
            suggested_idle_seconds=suggested,
            authorized=authorised,
        )

    return engine


def test_install_without_yes_is_a_dry_run_that_shows_the_line_and_changes_nothing(
    world: FleetWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    alpha = world.add_member("alpha")
    run(capsys, "add", "alpha", "alpha")
    code, out = run(capsys, "install", "alpha")
    assert code == 0
    assert 'command="/' in out and f'{alpha.home}/.local/bin/computer mcp serve --local-only",restrict ssh-ed25519' in out
    assert ssh.public_key() in out
    assert "nothing was changed (dry run)" in out
    assert not alpha.authorized_keys.exists()
    assert fleet_config.load().member("alpha") == fleet_config.Member(name="alpha", ssh="alpha")


def test_install_records_the_absolute_computer_path_and_a_small_board_idle_time_then_verifies_over_the_hub_key(
    world: FleetWorld, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    alpha = world.add_member("alpha")
    run(capsys, "add", "alpha", "alpha")
    monkeypatch.setattr(install, "install_member", _engine_that_authorises(alpha, True, 90))
    code, out = run(capsys, "install", "alpha", "--yes")
    assert code == 0
    assert "did the work" in out and "warning: write_pdf is unavailable here" in out and "online" in out
    saved = fleet_config.load().member("alpha")
    assert saved is not None and saved.computer == str(alpha.bin_dir / "computer") and saved.idle_seconds == 90


def test_an_explicit_idle_time_beats_the_suggestion(
    world: FleetWorld, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    alpha = world.add_member("alpha")
    run(capsys, "add", "alpha", "alpha", "--idle-seconds", "300")
    monkeypatch.setattr(install, "install_member", _engine_that_authorises(alpha, True, 90))
    run(capsys, "install", "alpha", "--yes")
    saved = fleet_config.load().member("alpha")
    assert saved is not None and saved.idle_seconds == 300


def test_install_fails_with_the_reason_when_the_hub_key_still_cannot_start_the_member(
    world: FleetWorld, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    alpha = world.add_member("alpha")
    run(capsys, "add", "alpha", "alpha")
    monkeypatch.setattr(install, "install_member", _engine_that_authorises(alpha, False, None))
    code, out = run(capsys, "install", "alpha", "--yes")
    assert code == 3 and "pending-auth" in out and "not authorised" in out


def test_add_with_install_runs_the_install_after_saving(
    world: FleetWorld, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    alpha = world.add_member("alpha")
    monkeypatch.setattr(install, "install_member", _engine_that_authorises(alpha, True, None))
    code, out = run(capsys, "add", "alpha", "alpha", "--install", "--yes")
    assert code == 0 and "engine called for alpha" in out and "did the work" in out


# ---- remove --revoke: a safe read, the key found by its blob, a safe write ----------------------------

OTHER_KEY = "ssh-rsa AAAAB3Other owner@laptop"


def _authorised_alpha(world: FleetWorld, capsys: pytest.CaptureFixture[str]) -> FakeMember:
    alpha = world.add_member("alpha")
    run(capsys, "add", "alpha", "alpha")
    authorize(alpha, ssh.public_key())
    return alpha


def test_revoke_through_a_noisy_login_shell_writes_back_only_the_keys(
    world: FleetWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    alpha = _authorised_alpha(world, capsys)
    (alpha.path / "banner").write_text("Welcome to alpha\n")
    alpha.authorized_keys.write_text(alpha.authorized_keys.read_text() + OTHER_KEY + "\n")
    code, out = run(capsys, "remove", "alpha", "--revoke", "--yes")
    assert code == 0 and "hub key revoked on alpha" in out
    assert alpha.authorized_keys.read_text() == OTHER_KEY + "\n"
    assert "ssh-ed25519" in (alpha.home / ".ssh" / "authorized_keys.fleet-bak").read_text()


@pytest.mark.parametrize("content", [OTHER_KEY + "\n", OTHER_KEY, OTHER_KEY + "\r\n", "", None])
def test_revoking_a_key_that_is_not_there_writes_nothing_and_says_so(
    world: FleetWorld, capsys: pytest.CaptureFixture[str], content: str | None
) -> None:
    alpha = world.add_member("alpha")
    run(capsys, "add", "alpha", "alpha")
    if content is not None:
        alpha.authorized_keys.parent.mkdir(parents=True)
        alpha.authorized_keys.write_bytes(content.encode())
    code, out = run(capsys, "remove", "alpha", "--revoke", "--yes")
    assert code == 0 and "hub key was not authorised on alpha" in out and "revoked on" not in out
    assert fleet_config.load().members == ()
    if content is None:
        assert not (alpha.home / ".ssh").exists(), "a member without ~/.ssh must not get one"
    else:
        assert alpha.authorized_keys.read_bytes() == content.encode()
        assert not (alpha.home / ".ssh" / "authorized_keys.fleet-bak").exists()


def test_revoke_writes_mode_600_under_a_loose_umask_and_leaves_the_other_keys_byte_for_byte(
    world: FleetWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    alpha = _authorised_alpha(world, capsys)
    alpha.authorized_keys.write_bytes(alpha.authorized_keys.read_bytes() + b"# mine\r\n" + OTHER_KEY.encode())
    before = os.umask(0o002)
    try:
        code, _ = run(capsys, "remove", "alpha", "--revoke", "--yes")
    finally:
        os.umask(before)
    assert code == 0 and alpha.authorized_keys.read_bytes() == b"# mine\r\n" + OTHER_KEY.encode()
    assert stat.S_IMODE(alpha.authorized_keys.stat().st_mode) == 0o600


def test_revoke_derives_a_missing_public_key_from_the_private_one(world: FleetWorld, capsys: pytest.CaptureFixture[str]) -> None:
    alpha = _authorised_alpha(world, capsys)
    ssh.public_key_path().unlink()
    code, out = run(capsys, "remove", "alpha", "--revoke", "--yes")
    assert code == 0 and "hub key revoked on alpha" in out and "still lists the hub key" not in out
    assert alpha.authorized_keys.read_text() == ""


def test_revoke_without_any_hub_key_is_reported_not_skipped_and_the_member_is_still_removed(
    world: FleetWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    world.add_member("alpha")
    run(capsys, "add", "alpha", "alpha")
    ssh.key_path().unlink()
    ssh.public_key_path().unlink()
    capsys.readouterr()
    code = main(["chatgpt", "fleet", "remove", "alpha", "--revoke", "--yes"])
    captured = capsys.readouterr()
    assert code != 0 and "alpha" in captured.err and "is the hub's" in captured.err
    assert fleet_config.load().members == ()
    assert "removed from fleet.toml" in captured.out


def test_a_revoke_that_cannot_reach_the_member_still_removes_it_and_names_what_to_do(
    world: FleetWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    alpha = _authorised_alpha(world, capsys)
    alpha.set_mode("down")
    capsys.readouterr()
    code = main(["chatgpt", "fleet", "remove", "alpha", "--revoke", "--yes"])
    captured = capsys.readouterr()
    assert code != 0 and fleet_config.load().members == ()
    assert "removed from fleet.toml" in captured.out
    assert "timed out" in captured.err and "STILL authorised" in captured.err and "authorized_keys" in captured.err
    assert ssh.public_key().split()[1] in alpha.authorized_keys.read_text()


# ---- add on an existing member keeps what was not asked to change ----------------------------


def test_adding_an_existing_member_again_keeps_every_setting_it_was_not_given(
    world: FleetWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    world.add_member("alpha")
    world.add_member("newhost")
    run(capsys, "add", "alpha", "alpha", "--user", "ultra", "--note", "garage", "--max-output", "5000")
    installed = replace(
        fleet_config.load().member("alpha") or fleet_config.Member("alpha", "alpha"),
        computer="/home/u/.local/bin/computer",
        idle_seconds=90,
    )
    fleet_config.save(fleet_config.with_member(fleet_config.load(), installed))
    code, out = run(capsys, "add", "alpha", "newhost", "--yes")  # what the tool's own remediation messages say to run
    assert code == 0
    kept = fleet_config.load().member("alpha")
    assert kept == replace(installed, ssh="newhost")
    assert "ssh: 'alpha' -> 'newhost'" in out
    for fact in ("user='ultra'", "computer='/home/u/.local/bin/computer'", "idle_seconds=90", "note='garage'", "max_output=5000"):
        assert fact in out
    assert f'command="/home/u/.local/bin/computer mcp serve --local-only",restrict {ssh.public_key()}' in out


def test_only_the_flags_given_change_an_existing_member_and_empty_text_clears_it(
    world: FleetWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    world.add_member("alpha")
    run(capsys, "add", "alpha", "alpha", "--user", "ultra", "--note", "garage", "--idle-seconds", "90", "--disabled")
    run(capsys, "add", "alpha", "alpha", "--max-output", "7")
    member = fleet_config.load().member("alpha")
    assert member == fleet_config.Member("alpha", "alpha", "ultra", False, "computer", "garage", 90, 7)
    run(
        capsys,
        "add",
        "alpha",
        "alpha",
        "--enabled",
        "--user",
        "",
        "--note",
        "",
        "--computer",
        "/x/computer",
        "--idle-seconds",
        "0",
    )
    assert fleet_config.load().member("alpha") == fleet_config.Member("alpha", "alpha", "", True, "/x/computer", "", 0, 7)


def test_a_new_member_gets_the_defaults_and_both_enabled_flags_are_refused_together(
    world: FleetWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    world.add_member("alpha")
    run(capsys, "add", "alpha", "alpha")
    assert fleet_config.load().member("alpha") == fleet_config.Member("alpha", "alpha")
    with pytest.raises(SystemExit) as refused:
        main(["chatgpt", "fleet", "add", "alpha", "alpha", "--enabled", "--disabled"])
    assert refused.value.code == 2


# ---- host keys: --yes pins what the owner was shown ----------------------------


def _new_host_key(member: FakeMember) -> None:
    """The machine now offers another host key (a reinstall, or someone in the middle)."""
    for name in ("host_key", "host_key.pub"):
        (member.path / name).unlink()
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(member.path / "host_key")], check=True)


def test_yes_pins_only_after_the_fingerprints_were_shown_by_an_earlier_run(
    world: FleetWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    world.add_member("newbie", trusted=False)
    route = ssh.route_of(fleet_config.Member(name="newbie", ssh="newbie"))
    code, out = run(capsys, "add", "newbie", "newbie", "--yes")
    assert code == 0 and not ssh.host_keys_known(route)
    assert "NOT pinned" in out and "EARLIER run" in out and "SHA256:" in out
    code, out = run(capsys, "add", "newbie", "newbie", "--yes")  # the previous run showed these very fingerprints
    assert "pinned (--yes)" in out and ssh.host_keys_known(route)


def test_yes_refuses_a_host_key_that_is_not_the_one_that_was_shown(world: FleetWorld, capsys: pytest.CaptureFixture[str]) -> None:
    newbie = world.add_member("newbie", trusted=False)
    route = ssh.route_of(fleet_config.Member(name="newbie", ssh="newbie"))
    _, shown = run(capsys, "add", "newbie", "newbie")
    _new_host_key(newbie)
    code, out = run(capsys, "add", "newbie", "newbie", "--yes")
    assert code == 0 and not ssh.host_keys_known(route)
    assert "NOT pinned" in out and "EARLIER run" in out and "SHA256:" in out
    assert shown.split("SHA256:")[1].split()[0] not in out, "the new fingerprints are shown, not the old ones"
    _, out = run(capsys, "add", "newbie", "newbie", "--yes")  # the owner has now seen (and compared) the new ones
    assert "pinned (--yes)" in out and ssh.host_keys_known(route)


def test_a_shown_fingerprint_expires(
    world: FleetWorld, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add_member("newbie", trusted=False)
    run(capsys, "add", "newbie", "newbie")
    monkeypatch.setattr(ssh, "SCAN_CONFIRM_SECONDS", -1)  # the clock moved on
    run(capsys, "add", "newbie", "newbie")  # shows again, now with an already expired record
    _, out = run(capsys, "add", "newbie", "newbie", "--yes")
    assert "NOT pinned" in out and not ssh.host_keys_known(ssh.route_of(fleet_config.Member(name="newbie", ssh="newbie")))


def test_add_install_yes_is_refused_for_a_host_key_nobody_has_seen_and_nothing_is_installed(
    world: FleetWorld, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    newbie = world.add_member("newbie", trusted=False)
    monkeypatch.setattr(install, "install_member", _engine_that_authorises(newbie, True, None))
    capsys.readouterr()
    code = main(["chatgpt", "fleet", "add", "newbie", "newbie", "--install", "--yes"])
    captured = capsys.readouterr()
    assert code == 2 and "engine called" not in captured.out
    assert "host key" in captured.err and "fleet add newbie newbie" in captured.err
    assert not ssh.host_keys_known(ssh.route_of(fleet_config.Member(name="newbie", ssh="newbie")))
    assert not newbie.authorized_keys.exists()


def test_add_install_yes_goes_on_once_the_fingerprints_were_shown_or_the_owner_already_trusts_the_key(
    world: FleetWorld, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    newbie = world.add_member("newbie", trusted=False)
    known = world.add_member("known")
    monkeypatch.setattr(install, "install_member", _engine_that_authorises(newbie, True, None))
    run(capsys, "add", "newbie", "newbie")
    code, out = run(capsys, "add", "newbie", "newbie", "--install", "--yes")
    assert code == 0 and "engine called for newbie" in out
    monkeypatch.setattr(install, "install_member", _engine_that_authorises(known, True, None))
    code, out = run(capsys, "add", "known", "known", "--install", "--yes")
    assert code == 0 and "engine called for known" in out


def test_a_host_the_owner_accepts_during_the_install_is_pinned_so_the_check_over_the_hub_key_passes(
    world: FleetWorld, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    newbie = world.add_member("newbie", trusted=False)
    run(capsys, "add", "newbie", "newbie")
    engine = _engine_that_authorises(newbie, True, None)

    def owner_accepts_the_host_key(
        chosen: fleet_config.Member, *, hub_version: str, yes: bool, say: Callable[[str], None]
    ) -> install.InstallReport | None:
        world.owner_trusts(newbie)  # the owner answered "yes" to ssh's own prompt during the preflight
        return engine(chosen, hub_version=hub_version, yes=yes, say=say)

    monkeypatch.setattr(install, "install_member", owner_accepts_the_host_key)
    code, out = run(capsys, "install", "newbie", "--yes")
    assert code == 0 and "online" in out and "your own ssh accepted" in out


def test_an_install_that_leaves_the_host_key_unpinned_says_why_and_what_to_run(
    world: FleetWorld, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    newbie = world.add_member("newbie", trusted=False)
    run(capsys, "add", "newbie", "newbie")
    monkeypatch.setattr(install, "install_member", _engine_that_authorises(newbie, True, None))
    code, out = run(capsys, "install", "newbie", "--yes")
    assert code == 3 and "pending-auth" in out
    assert "no pinned host key" in out and "fleet add newbie newbie" in out


# ---- add --disabled never contacts the machine ----------------------------


def test_adding_a_disabled_member_does_not_scan_its_host_key(world: FleetWorld, capsys: pytest.CaptureFixture[str]) -> None:
    world.add_member("parked", trusted=False)
    code, out = run(capsys, "add", "parked", "parked", "--disabled", "--note", "unplugged")
    assert code == 0 and "never contacted" in out
    assert world.keyscan_calls() == [] and world.connections() == []
    assert fleet_config.load().member("parked") is not None


# ---- what a member says about itself cannot drive the owner's terminal ----------------------------


def test_text_from_a_member_is_stripped_of_control_characters_before_it_is_printed(capsys: pytest.CaptureFixture[str]) -> None:
    evil = "box\x1b]52;c;QUJD\x07\x1b[2J\x9b31m"
    status = fleet_status.MemberStatus(
        name="a",
        state="offline",
        reason=f"timed out {evil}",
        hostname=evil,
        os="Li\nnux",
        arch="x86\x00",
        write_pdf=f"unavailable: {evil}",
        drift=(f"computer {evil}",),
    )
    member = fleet_config.Member("a", "a")
    assert fleet_command.report_statuses([status], (member,), as_json=False) == 3
    out = capsys.readouterr().out
    assert not [char for char in out if char != "\n" and not char.isprintable()], repr(out)
    assert "box]52;c;QUJD" in out and "timed out" in out
    fleet_command.report_statuses([status], (member,), as_json=True)
    assert "\x1b" not in capsys.readouterr().out, "JSON escapes control characters itself"


def test_disabled_members_are_listed_but_do_not_fail_the_status(world: FleetWorld, capsys: pytest.CaptureFixture[str]) -> None:
    run(capsys, "add", "parked", "parked-host", "--disabled", "--note", "unplugged")
    code, out = run(capsys, "status", "--json")
    assert code == 0 and json.loads(out)["healthy"] is True
    assert json.loads(out)["members"][0]["state"] == "disabled"


def test_status_right_after_add_probes_the_member_again_instead_of_serving_the_cache(
    world: FleetWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    alpha = world.add_member("alpha")
    run(capsys, "add", "alpha", "alpha")
    authorize(alpha, ssh.public_key())
    run(capsys, "status")
    probes = len(world.connections())
    run(capsys, "add", "alpha", "alpha", "--note", "changed")
    run(capsys, "status")
    assert len(world.connections()) > probes, "`add` changed the member: what was probed before no longer describes it"


def test_a_cached_disabled_entry_is_never_served_for_an_enabled_member(
    world: FleetWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    alpha = world.add_member("alpha")
    run(capsys, "add", "alpha", "alpha", "--disabled")
    authorize(alpha, ssh.public_key())
    ssh.pin_host_keys([f"alpha {alpha.host_key_line}"])
    assert json.loads(run(capsys, "status", "--json")[1])["members"][0]["state"] == "disabled"
    config = fleet_config.load()
    member = config.member("alpha")
    assert member is not None
    fleet_config.save(fleet_config.with_member(config, replace(member, enabled=True)))  # not through `add`: the cache stays
    assert json.loads(run(capsys, "status", "--json")[1])["members"][0]["state"] == "online"


def test_revoke_also_removes_the_lines_of_an_earlier_hub_key_and_says_how_many(
    world: FleetWorld, capsys: pytest.CaptureFixture[str]
) -> None:
    alpha = world.add_member("alpha")
    run(capsys, "add", "alpha", "alpha")
    comment = ssh.public_key().split(maxsplit=2)[2]
    earlier = ssh.authorized_line(
        fleet_config.Member(name="alpha", ssh="alpha"),
        f"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOldHubOldHubOldHubOldHubOldHubOldHubOldHubOldHub {comment}",
    )
    other = "ssh-rsa AAAAB3Other owner@laptop"
    authorize(alpha, ssh.public_key())
    alpha.authorized_keys.write_text(f"{other}\n{earlier}\n{alpha.authorized_keys.read_text()}")
    code, out = run(capsys, "remove", "alpha", "--revoke", "--yes")
    assert code == 0 and "removed 2 line(s), 1 of them for an earlier hub key" in out
    assert alpha.authorized_keys.read_text() == other + "\n"


def test_a_failed_revoke_shows_no_terminal_control_from_the_member(
    world: FleetWorld, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add_member("alpha")
    run(capsys, "add", "alpha", "alpha")

    def refuse(member: fleet_config.Member) -> str:
        raise AgentToolError(what="reading authorized_keys failed", why="denied \x1b[2J\u202e!", fix="x")

    monkeypatch.setattr(ssh, "read_authorized_keys", refuse)
    with pytest.raises(NetworkError) as failure:
        fleet_command.run_remove(argparse.Namespace(name="alpha", revoke=True, yes=True))
    assert "denied" in failure.value.why and "\x1b" not in failure.value.why and "\u202e" not in failure.value.why
