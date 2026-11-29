"""The forced-command key against a REAL sshd (the hermetic tests use a fake one): what the hub's key can and cannot do.

Opt-in (starts /usr/sbin/sshd as the current user on a scratch loopback port, with a scratch host key and authorized_keys, never
the host's own sshd or ~/.ssh): COMPUTER_INTEGRATION=1. The "member" is a scratch HOME behind a `computer` wrapper that sets that
HOME (sshd gives the session the account's real HOME, which nothing here may touch). Proves, with OpenSSH's own semantics:
  * the line `fleet add` prints (`command="...",restrict ssh-ed25519 ...`) lets the hub key start the member's Desktop Commander
    stdio server over strict host keys read from the member (ssh-keyscan + the fleet known_hosts);
  * the same key cannot run another command (the forced command runs instead), cannot get a pty and cannot open a remote forward;
  * a key that is not in authorized_keys is refused and classified `pending-auth`, EVEN WHEN the owner's own ssh configuration
    offers another key that the member does authorise (the session reads no ssh configuration: `-F /dev/null`);
  * a target the owner's configuration maps (alias -> address, port) is still reached, under the host key the fleet pinned.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Generator
from pathlib import Path

import pytest

from computerlib.cli import main
from computerlib.fleet import config as fleet_config
from computerlib.fleet import ssh
from computerlib.fleet.config import Member
from computerlib.fleet.session import PENDING_AUTH, MemberError, MemberSession
from tests.fakes import MINIMAL_PATH, fake_node, fake_npm, write_executable
from tests.fleet.world import STUB_MEMBER

SSHD = Path("/usr/sbin/sshd")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (os.environ.get("COMPUTER_INTEGRATION") == "1" and SSHD.exists()),
        reason="set COMPUTER_INTEGRATION=1 (and have /usr/sbin/sshd) to run the real-sshd proofs",
    ),
]


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture
def real_member(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[Member]:
    box = tmp_path / "sshd"
    box.mkdir()
    port = _free_port()
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(box / "host_key")], check=True)
    # The member machine: its own HOME with a real `computer mcp install` of this checkout in front of the stub Desktop Commander.
    member_home = tmp_path / "member-home"
    member_bin = tmp_path / "member-bin"
    member_home.mkdir()
    fake_node(member_bin, stub=STUB_MEMBER)
    fake_npm(member_bin)
    shim = write_executable(
        member_bin / "computer",
        f'#!/bin/sh\nHOME="{member_home}"; export HOME; PATH="{member_bin}:{MINIMAL_PATH}"; export PATH\n'
        f'exec "{sys.executable}" -m computerlib.cli "$@"\n',
    )
    installed = subprocess.run(
        [str(shim), "mcp", "install"],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": MINIMAL_PATH, "HOME": str(member_home)},
    )
    assert installed.returncode == 0, installed.stderr
    # The hub: its own key, and the line `fleet add` would print, in the scratch authorized_keys sshd reads.
    ssh.ensure_key("real-sshd-hub")
    member = Member(name="realsshd", ssh="realsshd", computer=str(shim))
    authorized = box / "authorized_keys"
    authorized.write_text(ssh.authorized_line(member, ssh.public_key()) + "\n")
    config = box / "sshd_config"
    config.write_text(
        f"Port {port}\nListenAddress 127.0.0.1\nHostKey {box / 'host_key'}\nPidFile {box / 'sshd.pid'}\n"
        f"AuthorizedKeysFile {authorized}\nPasswordAuthentication no\nKbdInteractiveAuthentication no\nUsePAM no\n"
        "StrictModes no\nLogLevel ERROR\nPermitUserEnvironment no\n"
    )
    # OpenSSH reads ~/.ssh/config of the account in the password database, not $HOME, so the scratch alias goes through -F.
    ssh_config = box / "ssh_config"
    ssh_config.write_text(f"Host realsshd\n  HostName 127.0.0.1\n  Port {port}\n")
    wrapper = write_executable(box / "wrap" / "ssh", f'#!/bin/sh\nexec /usr/bin/ssh -F "{ssh_config}" "$@"\n')
    monkeypatch.setenv("PATH", f"{wrapper.parent}:{os.environ['PATH']}")
    server = subprocess.Popen([str(SSHD), "-D", "-e", "-f", str(config)], stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                time.sleep(0.1)
        else:
            server.terminate()
            raise AssertionError(f"sshd did not start: {server.stderr.read().decode() if server.stderr else ''}")
        # Host keys the way `fleet add` gets them when the owner has none: scanned, shown as fingerprints, then pinned.
        route = ssh.route_of(member)
        scanned = ssh.scan_host_keys(route)
        assert scanned and "SHA256:" in ssh.fingerprints(scanned)[0]
        ssh.pin_host_keys(scanned)
        yield member
    finally:
        server.terminate()
        server.wait(10)
        shutil.rmtree(box, ignore_errors=True)


def test_the_hub_key_starts_the_members_desktop_commander_over_strict_host_keys(real_member: Member) -> None:
    session = MemberSession(real_member.name, ssh.session_argv(real_member))
    try:
        result = session.start("test", 20)
        assert result["serverInfo"] == {"name": "desktop-commander", "version": "0.3.2"}
        answer = session.request("tools/call", {"name": "whoami", "arguments": {}}, 20)
        assert "server_pid=" in str(answer)
    finally:
        session.close()


def test_the_hub_key_cannot_run_another_command_open_a_pty_or_forward_a_port(real_member: Member) -> None:
    base = ssh.session_argv(real_member)
    head = base[: base.index("--") + 2]  # everything up to and including the target
    other = subprocess.run([*head, "id"], input=b"", capture_output=True, timeout=30, check=False)
    assert b"uid=" not in other.stdout, "the forced command did not replace the requested command"
    pty = subprocess.run([*head[:1], "-tt", *head[2:], "id"], input=b"", capture_output=True, timeout=30, check=False)
    assert b"uid=" not in pty.stdout and b"PTY allocation request failed" in pty.stderr
    forward = subprocess.run(
        [*head[:1], "-o", "ExitOnForwardFailure=yes", "-R", "0:127.0.0.1:1", *head[1:], "id"],
        input=b"",
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert forward.returncode != 0 and b"uid=" not in forward.stdout


def test_a_key_that_is_not_authorised_is_refused_and_reported_as_pending(real_member: Member, tmp_path: Path) -> None:
    other = tmp_path / "other-key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(other)], check=True)
    argv = ssh.session_argv(real_member)
    argv[argv.index("-i") + 1] = str(other)
    session = MemberSession(real_member.name, argv)
    with pytest.raises(MemberError) as refused:
        session.start("test", 20)
    assert refused.value.state == PENDING_AUTH and "fleet install realsshd --yes" in refused.value.reason


def test_the_cli_status_probe_reaches_the_real_member(real_member: Member, capsys: pytest.CaptureFixture[str]) -> None:
    fleet_config.save(fleet_config.FleetConfig(members=(real_member,)))
    code = main(["chatgpt", "fleet", "status", "--json"])
    out = capsys.readouterr().out
    assert code == 0 and '"state": "online"' in out and '"dc_version": "0.3.2"' in out


def test_the_owners_authorised_key_from_the_owners_ssh_config_is_never_used_by_the_hub(
    real_member: Member, tmp_path: Path
) -> None:
    """The hub key is not in authorized_keys but the owner's key is, and the owner's `Host *` offers it. Reading the owner's
    configuration would log the hub in with that unrestricted key (no forced command) and report the member `online`."""
    box = tmp_path / "sshd"
    owner = tmp_path / "owner_key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(owner)], check=True)
    (box / "authorized_keys").write_text(owner.with_name("owner_key.pub").read_text())
    config = box / "ssh_config"
    config.write_text(config.read_text() + f"Host *\n  IdentityFile {owner}\n")
    # The owner's own ssh really does log in with it: the premise of the test, not a property of the hub.
    owner_argv = ssh.owner_argv(real_member, ["echo", "owner-in"], batch=True)
    owner_argv[1:1] = ["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null"]  # the owner never pinned this host
    owner_login = subprocess.run(owner_argv, capture_output=True, text=True, timeout=30, check=False)
    assert "owner-in" in owner_login.stdout, owner_login.stderr
    session = MemberSession(real_member.name, ssh.session_argv(real_member))
    try:
        with pytest.raises(MemberError) as refused:
            session.start("test", 20)
    finally:
        session.close()
    assert refused.value.state == PENDING_AUTH and "fleet install realsshd --yes" in refused.value.reason
