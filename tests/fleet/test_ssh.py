"""The hub key, the authorized_keys line and its idempotent merge, the ssh command lines and the strict host keys."""

from __future__ import annotations

import json
import shlex
import stat
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest
from agenttools_errors import AgentToolError

from computerlib.fleet import ssh
from computerlib.fleet.config import Member
from computerlib.fleet.session import PENDING_AUTH, MemberError, MemberSession
from tests.fleet.hub_harness import authorize
from tests.fleet.world import FakeMember, FleetWorld

PUBLIC = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPubPubPubPubPubPubPubPubPubPubPubPubPubPubPub hub@box"
MEMBER = Member(name="alpha", ssh="alpha.example", computer="/home/u/.local/bin/computer")


def test_the_forced_command_line_has_exactly_the_documented_shape() -> None:
    assert ssh.authorized_line(MEMBER, PUBLIC) == (
        'command="/home/u/.local/bin/computer mcp serve --local-only",restrict '
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPubPubPubPubPubPubPubPubPubPubPubPubPubPubPub hub@box"
    )
    plain = ssh.authorized_line(Member(name="b", ssh="b"), "ssh-ed25519 AAAA")
    assert plain == 'command="computer mcp serve --local-only",restrict ssh-ed25519 AAAA'


def test_merging_appends_once_and_leaves_other_keys_alone() -> None:
    line = ssh.authorized_line(MEMBER, PUBLIC)
    other = "ssh-rsa AAAAB3Other owner@laptop"
    merged, changed = ssh.merge_authorized_keys(f"# mine\n{other}\n", line)
    assert changed and merged == f"# mine\n{other}\n{line}\n"
    again, changed_again = ssh.merge_authorized_keys(merged, line)
    assert not changed_again and again == merged


def test_merging_into_an_empty_or_unterminated_file() -> None:
    line = ssh.authorized_line(MEMBER, PUBLIC)
    assert ssh.merge_authorized_keys("", line) == (f"{line}\n", True)
    assert ssh.merge_authorized_keys("ssh-rsa AAAAB3Other o@l", line)[0] == f"ssh-rsa AAAAB3Other o@l\n{line}\n"


def test_an_older_entry_of_the_same_key_is_replaced_not_duplicated() -> None:
    old = f'command="computer mcp serve --local-only",restrict {PUBLIC}'
    other = "ssh-rsa AAAAB3Other owner@laptop"
    merged, changed = ssh.merge_authorized_keys(f"{other}\n{old}\n{old}\n", ssh.authorized_line(MEMBER, PUBLIC))
    assert changed
    assert merged == f"{other}\n{ssh.authorized_line(MEMBER, PUBLIC)}\n"


def test_an_unrestricted_entry_of_the_hub_key_is_tightened() -> None:
    merged, changed = ssh.merge_authorized_keys(f"{PUBLIC}\n", ssh.authorized_line(MEMBER, PUBLIC))
    assert changed and "restrict" in merged and merged.count("AAAAC3NzaC1lZDI1NTE5AAAAIPub") == 1


def test_the_hub_key_is_made_private_once_and_only_the_public_half_is_readable_text(tmp_path: Path) -> None:
    assert ssh.ensure_key("hub@test") is True
    private = ssh.key_path()
    assert stat.S_IMODE(private.stat().st_mode) == 0o600
    assert stat.S_IMODE(private.parent.stat().st_mode) == 0o700
    before = private.read_bytes()
    assert ssh.ensure_key("hub@test") is False and private.read_bytes() == before
    public = ssh.public_key()
    assert public.startswith("ssh-ed25519 ") and public.endswith("hub@test")
    assert "PRIVATE" not in public
    assert (
        subprocess.run(["ssh-keygen", "-y", "-f", str(private)], capture_output=True, text=True, check=False).stdout.split()[1]
        == public.split()[1]
    )


def test_a_missing_public_half_is_derived_from_the_private_key_not_regenerated() -> None:
    ssh.ensure_key("hub@test")
    first = ssh.public_key().split()[1]
    ssh.public_key_path().unlink()
    assert ssh.ensure_key("hub@test") is False
    assert ssh.public_key().split()[1] == first


def test_a_loose_private_key_mode_is_corrected() -> None:
    ssh.ensure_key("hub@test")
    ssh.key_path().chmod(0o644)
    ssh.ensure_key("hub@test")
    assert stat.S_IMODE(ssh.key_path().stat().st_mode) == 0o600


def test_the_session_command_uses_only_the_hub_key_with_strict_host_keys() -> None:
    argv = ssh.session_argv(Member(name="a", ssh="a.example", user="ultra", computer="/x/computer"))
    options = {argv[i + 1].split("=")[0]: argv[i + 1].split("=", 1)[1] for i, word in enumerate(argv) if word == "-o"}
    assert options["BatchMode"] == "yes" and options["ConnectTimeout"] == "5" and options["ServerAliveInterval"] == "15"
    assert options["StrictHostKeyChecking"] == "yes" and options["IdentitiesOnly"] == "yes" and options["IdentityAgent"] == "none"
    assert options["UserKnownHostsFile"] == f'"{ssh.known_hosts_path()}"' and options["GlobalKnownHostsFile"] == "/dev/null"
    assert argv[argv.index("-i") + 1] == str(ssh.key_path())
    assert argv[argv.index("-l") + 1] == "ultra"
    assert argv[argv.index("--") + 1 :] == ["a.example", "/x/computer", "mcp", "serve", "--local-only"]


def test_the_owner_command_does_not_use_the_fleet_key() -> None:
    argv = ssh.owner_argv(Member(name="a", ssh="a.example"), ["true"])
    assert "-i" not in argv and "IdentitiesOnly=yes" not in argv
    assert ssh.owner_argv(Member(name="a", ssh="a.example"), ["true"], batch=True).count("BatchMode=yes") == 1


def test_host_keys_come_from_what_the_owner_already_trusts_and_are_pinned_once(world: FleetWorld) -> None:
    member = world.add_member("alpha")
    route = ssh.route_of(Member(name="alpha", ssh="alpha"))
    assert route.host == "alpha" and route.port == 22 and route.key_name == "alpha"
    assert not ssh.host_keys_known(route)
    found = ssh.owner_host_keys(route)
    assert len(found) == 1 and member.host_key_line.split()[1] in found[0]
    assert ssh.pin_host_keys(found) == 1 and ssh.pin_host_keys(found) == 0
    assert ssh.host_keys_known(route)
    assert stat.S_IMODE(ssh.known_hosts_path().stat().st_mode) == 0o600


def test_an_untrusted_host_is_scanned_and_its_fingerprint_shown_but_nothing_is_pinned(world: FleetWorld) -> None:
    world.add_member("newbie", trusted=False)
    route = ssh.route_of(Member(name="newbie", ssh="newbie"))
    assert ssh.owner_host_keys(route) == []
    scanned = ssh.scan_host_keys(route)
    assert len(scanned) == 1
    assert "SHA256:" in ssh.fingerprints(scanned)[0]
    assert not ssh.host_keys_known(route)


def _option_values(argv: list[str]) -> dict[str, str]:
    return {argv[i + 1].split("=")[0]: argv[i + 1].split("=", 1)[1] for i, word in enumerate(argv) if word == "-o"}


def test_the_session_never_reads_the_owners_ssh_config_but_keeps_what_it_resolved(world: FleetWorld) -> None:
    world.owner_config(
        "Host box\n  HostName alpha\n  HostKeyAlias alpha-key\n  Port 2222\n  User pi\n  ProxyJump bastion\n"
        "  LocalForward 8080 localhost:80\n"
        "Host *\n  IdentityFile ~/.ssh/id_owner\n"
    )
    argv = ssh.session_argv(Member(name="a", ssh="box", computer="/x/computer"))
    assert argv[argv.index("-F") + 1] == "/dev/null"
    options = _option_values(argv)
    assert options["HostName"] == "alpha" and options["HostKeyAlias"] == "alpha-key"
    assert argv[argv.index("-p") + 1] == "2222" and argv[argv.index("-l") + 1] == "pi" and "-J" not in argv
    assert options["ProxyCommand"] == f"{shlex.quote(ssh.ssh_binary())} -o BatchMode=yes -W '[%h]:%p' -- bastion"
    assert "id_owner" not in " ".join(argv) and "LocalForward" not in " ".join(argv)
    assert argv[argv.index("--") + 1 :] == ["box", "/x/computer", "mcp", "serve", "--local-only"]


def test_a_member_ssh_cannot_resolve_is_reached_by_its_literal_target_and_still_without_the_owners_config(
    world: FleetWorld,
) -> None:
    world.owner_config("Host *\n  IdentityFile ~/.ssh/id_owner\n")
    (world.root / "g_fails").write_text("")
    argv = ssh.session_argv(Member(name="a", ssh="a.example", user="ultra", computer="/x/computer"))
    assert argv[argv.index("-F") + 1] == "/dev/null"
    assert "HostName" not in _option_values(argv) and "-p" not in argv and "-J" not in argv
    assert argv[argv.index("-l") + 1] == "ultra"
    assert argv[argv.index("--") + 1 :] == ["a.example", "/x/computer", "mcp", "serve", "--local-only"]


def test_resolving_the_target_costs_one_ssh_dash_g_and_the_session_command_itself_does_not_connect(world: FleetWorld) -> None:
    ssh.session_argv(Member(name="a", ssh="a.example"))
    calls = [json.loads(line) for line in world.ssh_calls()]
    assert len(calls) == 1 and "-G" in calls[0]["argv"]


def test_an_owner_key_from_the_owners_ssh_config_does_not_get_the_hub_a_session(world: FleetWorld) -> None:
    """The hub key is NOT authorised but the owner's own key is, and the owner's `Host *` block offers it: with the owner's
    configuration read, ssh would log in with that unrestricted key and the member would look `online`."""
    member = world.add_member("alpha")
    ssh.ensure_key("hub")
    ssh.pin_host_keys([f"alpha {member.host_key_line}"])
    owner = world.owner_key()
    world.owner_config("Host *\n  IdentityFile ~/.ssh/id_owner\n")
    member.authorized_keys.parent.mkdir(parents=True)
    member.authorized_keys.write_text(f"{owner.with_name('id_owner.pub').read_text()}")
    session = MemberSession(
        "alpha", ssh.session_argv(Member(name="alpha", ssh="alpha", computer=str(member.bin_dir / "computer")))
    )
    try:
        with pytest.raises(MemberError) as refused:
            session.start("test", 20)
    finally:
        session.close()
    assert refused.value.state == PENDING_AUTH and "fleet install alpha" in refused.value.reason


def test_the_hub_key_is_found_by_its_key_blob_whatever_its_options_and_comments_never_count() -> None:
    older = f'command="computer mcp serve --local-only",restrict {PUBLIC}'
    other = "ssh-rsa AAAAB3Other owner@laptop"
    assert ssh.hub_key_lines(f"{other}\n{older}\n", PUBLIC) == [f"{older}\n"] and ssh.hub_key_lines(PUBLIC, PUBLIC) == [PUBLIC]
    assert ssh.hub_key_lines(f"{other}\n", PUBLIC) == [] and ssh.hub_key_lines("", PUBLIC) == []
    assert ssh.hub_key_lines(f"# {PUBLIC}\n", PUBLIC) == [], "a commented-out key authorises nothing"
    assert ssh.hub_key_lines(f"{other}\n", "not a key") == []


def test_dropping_the_hub_key_changes_only_its_lines_byte_for_byte() -> None:
    other = "ssh-rsa AAAAB3Other owner@laptop"
    mine = ssh.authorized_line(MEMBER, PUBLIC)
    assert ssh.drop_authorized_key(f"# keep\n{other}\n{mine}\n\n{other}2\n", PUBLIC) == f"# keep\n{other}\n\n{other}2\n"
    assert ssh.drop_authorized_key(f"{other}\r\n{mine}\r\n{other}2\r\n", PUBLIC) == f"{other}\r\n{other}2\r\n"
    assert ssh.drop_authorized_key(f"{other}\n{mine}", PUBLIC) == f"{other}\n", "a final line without a newline"
    assert ssh.drop_authorized_key(f"{mine}\n{mine}\n", PUBLIC) == "", "duplicates go together; the file may end up empty"


def test_dropping_a_key_that_is_not_there_returns_the_very_same_text() -> None:
    odd = f"# {PUBLIC}\r\nssh-rsa AAAAB3Other o@l"  # CRLF, a commented copy, no final newline
    assert ssh.drop_authorized_key(odd, PUBLIC) is odd
    assert ssh.drop_authorized_key("", PUBLIC) == ""


def test_text_after_the_marker_ignores_what_a_noisy_login_shell_printed_before_it() -> None:
    assert ssh.text_after_marker("motd line\nMARK\nkey1\nkey2\n", "MARK") == "key1\nkey2\n"
    assert ssh.text_after_marker("noise\r\nMARK\r\nkey\r\n", "MARK") == "key\r\n"
    assert ssh.text_after_marker("MARK\n", "MARK") == ""
    assert ssh.text_after_marker("xMARK\nkeys", "MARK") is None, "the marker is a whole line"
    assert ssh.text_after_marker("only noise\n", "MARK") is None


def _session(member: FakeMember, target: str) -> MemberSession:
    """A session to `member` reached as `target`, the hub key authorised and its host key pinned (as `fleet add` + `install`)."""
    ssh.ensure_key("hub")
    ssh.pin_host_keys([f"{member.name} {member.host_key_line}"])
    authorize(member, ssh.public_key())
    return MemberSession(member.name, ssh.session_argv(Member(name=member.name, ssh=target, computer="computer")))


def test_a_member_behind_a_jump_host_alias_is_reached_and_logs_in_with_the_hub_key_only(world: FleetWorld) -> None:
    """OpenSSH hands `-F /dev/null` to the `-J` hop, so an alias would not resolve there: the jump is a ProxyCommand, which is
    the owner's own access and reads the owner's configuration; the member hop still has only the hub key."""
    alpha = world.add_member("alpha")
    world.add_member("jumphost")
    world.owner_key()
    world.owner_config(
        "Host box\n  HostName alpha\n  ProxyJump bastion\nHost bastion\n  HostName jumphost\n"
        "Host *\n  IdentityFile ~/.ssh/id_owner\n"
    )
    session = _session(alpha, "box")
    try:
        session.start("test", 20)
    finally:
        session.close()
    hop = [json.loads(line)["argv"] for line in world.connections()][-1]
    assert "-J" not in hop and hop[hop.index("-F") + 1] == "/dev/null" and hop[hop.index("-i") + 1] == str(ssh.key_path())


def test_a_jump_host_that_does_not_resolve_makes_the_member_fail_to_start(world: FleetWorld) -> None:
    alpha = world.add_member("alpha")
    world.owner_config("Host box\n  HostName alpha\n  ProxyJump nowhere\n")
    session = _session(alpha, "box")
    try:
        with pytest.raises(MemberError) as refused:
            session.start("test", 20)
    finally:
        session.close()
    assert "nowhere" in refused.value.reason


def test_a_percent_in_the_host_is_escaped_for_ssh_which_expands_it() -> None:
    argv = ssh.session_argv(Member(name="a", ssh="fe80::1%eth0", computer="/x/computer"))
    assert _option_values(argv)["HostName"] == "fe80::1%%eth0"


def test_a_config_directory_with_spaces_still_pins_and_checks_host_keys(
    world: FleetWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "my config"))
    alpha = world.add_member("alpha")
    session = _session(alpha, "alpha")
    assert " " in str(ssh.known_hosts_path())
    try:
        session.start("test", 20)
    finally:
        session.close()


def test_the_resolution_of_a_target_never_reads_the_relays_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[int | None] = []
    real = subprocess.run

    def spy(
        argv: list[str], *, stdin: int | None = None, capture_output: bool, text: bool, check: bool, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        seen.append(stdin)
        return real(argv, stdin=stdin, capture_output=capture_output, text=text, check=check, timeout=timeout)

    monkeypatch.setattr(ssh.subprocess, "run", spy)
    ssh.session_argv(Member(name="a", ssh="a.example"))
    assert seen == [subprocess.DEVNULL]


def test_the_fleet_known_hosts_is_written_atomically_with_mode_600(monkeypatch: pytest.MonkeyPatch) -> None:
    modes: list[int | None] = []
    real = ssh.atomic_write

    def spy(path: Path, text: str, *, mode: int | None = None) -> None:
        modes.append(mode)
        real(path, text, mode=mode)

    monkeypatch.setattr(ssh, "atomic_write", spy)
    assert ssh.pin_host_keys(["alpha ssh-ed25519 AAAAkey"]) == 1
    assert modes == [0o600] and stat.S_IMODE(ssh.known_hosts_path().stat().st_mode) == 0o600


def test_member_text_loses_terminal_control_and_bidi_tricks() -> None:
    dirty = "ok\x1b]52;c;ZXZpbA==\x07\u202e\u200b\r\x00tail\ttab\nline2"
    assert ssh.plain(dirty) == "ok]52;c;ZXZpbA==tail tab\nline2"


def test_an_owner_script_failure_does_not_print_the_members_escape_sequences(monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = ssh.SshOutcome(1, "", "denied \x1b[2J\u202e!")

    def refused(
        member: Member, remote: Sequence[str], *, stdin: str | None = None, timeout: float = 600.0, batch: bool = False
    ) -> ssh.SshOutcome:
        return outcome

    monkeypatch.setattr(ssh, "run_owner", refused)
    with pytest.raises(AgentToolError) as failure:
        ssh.write_authorized_keys(MEMBER, "x\n")
    assert "\x1b" not in failure.value.why and "\u202e" not in failure.value.why and "denied" in failure.value.why


def test_an_entry_of_the_hub_key_keeps_the_restrictions_the_owner_added() -> None:
    mine = ssh.authorized_line(MEMBER, PUBLIC)
    tightened = f'from="100.64.0.0/10",command="old computer mcp serve --local-only",restrict,expiry-time="20300101" {PUBLIC}'
    merged, changed = ssh.merge_authorized_keys(f"{tightened}\n", mine)
    assert changed and merged.count("AAAAC3NzaC1lZDI1NTE5AAAAIPub") == 1
    assert 'from="100.64.0.0/10"' in merged and 'expiry-time="20300101"' in merged
    assert 'command="/home/u/.local/bin/computer mcp serve --local-only"' in merged and "old computer" not in merged
    assert ssh.merge_authorized_keys(merged, mine) == (merged, False), "the merged line is then stable"


def test_merging_keeps_crlf_and_ignores_a_commented_copy_of_the_key() -> None:
    mine = ssh.authorized_line(MEMBER, PUBLIC)
    other = "ssh-rsa AAAAB3Other owner@laptop"
    text = f"# {PUBLIC}\r\n{other}\r\n{PUBLIC}\r\n"
    merged, changed = ssh.merge_authorized_keys(text, mine)
    assert changed and merged == f"# {PUBLIC}\r\n{other}\r\n{mine}\r\n"
    assert ssh.merge_authorized_keys(f"# {PUBLIC}\n", mine)[0] == f"# {PUBLIC}\n{mine}\n", "a comment is not an entry"
    assert ssh.merge_authorized_keys(f"{other}\x0cx\n", mine)[0].startswith(f"{other}\x0cx\n"), "only \\n ends a line"


def test_the_line_of_a_rotated_hub_key_is_replaced_and_revoke_finds_it() -> None:
    old_public = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOldOldOldOldOldOldOldOldOldOldOldOldOldOld computer-fleet-hub@box"
    new_public = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINewNewNewNewNewNewNewNewNewNewNewNewNewNew computer-fleet-hub@box"
    stranger = (
        f'command="/x/computer mcp serve --local-only",restrict {old_public.replace("computer-fleet-hub@box", "someone@else")}'
    )
    old_line = ssh.authorized_line(MEMBER, old_public)
    other = "ssh-rsa AAAAB3Other owner@laptop"
    text = f"{other}\n{old_line}\n{stranger}\n"
    merged, changed = ssh.merge_authorized_keys(text, ssh.authorized_line(MEMBER, new_public))
    assert changed and "AAAAIOld" not in merged.split("\n")[1] and merged.count("AAAAIOld") == 1  # only the stranger's
    assert merged.count("AAAAINew") == 1
    assert stranger in merged and other in merged
    assert ssh.hub_key_lines(text, new_public) == [f"{old_line}\n"]
    assert ssh.drop_authorized_key(text, new_public) == f"{other}\n{stranger}\n"
    assert ssh.hub_key_lines(f"{other}\n", new_public) == []
