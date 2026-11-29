"""`computer chatgpt fleet install`: make a member ready to be driven by the hub, with the owner's own ssh access, in user space.

WHAT: `preflight` reads what the member has (CPU, memory, git, curl/wget, node, uv, `computer`, Desktop Commander); `plan` is the
pure list of what would be done, including the EXACT authorized_keys line; `install_member` does it, in this order: uv, node,
`computer` at the hub's version, the Desktop Commander lockfile install, the hub's key. Every step is skipped when already done,
so a member that is ready gets zero changes and says so.
HOW: every remote command is a short `sh -c` script over `ssh.run_owner` (the owner's keys, may prompt; never password guessing).
authorized_keys is read behind a sentinel and written through a size-checked temp file (`ssh.read_authorized_keys` /
`ssh.write_authorized_keys`): shell noise never lands in the file and a dropped connection never empties it.
Nothing runs as root, nothing is left running (no unit, tunnel, public URL or connector), and nothing floating is piped into a
shell: uv and Node come from the pinned official tar.gz in `pins.ARCHIVE_PINS`, checked with `sha256sum -c` BEFORE they are
unpacked, and `computer` from the git tag of the hub's own version.
INVARIANTS: with `yes=False` nothing on the member changes. A missing prerequisite that user space cannot supply (git, curl/wget,
a CPU without a pin) is refused before the first change. A Desktop Commander warning (write_pdf has no Chrome for this CPU) is a
warning in the report, never a failure: shell, file and search tools work without it.
"""

from __future__ import annotations

import posixpath
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from agenttools_errors import AgentToolError, MissingDepError

from computerlib import pins
from computerlib.fleet import ssh
from computerlib.fleet.config import Member, validate_member

REPOSITORY = "https://github.com/alex-mextner/computer-use-plugin.git"
LOW_MEMORY_AVAILABLE_MB = 600
SMALL_MACHINE_TOTAL_MB = 2048
SMALL_MACHINE_IDLE_SECONDS = 90
LOW_MEMORY_NODE_OPTIONS = "--max-old-space-size=256"
_TAIL = 300
_LONG = 1800.0
_NODE_MIN = ".".join(map(str, pins.NODE_MIN_VERSION))

_PREFLIGHT = r"""
export PATH="$HOME/.local/opt/node/bin:$HOME/.local/bin:$PATH"
echo "home=$HOME"; echo "os=$(uname -s)"; echo "arch=$(uname -m)"
while read -r k v _; do case "$k" in MemTotal:) echo "memtotal=$v";; MemAvailable:) echo "memavail=$v";; esac; done </proc/meminfo
command -v git >/dev/null 2>&1 && echo git=1
if command -v curl >/dev/null 2>&1 || command -v wget >/dev/null 2>&1; then echo dl=1; fi
if out=$(node -p 'process.execPath+"\n"+process.versions.node' 2>/dev/null); then
  echo "node_path=$(printf %s "$out" | sed -n 1p)"; echo "node=$(printf %s "$out" | sed -n 2p)"; fi
if p=$(command -v uv); then echo "uv=$p"; fi
c="$HOME/.local/bin/computer"; [ -x "$c" ] || c=$(command -v computer) || c=""
if [ -n "$c" ]; then echo "computer_path=$c"; if v=$("$c" --version 2>/dev/null); then echo "computer_version=${v##* }"; fi; fi
[ -f "${XDG_DATA_HOME:-$HOME/.local/share}/computer/desktop-commander/install.json" ] && echo dc=1
true
"""

# Download to "$t/a.tgz" and refuse to go on unless its sha256 matches: unpacking only ever sees a verified file.
_FETCH_VERIFIED = """
if command -v curl >/dev/null 2>&1; then curl -fsSL --retry 2 -o "$t/a.tgz" {url}; else wget -q -O "$t/a.tgz" {url}; fi
(cd "$t" && echo "{sha}  a.tgz" | sha256sum -c - >&2)
mkdir "$t/x" && tar -xzf "$t/a.tgz" -C "$t/x" --strip-components=1
"""
_UV_SCRIPT = (
    """set -eu
t=$(mktemp -d); trap 'rm -rf "$t"' EXIT
"""
    + _FETCH_VERIFIED
    + """mkdir -p "$HOME/.local/bin"
for b in uv uvx; do install -m 755 "$t/x/$b" "$HOME/.local/bin/$b"; done
"""
)
_NODE_SCRIPT = (
    """set -eu
mkdir -p "$HOME/.local/opt"; d="$HOME/.local/opt/node-{version}"
if [ ! -x "$d/bin/node" ]; then
  t=$(mktemp -d "$HOME/.local/opt/.dl.XXXXXX"); trap 'rm -rf "$t"' EXIT
"""
    + _FETCH_VERIFIED
    + """  rm -rf "$d"; mv "$t/x" "$d"
fi
ln -sfn "$d" "$HOME/.local/opt/node"
"""
)
_COMPUTER_SCRIPT = """set -eu
export PATH="$HOME/.local/bin:$PATH" UV_TOOL_BIN_DIR="$HOME/.local/bin"
exec {uv} tool install --force {spec}
"""
_MCP_INSTALL_SCRIPT = """set -eu
export PATH={node_bin}:"$HOME/.local/bin":"$PATH"
{node_options}exec "$HOME/.local/bin/computer" mcp install
"""


@dataclass(frozen=True)
class Preflight:
    arch: str
    os_name: str
    mem_total_mb: int
    mem_available_mb: int
    git: bool
    curl_or_wget: bool
    node: str | None  # version, e.g. "20.19.2"
    node_path: str | None
    uv: str | None  # path
    computer_path: str | None
    computer_version: str | None
    dc_installed: bool
    home: str = ""


@dataclass(frozen=True)
class InstallReport:
    computer_path: str  # absolute, for fleet.toml `computer`
    computer_version: str
    actions: tuple[str, ...]
    warnings: tuple[str, ...]
    suggested_idle_seconds: int | None
    authorized: bool  # the key line was newly written (False: it was already there)
    changed: bool = True  # anything at all was changed on the member


def _tail(outcome: ssh.SshOutcome) -> str:
    return ssh.plain((outcome.stderr.strip() or outcome.stdout.strip())[-_TAIL:]) or f"exit {outcome.returncode}, no output"


def _run(member: Member, step: str, script: str, *, stdin: str | None = None, timeout: float = 600.0) -> ssh.SshOutcome:
    try:
        outcome = ssh.run_owner(member, ssh.remote_script(script), stdin=stdin, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise AgentToolError(
            what=f"fleet install {member.name}: {step} timed out",
            why=f"no end after {timeout:.0f}s",
            fix="re-run: finished steps are skipped",
        ) from error
    except OSError as error:
        raise AgentToolError(
            what=f"fleet install {member.name}: cannot run ssh for {step}", why=str(error), fix="install the OpenSSH client"
        ) from error
    if outcome.returncode != 0:
        raise AgentToolError(
            what=f"fleet install {member.name}: {step} failed",
            why=_tail(outcome),
            fix=f"fix that on {member.ssh} (owner access: `ssh {member.ssh}`) and re-run `fleet install`: done steps are skipped",
        )
    return outcome


def _megabytes(kib: str | None) -> int:
    return int(kib) // 1024 if kib and kib.isdigit() else 0


def preflight(member: Member) -> Preflight:
    """What `member` has now; reads only. Over the owner's ssh path, which may ask for a passphrase or password."""
    done = _run(member, "the preflight check", _PREFLIGHT)
    found: dict[str, str] = {}
    for line in done.stdout.splitlines():
        key, _, value = line.partition("=")
        found[key] = value.strip()
    return Preflight(
        arch=found.get("arch", ""),
        os_name=found.get("os", ""),
        mem_total_mb=_megabytes(found.get("memtotal")),
        mem_available_mb=_megabytes(found.get("memavail")),
        git="git" in found,
        curl_or_wget="dl" in found,
        node=found.get("node") or None,
        node_path=found.get("node_path") or None,
        uv=found.get("uv") or None,
        computer_path=found.get("computer_path") or None,
        computer_version=found.get("computer_version") or None,
        dc_installed="dc" in found,
        home=found.get("home", ""),
    )


def _version_tuple(version: str) -> tuple[int, ...]:
    parts = version.lstrip("v").split(".")
    return tuple(int(part) for part in parts if part.isdigit())


def _node_ok(pre: Preflight) -> bool:
    return pre.node is not None and _version_tuple(pre.node) >= pins.NODE_MIN_VERSION


def _pinned_computer(pre: Preflight) -> str:
    return f"{pre.home}/.local/bin/computer"


def _computer_current(pre: Preflight, hub_version: str) -> bool:
    return pre.computer_path == _pinned_computer(pre) and pre.computer_version == hub_version


def _spec(hub_version: str) -> str:
    return f"hyper-computer @ git+{REPOSITORY}@v{hub_version}"


def _node_bin_dir(pre: Preflight, *, installing: bool) -> str:
    """The directory of the node Desktop Commander is installed with, as one shell word."""
    if installing or pre.node_path is None:
        return '"$HOME/.local/opt/node/bin"'
    return ssh.shell_quote(posixpath.dirname(pre.node_path))


def _pin_blockers(pre: Preflight) -> list[AgentToolError]:
    """A tool that must be downloaded but has no pin for this CPU."""
    needed = {"uv": pre.uv is None, "node": not _node_ok(pre)}
    blocked: list[AgentToolError] = []
    for name, missing in needed.items():
        if not missing or pins.archive_pin(name, pre.arch) is not None:
            continue
        known = ", ".join(sorted({pin.machine for pin in pins.ARCHIVE_PINS if pin.name == name}))
        blocked.append(
            AgentToolError(
                what=f"no pinned {name} for the CPU {pre.arch or 'unknown'}",
                why=f"pinned for: {known}",
                fix=f"install {name} by hand on the member (in the owner's PATH) and re-run",
            )
        )
    return blocked


def _blockers(pre: Preflight, hub_version: str) -> list[AgentToolError]:
    """Everything that makes an install impossible in user space, found before the first change."""
    blocked: list[AgentToolError] = []
    if pre.os_name != "Linux":
        blocked.append(
            AgentToolError(
                what=f"{pre.os_name or 'this OS'} members are not supported",
                why="the pinned uv and Node archives are Linux builds",
                fix="install `computer` by hand and add the member with `fleet add --computer <path>`",
            )
        )
    blocked += _pin_blockers(pre)
    if (pre.uv is None or not _node_ok(pre)) and not pre.curl_or_wget:
        blocked.append(
            MissingDepError(
                what="neither curl nor wget is on the member",
                why="uv and Node are downloaded with one of them, and no package can be installed without root",
                fix="ask the machine's admin to install curl",
                install="apt install curl",
            )
        )
    if not _computer_current(pre, hub_version) and not pre.git:
        blocked.append(
            MissingDepError(
                what="git is not on the member",
                why="`computer` is installed from the release tag of the hub's version with `uv tool install git+https://...`",
                fix="ask the machine's admin to install git",
                install="apt install git",
            )
        )
    return blocked


def plan(member: Member, pre: Preflight, hub_version: str, public: str) -> list[str]:
    """What `install_member` would do on this member, in order, with the exact authorized_keys line and the exact commands."""
    absolute = replace(member, computer=_pinned_computer(pre))
    lines = [
        (
            f"fleet install {member.name} ({member.ssh}): {pre.os_name} {pre.arch}, {pre.mem_total_mb} MB RAM "
            f"({pre.mem_available_mb} MB free), user space only, no sudo, nothing left running"
        )
    ]
    lines += [f"  CANNOT INSTALL: {error.what} ({error.why}); {error.fix}" for error in _blockers(pre, hub_version)]
    uv_pin, node_pin = pins.archive_pin("uv", pre.arch), pins.archive_pin("node", pre.arch)
    if pre.uv is not None:
        lines.append(f"  uv: present at {pre.uv}")
    elif uv_pin is not None:
        lines.append(f"  uv: download {uv_pin.url}, `sha256sum -c` against {uv_pin.sha256}, unpack uv and uvx into ~/.local/bin")
    if _node_ok(pre):
        lines.append(f"  node: {pre.node} at {pre.node_path} satisfies Desktop Commander (needs >= {_NODE_MIN})")
    elif node_pin is not None:
        found = f"{pre.node} is too old" if pre.node else "none found"
        lines.append(
            f"  node: {found}; download {node_pin.url}, `sha256sum -c` against {node_pin.sha256}, unpack into "
            f"~/.local/opt/node-{node_pin.version}, link ~/.local/opt/node"
        )
    if _computer_current(pre, hub_version):
        lines.append(f"  computer: {pre.computer_path} is already {pre.computer_version}")
    else:
        elsewhere = pre.computer_path and pre.computer_path != _pinned_computer(pre)
        had = f"found {pre.computer_path} ({pre.computer_version}); " if elsewhere else ""
        lines.append(
            f"  computer: {had}run `uv tool install --force {ssh.shell_quote(_spec(hub_version))}` "
            f"(needs the git tag v{hub_version} to exist) -> {_pinned_computer(pre)}"
        )
    if _computer_current(pre, hub_version) and pre.dc_installed:
        lines.append("  desktop commander: already installed")
    else:
        lines.append(
            f"  desktop commander: run `{_pinned_computer(pre)} mcp install` with node first on PATH (npm ci, pinned lockfile)"
        )
    lines.append(
        f"  hub key: add this line to {pre.home}/.ssh/authorized_keys (the old file is kept as authorized_keys.fleet-bak):"
    )
    lines.append(ssh.authorized_line(absolute, public))  # alone on its line: copy-paste exact
    lines.append(f"  fleet.toml `computer` for this member: {_pinned_computer(pre)}")
    return lines


def _install_archive(member: Member, name: str, pre: Preflight, say: Callable[[str], None]) -> str:
    pin = pins.archive_pin(name, pre.arch)
    if pin is None:
        raise AgentToolError(
            what=f"fleet install {member.name}: no pinned {name} for {pre.arch}",
            why="pins.ARCHIVE_PINS has none",
            fix="install it by hand",
        )
    say(f"{member.name}: downloading {name} {pin.version} and verifying sha256 ...")
    template = _UV_SCRIPT if name == "uv" else _NODE_SCRIPT
    script = template.format(version=pin.version, url=ssh.shell_quote(pin.url), sha=pin.sha256)
    _run(member, f"installing {name} {pin.version}", script, timeout=_LONG)
    return pin.version


def _warnings_of(outcome: ssh.SshOutcome) -> list[str]:
    return [line.removeprefix("warning:").strip() for line in outcome.stdout.splitlines() if line.startswith("warning:")]


def _install_desktop_commander(member: Member, pre: Preflight, *, installing_node: bool, say: Callable[[str], None]) -> list[str]:
    node_bin = _node_bin_dir(pre, installing=installing_node)
    low_memory = pre.mem_available_mb < LOW_MEMORY_AVAILABLE_MB
    warnings: list[str] = []
    if low_memory:
        warnings.append(
            f"only {pre.mem_available_mb} MB of memory is free: `npm ci` may be killed by the OOM killer (retried once with "
            f"NODE_OPTIONS={LOW_MEMORY_NODE_OPTIONS})"
        )
    say(f"{member.name}: installing Desktop Commander from the pinned lockfile (npm ci; slow on a small board) ...")
    step = "installing Desktop Commander (`computer mcp install`)"
    try:
        done = _run(member, step, _MCP_INSTALL_SCRIPT.format(node_bin=node_bin, node_options=""), timeout=_LONG)
    except AgentToolError:
        if not low_memory:
            raise
        say(
            f"{member.name}: npm ci failed with little memory free; retrying once with NODE_OPTIONS={LOW_MEMORY_NODE_OPTIONS} ..."
        )
        options = f"export NODE_OPTIONS={LOW_MEMORY_NODE_OPTIONS}\n"
        done = _run(member, step, _MCP_INSTALL_SCRIPT.format(node_bin=node_bin, node_options=options), timeout=_LONG)
    return warnings + _warnings_of(done)


def _authorize(member: Member, absolute: Member, public: str) -> bool:
    """Put the hub's forced-command line into the member's authorized_keys; True when the file changed. The read and the write are
    `ssh.read_authorized_keys` / `ssh.write_authorized_keys`: nothing a noisy login shell prints is mistaken for a key, and a
    dropped connection cannot leave the file empty."""
    existing = ssh.read_authorized_keys(member)
    merged, changed = ssh.merge_authorized_keys(existing, ssh.authorized_line(absolute, public))
    if changed:
        ssh.write_authorized_keys(member, merged)
    return changed


@dataclass
class _Ledger:
    """What one install run did (`changes`) and what it found already in place (`kept`)."""

    changes: list[str] = field(default_factory=list[str])
    kept: list[str] = field(default_factory=list[str])


def _step_uv(member: Member, pre: Preflight, say: Callable[[str], None], ledger: _Ledger) -> str:
    """Make uv present; the shell word that runs it."""
    if pre.uv is not None:
        ledger.kept.append(f"uv already present at {pre.uv}")
        return ssh.shell_quote(pre.uv)
    version = _install_archive(member, "uv", pre, say)
    ledger.changes.append(f"installed uv {version} into ~/.local/bin")
    return '"$HOME/.local/bin/uv"'


def _step_node(member: Member, pre: Preflight, say: Callable[[str], None], ledger: _Ledger) -> bool:
    """Make a node that satisfies Desktop Commander present; True when this run installed it."""
    if _node_ok(pre):
        ledger.kept.append(f"node {pre.node} at {pre.node_path} reused")
        return False
    version = _install_archive(member, "node", pre, say)
    ledger.changes.append(f"installed node {version} into ~/.local/opt/node-{version} (~/.local/opt/node)")
    return True


def verify_computer(member: Member, hub_version: str) -> None:
    seen = _run(member, "checking the installed computer", '"$HOME/.local/bin/computer" --version').stdout.split()
    if seen and seen[-1] == hub_version:
        return
    raise AgentToolError(
        what=f"fleet install {member.name}: ~/.local/bin/computer is {ssh.plain(seen[-1]) if seen else 'silent'}, "
        f"not {hub_version}",
        why="`uv tool install` finished but the command on the member reports another version",
        fix=f"look at `uv tool list` on {member.ssh}; the hub and the member must run the same version",
    )


def _step_computer(
    member: Member, pre: Preflight, hub_version: str, uv: str, say: Callable[[str], None], ledger: _Ledger
) -> bool:
    """Make ~/.local/bin/computer the hub's version; True when this run installed it."""
    if _computer_current(pre, hub_version):
        ledger.kept.append(f"computer {hub_version} already at {pre.computer_path}")
        return False
    if pre.computer_path and pre.computer_path != _pinned_computer(pre):
        ledger.kept.append(
            f"another computer ({pre.computer_version}) is at {pre.computer_path}; the pinned one goes to ~/.local/bin"
        )
    say(f"{member.name}: installing computer v{hub_version} with uv (downloads Python and the package when needed) ...")
    _run(
        member,
        f"installing computer v{hub_version} (`uv tool install`; does the git tag v{hub_version} exist?)",
        _COMPUTER_SCRIPT.format(uv=uv, spec=ssh.shell_quote(_spec(hub_version))),
        timeout=_LONG,
    )
    verify_computer(member, hub_version)
    ledger.changes.append(f"installed computer {hub_version} at {_pinned_computer(pre)}")
    return True


def _step_key(member: Member, absolute: Member, public: str, ledger: _Ledger) -> bool:
    authorized = _authorize(member, absolute, public)
    if authorized:
        ledger.changes.append("authorised the hub key in ~/.ssh/authorized_keys (forced command, restrict)")
    else:
        ledger.kept.append("hub key already authorised")
    return authorized


def install_member(member: Member, *, hub_version: str, yes: bool, say: Callable[[str], None]) -> InstallReport | None:
    """Make `member` ready for the hub. `yes=False`: preflight, say the plan, change nothing, return None."""
    pre = preflight(member)
    public = ssh.public_key()
    if not yes:
        for line in plan(member, pre, hub_version, public):
            say(line)
        return None
    blockers = _blockers(pre, hub_version)
    if blockers:
        raise replace(blockers[0], what=f"fleet install {member.name}: {blockers[0].what}")
    absolute = validate_member(replace(member, computer=_pinned_computer(pre)))
    ledger = _Ledger()
    uv = _step_uv(member, pre, say, ledger)
    installing_node = _step_node(member, pre, say, ledger)
    computer_changed = _step_computer(member, pre, hub_version, uv, say, ledger)
    warnings: list[str] = []
    if computer_changed or not pre.dc_installed:
        warnings = _install_desktop_commander(member, pre, installing_node=installing_node, say=say)
        ledger.changes.append("installed Desktop Commander (pinned lockfile)")
    else:
        ledger.kept.append("Desktop Commander already installed")
    authorized = _step_key(member, absolute, public, ledger)
    if not ledger.changes:
        ledger.kept.append(f"nothing to change on {member.name}")
    small = 0 < pre.mem_total_mb < SMALL_MACHINE_TOTAL_MB
    return InstallReport(
        computer_path=_pinned_computer(pre),
        computer_version=hub_version,
        actions=tuple(ledger.changes + ledger.kept),
        warnings=tuple(warnings),
        suggested_idle_seconds=SMALL_MACHINE_IDLE_SECONDS if small else None,
        authorized=authorized,
        changed=bool(ledger.changes),
    )
