"""`fleet install`: preflight, plan and the install itself against fake members (a HOME and a bin directory each, reached
through the fake ssh). Downloads are real `curl file://` fetches of small fixture tarballs whose sha256 the pin table carries, so
the verification is the real `sha256sum -c`; uv is a fake that records its argv and lays down a `computer` of the asked version.
"""

from __future__ import annotations

import hashlib
import os
import platform
import subprocess
import sys
import tarfile
from dataclasses import replace
from pathlib import Path

import pytest
from agenttools_errors import AgentToolError

from computerlib import pins
from computerlib.fleet import install, ssh
from computerlib.fleet.config import Member
from tests.fakes import fake_node, fake_npm, write_executable
from tests.fleet.world import STUB_MEMBER, FakeMember, FleetWorld

HUB_VERSION = "0.9.0"
FAKE_NODE_VERSION = "v99.0.0"
FAKE_UV_VERSION = "9.9.9"


def fake_uv(real_computer: Path) -> str:
    """A `uv` that logs argv to ~/uv.log and, for `tool install <spec>@v<ver>`, writes ~/.local/bin/computer reporting <ver>.
    `~/mcp-install.sh`, when present, is what that computer runs for `mcp install` instead of the real one."""
    return f'''#!{sys.executable}
import os, stat, sys
from pathlib import Path
home = Path(os.environ["HOME"])
with (home / "uv.log").open("a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["tool", "install"]:
    version = sys.argv[-1].rsplit("@v", 1)[1]
    target = home / ".local" / "bin" / "computer"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        "#!/bin/sh\\n"
        'if [ "$1" = --version ]; then echo "computer ' + version + '"; exit 0; fi\\n'
        'if [ "$1 $2" = "mcp install" ] && [ -f "$HOME/mcp-install.sh" ]; then exec sh "$HOME/mcp-install.sh"; fi\\n'
        'exec "{real_computer}" "$@"\\n'
    )
    target.chmod(target.stat().st_mode | stat.S_IXUSR)
'''


def tarball(path: Path, top: str, build: Path) -> str:
    """Pack `build` as `<top>/...` into `path`; its sha256."""
    with tarfile.open(path, "w:gz") as archive:
        archive.add(build, arcname=top)
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Kit:
    def __init__(self, world: FleetWorld, member: FakeMember, tmp: Path) -> None:
        self.world = world
        self.fake = member
        self.tmp = tmp
        self.real_computer = member.bin_dir / "computer"
        write_executable(member.bin_dir / "uv", fake_uv(self.real_computer))
        # `uv tool install` is faked, so git is only asked about: a member that has it must not depend on the host's /usr/bin.
        write_executable(member.bin_dir / "git", "#!/bin/sh\nexit 0\n")
        ssh.ensure_key("hub")
        self.public = ssh.public_key()
        self.member = Member(name=member.name, ssh=member.name)

    @property
    def home(self) -> Path:
        return self.fake.home

    @property
    def uv_log(self) -> list[str]:
        log = self.home / "uv.log"
        return log.read_text().splitlines() if log.exists() else []

    @property
    def computer_path(self) -> str:
        return str(self.home / ".local" / "bin" / "computer")

    def line(self) -> str:
        return ssh.authorized_line(replace(self.member, computer=self.computer_path), self.public)

    def install(self, yes: bool = True) -> tuple[install.InstallReport | None, list[str]]:
        said: list[str] = []
        return install.install_member(self.member, hub_version=HUB_VERSION, yes=yes, say=said.append), said

    def pin_archives(self, monkeypatch: pytest.MonkeyPatch, *, uv_sha: str | None = None, node_sha: str | None = None) -> None:
        """Pin fixture tarballs of a fake uv and a fake node for this CPU (a wrong sha256 may be given)."""
        uv_build = self.tmp / "uv-build"
        write_executable(uv_build / "uv", fake_uv(self.real_computer))
        write_executable(uv_build / "uvx", "#!/bin/sh\n")
        uv_file = self.tmp / "uv.tar.gz"
        uv_real = tarball(uv_file, f"uv-{platform.machine()}-unknown-linux-gnu", uv_build)
        node_build = self.tmp / "node-build"
        fake_node(
            node_build / "bin",
            "--version=0.3.2",
            stub=STUB_MEMBER,
            version="24.9.9",
            exec_path=self.home / ".local" / "opt" / f"node-{FAKE_NODE_VERSION}" / "bin" / "node",
        )
        fake_npm(node_build / "bin")
        node_file = self.tmp / "node.tar.gz"
        node_real = tarball(node_file, f"node-{FAKE_NODE_VERSION}-linux-x64", node_build)
        machine = platform.machine()
        monkeypatch.setattr(
            pins,
            "ARCHIVE_PINS",
            (
                pins.ArchivePin("uv", FAKE_UV_VERSION, machine, uv_sha or uv_real, uv_file.as_uri()),
                pins.ArchivePin("node", FAKE_NODE_VERSION, machine, node_sha or node_real, node_file.as_uri()),
            ),
        )

    def authorized_lines(self) -> list[str]:
        path = self.fake.authorized_keys
        return path.read_text().splitlines() if path.exists() else []


@pytest.fixture
def kit(world: FleetWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Kit:
    monkeypatch.setattr(pins, "ARCHIVE_PINS", ())  # a test that needs a download says so with pin_archives
    return Kit(world, world.add_member("odroid"), tmp_path / "fixtures")


def tweak_preflight(monkeypatch: pytest.MonkeyPatch, **changes: object) -> None:
    """The real preflight, with some facts replaced (what a host cannot be made to have: no git, little memory)."""
    real = install.preflight

    def patched(member: Member) -> install.Preflight:
        return replace(real(member), **changes)

    monkeypatch.setattr(install, "preflight", patched)


def test_preflight_reads_the_member(kit: Kit) -> None:
    pre = install.preflight(kit.member)
    assert (pre.os_name, pre.arch) == ("Linux", platform.machine())
    assert pre.git and pre.curl_or_wget
    assert pre.node == "24.0.0" and pre.node_path == str(kit.fake.bin_dir / "node")
    assert pre.uv == str(kit.fake.bin_dir / "uv")
    assert pre.computer_path == str(kit.fake.bin_dir / "computer") and pre.computer_version
    assert pre.dc_installed
    assert pre.mem_total_mb > 0 and pre.home == str(kit.home)


def test_plan_shows_the_exact_authorized_line_and_changes_nothing(kit: Kit) -> None:
    report, said = kit.install(yes=False)
    assert report is None
    assert kit.line() in said
    assert any(f"uv tool install --force 'hyper-computer @ git+{install.REPOSITORY}@v{HUB_VERSION}'" in line for line in said)
    assert not kit.fake.authorized_keys.exists() and not (kit.home / ".ssh").exists()
    assert not (kit.home / ".local" / "bin").exists() and kit.uv_log == []


def test_plan_is_pure_over_the_preflight(kit: Kit) -> None:
    pre = install.preflight(kit.member)
    calls = len(kit.world.ssh_calls())
    lines = install.plan(kit.member, pre, HUB_VERSION, kit.public)
    assert kit.line() in lines
    assert len(kit.world.ssh_calls()) == calls


def test_install_authorises_installs_and_reports(kit: Kit) -> None:
    report, _ = kit.install()
    assert report is not None
    assert report.computer_path == kit.computer_path and report.computer_version == HUB_VERSION
    assert report.authorized and report.changed
    assert kit.authorized_lines() == [kit.line()]
    assert [line for line in kit.uv_log if line.startswith("tool install")] == [
        f"tool install --force hyper-computer @ git+{install.REPOSITORY}@v{HUB_VERSION}"
    ]
    assert (kit.home / ".ssh").stat().st_mode & 0o777 == 0o700
    assert kit.fake.authorized_keys.stat().st_mode & 0o777 == 0o600


def test_second_install_changes_nothing(kit: Kit) -> None:
    kit.install()
    keys = kit.fake.authorized_keys.read_text()
    uv_calls = kit.uv_log
    report, _ = kit.install()
    assert report is not None
    assert not report.changed and not report.authorized
    assert any("nothing to change" in action for action in report.actions)
    assert kit.uv_log == uv_calls
    assert kit.fake.authorized_keys.read_text() == keys
    assert report.computer_path == kit.computer_path


def test_the_installed_member_runs_the_forced_command_for_the_hub_key(kit: Kit) -> None:
    kit.install()
    assert kit.authorized_lines()[0].startswith(f'command="{kit.computer_path} mcp serve --local-only",restrict ssh-ed25519 ')


def test_merge_keeps_other_keys_and_replaces_an_older_entry_of_the_hub_key(kit: Kit) -> None:
    other = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOtherKeyOtherKeyOtherKeyOtherKeyOtherKeyOtherK alice@laptop"
    old = ssh.authorized_line(replace(kit.member, computer="computer"), kit.public)
    kit.fake.authorized_keys.parent.mkdir(parents=True)
    before = f"# mine\n{other}\n{old}\n"
    kit.fake.authorized_keys.write_text(before)
    report, _ = kit.install()
    assert report is not None and report.authorized
    assert kit.authorized_lines() == ["# mine", other, kit.line()]
    assert (kit.home / ".ssh" / "authorized_keys.fleet-bak").read_text() == before


def test_authorized_keys_symlink_is_written_through(kit: Kit) -> None:
    target = kit.home / "dotfiles" / "authorized_keys"
    target.parent.mkdir()
    target.write_text("")
    kit.fake.authorized_keys.parent.mkdir()
    kit.fake.authorized_keys.symlink_to(target)
    kit.install()
    assert kit.fake.authorized_keys.is_symlink()
    assert target.read_text().splitlines() == [kit.line()]


def test_missing_node_is_installed_from_the_pinned_tarball(kit: Kit, monkeypatch: pytest.MonkeyPatch) -> None:
    kit.pin_archives(monkeypatch)
    (kit.fake.bin_dir / "node").unlink()
    (kit.fake.bin_dir / "npm").unlink()
    report, _ = kit.install()
    assert report is not None
    final = kit.home / ".local" / "opt" / f"node-{FAKE_NODE_VERSION}"
    assert (final / "bin" / "node").is_file()
    assert (kit.home / ".local" / "opt" / "node").resolve() == final.resolve()
    assert any("installed node" in action and FAKE_NODE_VERSION in action for action in report.actions)
    assert not list((kit.home / ".local" / "opt").glob(".dl.*"))


def test_node_older_than_desktop_commander_needs_is_replaced(kit: Kit, monkeypatch: pytest.MonkeyPatch) -> None:
    kit.pin_archives(monkeypatch)
    fake_node(kit.fake.bin_dir, "--version=0.3.2", stub=STUB_MEMBER, version="20.19.2")
    report, _ = kit.install()
    assert report is not None
    assert (kit.home / ".local" / "opt" / "node").is_symlink()
    assert any("installed node" in action for action in report.actions)


def test_node_that_satisfies_is_reused_without_any_download(kit: Kit) -> None:
    report, said = kit.install()  # the pin table is empty: a download would be refused
    assert report is not None
    assert any("node 24.0.0" in action and "reused" in action for action in report.actions)
    assert not (kit.home / ".local" / "opt").exists()
    assert not any("downloading" in line for line in said)


def test_missing_uv_is_installed_from_the_pinned_tarball(kit: Kit, monkeypatch: pytest.MonkeyPatch) -> None:
    kit.pin_archives(monkeypatch)
    (kit.fake.bin_dir / "uv").unlink()
    report, _ = kit.install()
    assert report is not None
    assert (kit.home / ".local" / "bin" / "uv").is_file() and (kit.home / ".local" / "bin" / "uvx").is_file()
    assert any(f"installed uv {FAKE_UV_VERSION}" in action for action in report.actions)
    assert report.computer_version == HUB_VERSION  # the installed uv ran the tool install


@pytest.mark.parametrize("which", ["uv", "node"])
def test_wrong_sha256_aborts_before_anything_is_installed(kit: Kit, monkeypatch: pytest.MonkeyPatch, which: str) -> None:
    wrong = "0" * 64
    kit.pin_archives(monkeypatch, uv_sha=wrong if which == "uv" else None, node_sha=wrong if which == "node" else None)
    (kit.fake.bin_dir / ("uv" if which == "uv" else "node")).unlink()
    with pytest.raises(AgentToolError) as failure:
        kit.install()
    assert "odroid" in failure.value.what and which in failure.value.what
    assert "FAILED" in failure.value.why
    assert not (kit.home / ".local" / "bin").exists()
    assert not list((kit.home / ".local" / "opt").glob("node*")) if (kit.home / ".local" / "opt").exists() else True
    assert not kit.fake.authorized_keys.exists()


def test_version_mismatch_runs_the_uv_tool_install_and_a_match_skips_it(kit: Kit) -> None:
    kit.install()
    assert len([line for line in kit.uv_log if line.startswith("tool install")]) == 1
    kit.install()
    assert len([line for line in kit.uv_log if line.startswith("tool install")]) == 1
    newer = install.install_member(kit.member, hub_version="0.9.1", yes=True, say=lambda _line: None)
    assert newer is not None and newer.computer_version == "0.9.1"
    assert kit.uv_log[-1].endswith(f"git+{install.REPOSITORY}@v0.9.1")


def test_another_computer_on_path_is_reported_and_the_pinned_one_made(kit: Kit) -> None:
    report, _ = kit.install()
    assert report is not None
    assert any("another computer" in action and str(kit.fake.bin_dir / "computer") in action for action in report.actions)
    assert report.computer_path == kit.computer_path != str(kit.fake.bin_dir / "computer")


def test_desktop_commander_warnings_are_warnings_not_errors(kit: Kit) -> None:
    kit.home.joinpath("mcp-install.sh").write_text(
        'echo "installed desktop-commander 0.3.2"\necho "warning: write_pdf is unavailable: no Chrome for linux arm64"\n'
    )
    report, _ = kit.install()
    assert report is not None
    assert "write_pdf is unavailable: no Chrome for linux arm64" in report.warnings
    assert report.authorized  # the hub key is still authorised: shell, file and search tools work


def test_low_memory_warns_and_retries_the_install_once_with_a_small_heap(kit: Kit, monkeypatch: pytest.MonkeyPatch) -> None:
    kit.home.joinpath("mcp-install.sh").write_text(
        'if [ -z "$NODE_OPTIONS" ]; then echo "Killed" >&2; exit 137; fi\necho "installed with $NODE_OPTIONS"\n'
    )
    tweak_preflight(monkeypatch, mem_available_mb=300, mem_total_mb=1024)
    report, said = kit.install()
    assert report is not None
    assert any("OOM" in warning and "300 MB" in warning for warning in report.warnings)
    assert any("retrying once" in line for line in said)
    assert report.suggested_idle_seconds == 90


def test_enough_memory_suggests_no_idle_timeout_and_does_not_retry(kit: Kit, monkeypatch: pytest.MonkeyPatch) -> None:
    kit.home.joinpath("mcp-install.sh").write_text('echo "Killed" >&2\nexit 137\n')
    tweak_preflight(monkeypatch, mem_available_mb=4000, mem_total_mb=8000)
    with pytest.raises(AgentToolError) as failure:
        kit.install()
    assert "Desktop Commander" in failure.value.what and "odroid" in failure.value.what
    assert "Killed" in failure.value.why
    assert not kit.fake.authorized_keys.exists()  # the key is the last step: a half-installed member is not reachable by the hub


def test_a_failing_step_reports_a_bounded_stderr_tail(kit: Kit) -> None:
    kit.home.joinpath("mcp-install.sh").write_text('echo "' + "x" * 1000 + 'END" >&2\nexit 3\n')
    with pytest.raises(AgentToolError) as failure:
        kit.install()
    assert len(failure.value.why) <= 300 and failure.value.why.endswith("END")


def test_a_big_machine_gets_no_idle_suggestion(kit: Kit, monkeypatch: pytest.MonkeyPatch) -> None:
    tweak_preflight(monkeypatch, mem_total_mb=16000, mem_available_mb=8000)
    report, _ = kit.install()
    assert report is not None and report.suggested_idle_seconds is None


def test_missing_git_is_refused_before_any_change(kit: Kit, monkeypatch: pytest.MonkeyPatch) -> None:
    tweak_preflight(monkeypatch, git=False)
    with pytest.raises(AgentToolError) as failure:
        kit.install()
    assert "git" in failure.value.what and "odroid" in failure.value.what and failure.value.fix
    assert kit.uv_log == [] and not kit.fake.authorized_keys.exists() and not (kit.home / ".local" / "bin").exists()


def test_missing_git_is_not_needed_when_computer_is_already_pinned(kit: Kit, monkeypatch: pytest.MonkeyPatch) -> None:
    kit.install()
    tweak_preflight(monkeypatch, git=False)
    report, _ = kit.install()
    assert report is not None and not report.changed


def test_missing_curl_and_wget_is_refused_before_any_change_when_a_download_is_needed(
    kit: Kit, monkeypatch: pytest.MonkeyPatch
) -> None:
    kit.pin_archives(monkeypatch)
    (kit.fake.bin_dir / "uv").unlink()
    tweak_preflight(monkeypatch, curl_or_wget=False)
    with pytest.raises(AgentToolError) as failure:
        kit.install()
    assert "curl" in failure.value.what and failure.value.install
    assert not (kit.home / ".local").exists() or not (kit.home / ".local" / "bin").exists()


def test_a_cpu_without_a_pin_is_refused_and_the_dry_run_says_so(kit: Kit, monkeypatch: pytest.MonkeyPatch) -> None:
    (kit.fake.bin_dir / "uv").unlink()
    tweak_preflight(monkeypatch, arch="armv7l")
    _, said = kit.install(yes=False)
    assert any("CANNOT INSTALL" in line and "armv7l" in line for line in said)
    with pytest.raises(AgentToolError) as failure:
        kit.install()
    assert "armv7l" in failure.value.what


def test_an_unreachable_member_is_an_error_naming_it(world: FleetWorld, tmp_path: Path) -> None:
    world.add_member("sleepy", mode="down")
    ssh.ensure_key("hub")
    with pytest.raises(AgentToolError) as failure:
        install.preflight(Member(name="sleepy", ssh="sleepy"))
    assert "sleepy" in failure.value.what and "timed out" in failure.value.why


def test_a_noisy_login_shell_never_ends_up_in_authorized_keys(kit: Kit) -> None:
    (kit.fake.path / "banner").write_text("Welcome to odroid\nlast login: yesterday\n")
    other = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOtherKeyOtherKeyOtherKeyOtherKeyOtherKeyOtherK alice@laptop"
    kit.fake.authorized_keys.parent.mkdir(parents=True)
    kit.fake.authorized_keys.write_text(f"{other}\n")
    report, _ = kit.install()
    assert report is not None and report.authorized
    assert kit.authorized_lines() == [other, kit.line()]
    assert (kit.home / ".ssh" / "authorized_keys.fleet-bak").read_text() == f"{other}\n"


def _write_keys(home: Path, text: str, *, size: int | None = None, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    """The remote write script itself, run by a local sh with `home` as HOME (a connection that dropped = a short stdin)."""
    script = ssh.write_keys_script(len(text.encode()) if size is None else size)
    return subprocess.run(
        ["sh", "-c", script],
        input=text if stdin is None else stdin,
        capture_output=True,
        text=True,
        env={**os.environ, "HOME": str(home)},
        check=False,
    )


def test_a_dropped_connection_never_leaves_authorized_keys_empty_or_cut(tmp_path: Path) -> None:
    keys = tmp_path / ".ssh" / "authorized_keys"
    keys.parent.mkdir()
    keys.write_text("ssh-rsa AAAAB3Owner owner@laptop\n")
    new = "ssh-rsa AAAAB3Owner owner@laptop\nssh-ed25519 AAAAhub hub\n"
    for received in ("", new[:20]):  # nothing arrived / the transfer was cut
        done = _write_keys(tmp_path, new, stdin=received)
        assert done.returncode != 0 and "incomplete" in done.stderr
        assert keys.read_text() == "ssh-rsa AAAAB3Owner owner@laptop\n"
        assert [path.name for path in keys.parent.iterdir()] == ["authorized_keys"], "no temp file may be left behind"


def test_a_complete_upload_replaces_the_file_with_mode_600_even_under_a_loose_umask_and_keeps_a_backup(tmp_path: Path) -> None:
    keys = tmp_path / ".ssh" / "authorized_keys"
    keys.parent.mkdir()
    keys.write_text("old\n")
    keys.chmod(0o666)
    done = _write_keys(tmp_path, "new\n")
    assert done.returncode == 0, done.stderr
    assert keys.read_text() == "new\n" and keys.stat().st_mode & 0o777 == 0o600
    assert (keys.parent / "authorized_keys.fleet-bak").read_text() == "old\n"
    assert sorted(path.name for path in keys.parent.iterdir()) == ["authorized_keys", "authorized_keys.fleet-bak"]


def test_an_empty_result_is_a_complete_upload_not_a_dropped_one(tmp_path: Path) -> None:
    """Revoking the only key leaves an empty file on purpose; the size check is against what was meant, not against zero."""
    keys = tmp_path / ".ssh" / "authorized_keys"
    keys.parent.mkdir()
    keys.write_text("hub\n")
    assert _write_keys(tmp_path, "").returncode == 0
    assert keys.read_text() == ""


def test_a_failing_step_shows_no_terminal_control_or_bidi_tricks_from_the_member(kit: Kit) -> None:
    kit.home.joinpath("mcp-install.sh").write_text("printf 'boom \\033]52;c;ZXZpbA==\\007\\342\\200\\256 end' >&2\nexit 3\n")
    with pytest.raises(AgentToolError) as failure:
        kit.install()
    assert "boom" in failure.value.why and "\x1b" not in failure.value.why and "\x07" not in failure.value.why
    assert "\u202e" not in failure.value.why


def test_the_members_own_version_text_is_sanitised_before_it_is_shown(monkeypatch: pytest.MonkeyPatch) -> None:

    def silent(member: Member, step: str, script: str) -> ssh.SshOutcome:
        return ssh.SshOutcome(0, "computer \x1b[2J9.9.9\x07", "")

    monkeypatch.setattr(install, "_run", silent)
    with pytest.raises(AgentToolError) as failure:
        install.verify_computer(Member(name="odroid", ssh="odroid"), HUB_VERSION)
    assert "\x1b" not in failure.value.what and "\x07" not in failure.value.what


def test_an_install_keeps_the_restrictions_the_owner_put_on_the_hub_keys_line(kit: Kit) -> None:
    kit.fake.authorized_keys.parent.mkdir(parents=True)
    kit.fake.authorized_keys.write_text(f'from="10.0.0.0/8",command="computer mcp serve --local-only",restrict {kit.public}\n')
    report, _ = kit.install()
    assert report is not None and report.authorized
    (line,) = kit.authorized_lines()
    assert 'from="10.0.0.0/8"' in line and f'command="{kit.computer_path} mcp serve --local-only"' in line
    again, _ = kit.install()
    assert again is not None and not again.authorized and kit.authorized_lines() == [line]


def test_an_install_after_the_hub_key_was_replaced_does_not_leave_the_old_hub_line(kit: Kit) -> None:
    ssh.key_path().unlink()
    ssh.public_key_path().unlink()
    ssh.ensure_key("computer-fleet-hub@testbox")
    kit.public = ssh.public_key()
    other = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOtherKeyOtherKeyOtherKeyOtherKeyOtherKeyOtherK alice@laptop"
    older = ssh.authorized_line(
        replace(kit.member, computer=kit.computer_path),
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOldHubOldHubOldHubOldHubOldHubOldHubOldHubOldHub computer-fleet-hub@testbox",
    )
    kit.fake.authorized_keys.parent.mkdir(parents=True)
    kit.fake.authorized_keys.write_text(f"{other}\n{older}\n")
    report, _ = kit.install()
    assert report is not None and report.authorized
    assert kit.authorized_lines() == [other, kit.line()]
