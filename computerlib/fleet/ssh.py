"""Everything the fleet asks of ssh: the hub's dedicated key, the forced-command authorized_keys line, strict host keys in a fleet
known_hosts, and the two ways a member is reached.

TWO ACCESS PATHS, NEVER MIXED:
  * the SESSION path (`session_argv`): the hub's dedicated key only, BatchMode, strict host keys against the fleet's own
    known_hosts. `-i` + `IdentitiesOnly` is NOT enough to be "only": ssh still adds every `IdentityFile` (and `LocalForward`,
    `ProxyCommand`, ...) of the owner's ~/.ssh/config, so a member that refused the hub key would let an unrestricted owner key
    in. The session therefore runs with `-F /dev/null`; the owner's config is consulted once, through `ssh -G`, for where the
    target is (HostName, Port, User, ProxyJump/ProxyCommand, HostKeyAlias) and only those are passed on, as options. On a member
    that authorised the key this can start ONE thing, because the authorized_keys entry forces `<computer> mcp serve
    --local-only` and carries `restrict` (no pty, no forwarding, no agent, no rc file).
  * the OWNER path (`owner_argv`): the owner's own ssh configuration and keys, used once to authorise the hub key and to install.
    It may prompt (a passphrase, a password); it is never used by the running hub.
The authorized_keys of a member is edited only over the owner path (`read_authorized_keys` / `write_authorized_keys`): read
behind a sentinel line (a noisy login shell cannot leak into the file), written through a temp file that is size-checked before
it replaces anything.
Host keys are pinned in the fleet's own known_hosts: from what the owner's ssh already trusts, or from a scan that is pinned only
once its fingerprints were shown to the owner (`remember_shown` / `entries_shown`).
The hub's private key never leaves its 0600 file and is never printed, logged or passed on a command line; only the public half
is.
"""

from __future__ import annotations

import json
import re
import secrets
import shlex
import shutil
import subprocess
import time
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from agenttools_errors import AgentToolError, MissingDepError

from computerlib.fileio import atomic_write
from computerlib.fleet.config import Member, fleet_dir
from computerlib.jsonvalue import as_dict

KEY_NAME = "id_ed25519"
SCAN_CONFIRM_SECONDS = 600  # how long the fingerprints a `fleet add` showed may be confirmed with `--yes`
FORCED_ARGS = "mcp serve --local-only"
HUB_COMMENT_PREFIX = "computer-fleet-hub@"  # the comment of the hub's key: how its lines are told from anyone else's
_PUBLIC_KEY = re.compile(r"^(ssh-ed25519) ([A-Za-z0-9+/=]+)(?: .*)?$")


def ssh_binary() -> str:
    return shutil.which("ssh") or "/usr/bin/ssh"


def key_path() -> Path:
    return fleet_dir() / KEY_NAME


def public_key_path() -> Path:
    return fleet_dir() / f"{KEY_NAME}.pub"


def known_hosts_path() -> Path:
    return fleet_dir() / "known_hosts"


def ensure_key(comment: str) -> bool:
    """Create the hub's dedicated ed25519 key (no passphrase: the hub starts unattended) when it is missing; True when it was
    created. Both halves are checked: a private key without its .pub gets the .pub re-derived, never regenerated."""
    private = key_path()
    private.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    private.parent.chmod(0o700)
    keygen = shutil.which("ssh-keygen")
    if keygen is None:
        raise MissingDepError(
            what="ssh-keygen is not installed",
            why="the hub's dedicated ssh key is made with it",
            fix="install the OpenSSH client (`apt install openssh-client`)",
            install="apt install openssh-client",
        )
    if private.exists():
        private.chmod(0o600)
        if not public_key_path().exists():
            derived = subprocess.run([keygen, "-y", "-f", str(private)], capture_output=True, text=True, check=False)
            if derived.returncode != 0:
                raise AgentToolError(
                    what=f"cannot read the hub key {private}",
                    why=derived.stderr.strip()[-200:] or "ssh-keygen -y failed",
                    fix="move the file away and re-run: a new key is made (members then need it authorised again)",
                )
            public_key_path().write_text(f"{derived.stdout.strip()} {comment}\n", encoding="utf-8")
        return False
    made = subprocess.run(
        [keygen, "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(private)], capture_output=True, text=True, check=False
    )
    if made.returncode != 0:
        raise AgentToolError(
            what="ssh-keygen could not make the hub key",
            why=made.stderr.strip()[-200:] or f"exit {made.returncode}",
            fix=f"check that {private.parent} is writable",
        )
    private.chmod(0o600)
    return True


def public_key() -> str:
    """The hub's PUBLIC key as one `ssh-ed25519 AAAA... comment` line; never the private half."""
    text = public_key_path().read_text(encoding="utf-8").strip()
    if not _PUBLIC_KEY.match(text):
        raise AgentToolError(
            what=f"{public_key_path()} is not an ssh-ed25519 public key",
            why="the file does not start with `ssh-ed25519 <base64>`",
            fix="remove it: it is derived again from the private key on the next `fleet add`",
        )
    return text


def authorized_line(member: Member, public: str) -> str:
    """The authorized_keys entry for `member`: the hub's key may start the Desktop Commander stdio server and nothing else.
    `restrict` turns off pty, port/agent/X11 forwarding and the user rc file; the forced command ignores what the client asks to
    run (ssh hands it over in SSH_ORIGINAL_COMMAND, which `computer mcp serve` never reads)."""
    key = _PUBLIC_KEY.match(public.strip())
    if key is None:
        raise AgentToolError(what="not an ssh-ed25519 public key", why="cannot build an authorized_keys line", fix="`fleet add`")
    tail = public.strip()[len(key.group(1)) + 1 + len(key.group(2)) :].strip()
    entry = f'command="{member.computer} {FORCED_ARGS}",restrict {key.group(1)} {key.group(2)}'
    return f"{entry} {tail}".rstrip()


@dataclass(frozen=True)
class _Entry:
    options: tuple[str, ...]
    blob: str
    comment: str


# `[options] ssh-ed25519 <blob> [comment]`; an option value may hold spaces and commas inside double quotes.
_ENTRY = re.compile(
    r'^\s*(?:(?P<options>(?:[^\s"]|"(?:[^"\\]|\\.)*")+)\s+)?ssh-ed25519 (?P<blob>[A-Za-z0-9+/=]+)(?:\s+(?P<comment>.*?))?\s*$'
)
_OPTION = re.compile(r'(?:[^,"]|"(?:[^"\\]|\\.)*")+')


def _pieces(text: str) -> list[str]:
    """The lines of `text` with their endings: only `\\n` ends one (sshd's rule), so CRLF and form feeds survive a rewrite."""
    return re.findall(r"[^\n]*\n|[^\n]+", text)


def _entry(raw: str) -> _Entry | None:
    """The key entry on one line of authorized_keys; None for a comment, a blank line or another kind of key."""
    text = raw.rstrip("\r\n")
    if text.lstrip().startswith("#"):
        return None
    found = _ENTRY.match(text)
    if found is None:
        return None
    return _Entry(tuple(_OPTION.findall(found["options"] or "")), found["blob"], found["comment"] or "")


def _public_blob(public: str) -> str | None:
    key = _PUBLIC_KEY.match(public.strip())
    return key.group(2) if key else None


def _public_comment(public: str) -> str:
    key = _PUBLIC_KEY.match(public.strip())
    return public.strip()[len(key.group(1)) + 1 + len(key.group(2)) :].strip() if key else ""


def _is_hub_made(entry: _Entry, comment: str) -> bool:
    """A line this hub wrote for an EARLIER key of its own: its forced command and the hub's comment."""
    forced = any(o.lower().startswith('command="') and o.endswith(f' {FORCED_ARGS}"') for o in entry.options)
    return forced and comment.startswith(HUB_COMMENT_PREFIX) and entry.comment == comment


def _is_ours(entry: _Entry, blob: str, comment: str) -> bool:
    return entry.blob == blob or _is_hub_made(entry, comment)


def _line_keeping_restrictions(line: str, wanted: _Entry, current: _Entry) -> str:
    """`line`, plus the options `current` (the same key) carries that `line` lacks (`from=`, `expiry-time=`, `no-pty`...): a
    re-install refreshes the command and must not lift what the owner added."""
    extra = [
        option
        for option in current.options
        if not option.lower().startswith("command=") and option.lower() != "restrict" and option not in wanted.options
    ]
    if not extra:
        return line
    return f"{','.join((*wanted.options, *extra))} ssh-ed25519 {wanted.blob}" + (f" {wanted.comment}" if wanted.comment else "")


def _rewritten(pieces: list[tuple[str, _Entry | None]], wanted: _Entry, wanted_line: str) -> tuple[list[str], bool, bool]:
    """The lines of `pieces` with this hub's own entries for `wanted` collapsed to `wanted_line`, whether it is among them now,
    and whether anything changed."""
    kept: list[str] = []
    placed = False
    changed = False
    for raw, entry in pieces:
        if entry is None or not _is_ours(entry, wanted.blob, wanted.comment):
            kept.append(raw)
        elif placed:
            changed = True  # a duplicate, or an older key's line
        elif raw.strip() == wanted_line.strip():
            kept.append(raw)
            placed = True
        else:
            kept.append(wanted_line + (raw[len(raw.rstrip("\r\n")) :] or "\n"))
            placed = True
            changed = True
    return kept, placed, changed


def merge_authorized_keys(existing: str, line: str) -> tuple[str, bool]:
    """`existing` authorized_keys text with `line` in it exactly once, and whether anything changed. An identical line is left
    alone; an entry for the same key with other options (an older command path) is replaced in place, keeping the extra options
    the owner put on it; a line this hub made for an older key of its own (key rotation) is replaced too; otherwise the line is
    appended. Other keys, comments, CRLF and every other byte are untouched."""
    wanted = _entry(line)
    if wanted is None:
        raise ValueError("not an ssh-ed25519 authorized_keys line")
    pieces = [(raw, _entry(raw)) for raw in _pieces(existing)]
    current = next((entry for _, entry in pieces if entry is not None and entry.blob == wanted.blob), None)
    wanted_line = line if current is None else _line_keeping_restrictions(line, wanted, current)
    kept, placed, changed = _rewritten(pieces, wanted, wanted_line)
    if not placed:
        if kept and not kept[-1].endswith("\n"):
            kept[-1] += "\n"
        kept.append(line + "\n")
        changed = True
    return ("".join(kept), True) if changed else (existing, False)


def hub_key_lines(text: str, public: str) -> list[str]:
    """The lines of authorized_keys `text` (with their endings) that let the hub in: the key of `public`, whatever its options,
    and lines this hub made for an older key of its own. Comments never count (sshd ignores them)."""
    blob = _public_blob(public)
    if blob is None:
        return []
    comment = _public_comment(public)
    return [raw for raw in _pieces(text) if (entry := _entry(raw)) is not None and _is_ours(entry, blob, comment)]


def drop_authorized_key(text: str, public: str) -> str:
    """`text` without the lines `hub_key_lines` finds; every other byte (comments, CRLF, a missing final newline) is kept, and
    text without such a line comes back unchanged."""
    dropped = set(hub_key_lines(text, public))
    if not dropped:
        return text
    return "".join(raw for raw in _pieces(text) if raw not in dropped)


@dataclass(frozen=True)
class SshOutcome:
    returncode: int
    stdout: str  # for people and for parsing; undecodable bytes are replaced
    stderr: str
    stdout_bytes: bytes = b""  # exactly what arrived: CRLF and non-UTF-8 bytes intact, for text that is written back


def _options(*, connect_timeout: int) -> list[str]:
    return [
        "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={connect_timeout}",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3",
        "-o", "ControlMaster=no",
        "-o", "ControlPath=none",
        "-o", "ForwardAgent=no",
        "-o", "ForwardX11=no",
        "-o", "LogLevel=ERROR",
    ]  # fmt: skip


def _resolved(member: Member) -> dict[str, str] | None:
    """What `ssh -G` settles for `member`'s target with the OWNER's ssh configuration applied (lowercase key -> first value);
    None when ssh cannot say (it is missing, or the configuration is broken). Its stdin is not the relay's, which is the live
    MCP stream."""
    try:
        done = subprocess.run(
            [ssh_binary(), "-G", *(["-l", member.user] if member.user else []), "--", member.ssh],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=10,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    values: dict[str, str] = {}
    for line in done.stdout.splitlines():
        key, _, rest = line.partition(" ")
        values.setdefault(key.lower(), rest.strip())
    return values or None


def _percent_safe(value: str) -> str:
    """`value` for an ssh option that expands `%` tokens (HostName, UserKnownHostsFile, ProxyCommand): a literal `%` is `%%`."""
    return value.replace("%", "%%")


def _quoted(path: str) -> str:
    """`path` as ONE word of an ssh option that takes several (UserKnownHostsFile splits on whitespace): double quotes."""
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _jump_command(jump: str) -> str:
    """The ProxyCommand that reaches the target through `jump` (ssh's ProxyJump value: hops joined by commas). ssh passes its own
    `-F` on to a `-J` hop, so under `-F /dev/null` a jump alias would have no configuration; this hop is the owner's own ssh,
    read with their configuration (no prompt: BatchMode), and only the last hop (the member) is the hub key's."""
    *via, last = jump.split(",")
    hops = ["-J", ",".join(via)] if via else []
    destination = f"ssh://{last}" if re.search("[@:]", last) else last
    before = " ".join(shlex.quote(_percent_safe(word)) for word in [ssh_binary(), "-o", "BatchMode=yes", *hops])
    return f"{before} -W {shlex.quote('[%h]:%p')} -- {shlex.quote(_percent_safe(destination))}"


def _where_options(member: Member) -> list[str]:
    """Where the owner's configuration says `member`'s target is, as explicit options for a session that reads no configuration.
    Unresolvable: the literal target and the member's own user, which is all the hub knows without that configuration."""
    resolved = _resolved(member)
    if resolved is None:
        return ["-l", member.user] if member.user else []
    options: list[str] = []
    host = resolved.get("hostname")
    if host:
        options += ["-o", f"HostName={_percent_safe(host)}"]
    if resolved.get("hostkeyalias"):
        # The name the owner's configuration files the host key under; `route_of` pinned it under that name.
        options += ["-o", f"HostKeyAlias={resolved['hostkeyalias']}"]
    if resolved.get("port", "").isdigit():
        options += ["-p", resolved["port"]]
    user = member.user or resolved.get("user")
    if user:
        options += ["-l", user]
    if resolved.get("proxyjump", "none") != "none":
        options += ["-o", f"ProxyCommand={_jump_command(resolved['proxyjump'])}"]
    if resolved.get("proxycommand", "none") != "none":
        options += ["-o", f"ProxyCommand={resolved['proxycommand']}"]
    return options


def session_argv(member: Member) -> list[str]:
    """The command that starts one persistent Desktop Commander stdio session on `member`, as the hub's key only: no ssh
    configuration is read (`-F /dev/null`), the owner's resolution of the target is passed as options. The remote command is what
    a key WITHOUT a forced command would run; with the forced command the member runs that same thing.
    Costs one `ssh -G` (a local process, no network); an unresolvable target falls back to the literal one."""
    return [
        ssh_binary(),
        "-T",
        "-F", "/dev/null",
        *_options(connect_timeout=5),
        *_where_options(member),
        "-o", "IdentitiesOnly=yes",
        "-o", "IdentityAgent=none",
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={_quoted(_percent_safe(str(known_hosts_path())))}",
        "-o", "GlobalKnownHostsFile=/dev/null",
        "-i", str(key_path()),
        "--", member.ssh,
        member.computer, *FORCED_ARGS.split(),
    ]  # fmt: skip


def owner_argv(member: Member, remote: Sequence[str], *, batch: bool = False) -> list[str]:
    """ssh with the OWNER's own configuration and keys (not the fleet key), for the one-time authorisation and install. A
    password or passphrase prompt reaches the owner's terminal unless `batch`."""
    options = ["-o", "BatchMode=yes"] if batch else []
    return [
        ssh_binary(), "-T", *options, "-o", "ConnectTimeout=10", "-o", "ControlPath=none",
        *(["-l", member.user] if member.user else []),
        "--", member.ssh, *remote,
    ]  # fmt: skip


def run_owner(
    member: Member, remote: Sequence[str], *, stdin: str | None = None, timeout: float = 600.0, batch: bool = False
) -> SshOutcome:
    # Bytes both ways: text mode would turn CRLF into LF on the way in, and a file written back must be what was read.
    done = subprocess.run(
        owner_argv(member, remote, batch=batch),
        input=None if stdin is None else stdin.encode("utf-8", "surrogateescape"),
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    return SshOutcome(
        done.returncode, done.stdout.decode("utf-8", "replace"), done.stderr.decode("utf-8", "replace"), done.stdout
    )


def _owner_script(member: Member, step: str, script: str, *, stdin: str | None = None) -> SshOutcome:
    """Run `script` over the owner path; any failure to run it, or a non-zero exit, is an AgentToolError naming `step`."""
    try:
        outcome = run_owner(member, remote_script(script), stdin=stdin, timeout=120)
    except subprocess.TimeoutExpired as error:
        raise AgentToolError(
            what=f"{step} on {member.name} timed out", why="no end after 120s", fix=_ACCESS_FIX.format(member.ssh)
        ) from error
    except OSError as error:
        raise AgentToolError(
            what=f"cannot run ssh to {step} on {member.name}", why=str(error), fix="install the OpenSSH client"
        ) from error
    if outcome.returncode != 0:
        raise AgentToolError(
            what=f"{step} on {member.name} failed",
            why=plain((outcome.stderr.strip() or outcome.stdout.strip())[-300:]) or f"exit {outcome.returncode}, no output",
            fix=_ACCESS_FIX.format(member.ssh),
        )
    return outcome


_ACCESS_FIX = "check your own ssh access: `ssh {}`"

# The member's login shell may print before the command's own bytes (rc files, motd): the file is what follows the sentinel line,
# which is random per call so that nothing the member prints can imitate it.
_READ_KEYS = """set -eu
f="$HOME/.ssh/authorized_keys"
printf '%s\\n' __SENTINEL__
if [ -e "$f" ]; then cat "$f"; fi
"""

# The new text goes to a temp file next to the target first. A connection that drops mid-transfer leaves a short temp file, which
# the size check refuses: authorized_keys is replaced only by a complete copy and is never empty in between. `cat >` (not `mv`)
# for a symlinked file keeps the link (a dotfiles repo) and the target's inode; the `.fleet-bak` copy is the way back.
_WRITE_KEYS = """set -eu
umask 077
mkdir -p "$HOME/.ssh"; chmod 700 "$HOME/.ssh"
f="$HOME/.ssh/authorized_keys"; t="$f.fleet-new.$$"
trap 'rm -f "$t"' EXIT
cat > "$t"
if [ "$(wc -c < "$t" | tr -d ' ')" -ne __SIZE__ ]; then
  echo "authorized_keys upload incomplete (expected __SIZE__ bytes): nothing changed" >&2; exit 1
fi
if [ -e "$f" ]; then cp "$f" "$f.fleet-bak"; fi
chmod 600 "$t"
if [ -L "$f" ]; then cat "$t" > "$f"; else mv "$t" "$f"; fi
chmod 600 "$f"
"""


def write_keys_script(size: int) -> str:
    """The remote script that replaces authorized_keys with its stdin, which must be exactly `size` bytes."""
    return _WRITE_KEYS.replace("__SIZE__", str(size))


def text_after_marker(stdout: str, marker: str) -> str | None:
    """What follows the line `marker` in `stdout` (CRLF or LF line end); None when the marker never appeared."""
    found = re.search(rf"(?m)^{re.escape(marker)}\r?\n", stdout)
    return None if found is None else stdout[found.end() :]


def read_authorized_keys(member: Member) -> str:
    """The member's ~/.ssh/authorized_keys over the owner path ("" when there is none), without anything the member's login
    shell prints on its own."""
    sentinel = f"=== fleet authorized_keys {secrets.token_hex(8)} ==="
    outcome = _owner_script(member, "reading ~/.ssh/authorized_keys", _READ_KEYS.replace("__SENTINEL__", shell_quote(sentinel)))
    text = text_after_marker(outcome.stdout_bytes.decode("utf-8", "surrogateescape"), sentinel)
    if text is None:
        raise AgentToolError(
            what=f"reading ~/.ssh/authorized_keys on {member.name} gave no answer to trust",
            why="the sentinel line the read prints first never came back (the login shell ate or replaced the output)",
            fix=_ACCESS_FIX.format(member.ssh),
        )
    return text


def write_authorized_keys(member: Member, text: str) -> None:
    """Replace the member's ~/.ssh/authorized_keys with `text` (mode 600, `.ssh` 700, the old file kept as `.fleet-bak`)."""
    size = len(text.encode("utf-8", "surrogateescape"))
    _owner_script(member, "writing ~/.ssh/authorized_keys", write_keys_script(size), stdin=text)


def remote_script(script: str) -> list[str]:
    """`script` as the one argument a remote POSIX shell runs: ssh joins the remote argv with spaces and hands it to the user's
    login shell, so the script is quoted as one word and run by `sh -c`."""
    return ["sh", "-c", shell_quote(script)]


def plain(text: str) -> str:
    """`text` without terminal control: a member's hostname, OS, version or failure text is its own word, and an escape
    sequence in it (a title, the clipboard, a screen wipe), a bidi override or a zero-width character would be the member's, not
    the owner's. Newlines stay; a tab becomes a space. The one sanitiser for everything a member sent."""
    return "".join(
        " " if char == "\t" else char
        for char in text
        if char == "\n" or char == "\t" or unicodedata.category(char) not in ("Cc", "Cf", "Zl", "Zp")
    )


def shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


# ---- host keys -------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Route:
    """What ssh resolves a target to: the machine to connect to, its port and the name its host key is filed under."""

    host: str
    port: int
    known_host_files: tuple[str, ...]
    alias: str = ""  # HostKeyAlias: ssh files the key under it as is, with no port

    @property
    def key_name(self) -> str:
        if self.alias:
            return self.alias
        return self.host if self.port == 22 else f"[{self.host}]:{self.port}"


def route_of(member: Member) -> Route:
    """The host name, port and known_hosts files ssh uses for `member` (`ssh -G` applies ~/.ssh/config, so an alias resolves)."""
    values = _resolved(member) or {}
    host = values.get("hostname") or member.ssh
    port = int(values["port"]) if values.get("port", "").isdigit() else 22
    files = tuple(values.get("userknownhostsfile", "~/.ssh/known_hosts").split()) + ("/etc/ssh/ssh_known_hosts",)
    return Route(host=host, port=port, known_host_files=files, alias=values.get("hostkeyalias", ""))


def _entries_in(path: Path, route: Route) -> list[str]:
    if not path.is_file() or shutil.which("ssh-keygen") is None:
        return []
    found = subprocess.run(["ssh-keygen", "-F", route.key_name, "-f", str(path)], capture_output=True, text=True, check=False)
    return [line for line in found.stdout.splitlines() if line.strip() and not line.startswith("#")]


def owner_host_keys(route: Route) -> list[str]:
    """The host keys the OWNER already trusts for this route, read from their own known_hosts files."""
    entries: list[str] = []
    for name in route.known_host_files:
        entries += _entries_in(Path(name).expanduser(), route)
    return list(dict.fromkeys(entries))


def scan_host_keys(route: Route) -> list[str]:
    """Host keys the member offers right now (ssh-keyscan): NOT trusted until the owner has seen their fingerprints."""
    scanner = shutil.which("ssh-keyscan")
    if scanner is None:
        return []
    scanned = subprocess.run(
        [scanner, "-T", "5", "-p", str(route.port), route.host], capture_output=True, text=True, check=False, timeout=30
    )
    entries = [line for line in scanned.stdout.splitlines() if line.strip() and not line.startswith("#")]
    # ssh-keyscan names the entry after the address it dialled; ssh looks the key up under `key_name` (a HostKeyAlias, a port).
    return [f"{route.key_name} {line.partition(' ')[2]}" for line in entries]


def fingerprints(entries: Sequence[str]) -> list[str]:
    keygen = shutil.which("ssh-keygen")
    if keygen is None or not entries:
        return []
    shown = subprocess.run([keygen, "-lf", "-"], input="\n".join(entries) + "\n", capture_output=True, text=True, check=False)
    return [line.strip() for line in shown.stdout.splitlines() if line.strip()]


def pin_host_keys(entries: Sequence[str]) -> int:
    """Add `entries` to the fleet known_hosts (once each); the number added."""
    path = known_hosts_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    have = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    new = [entry for entry in dict.fromkeys(entries) if entry not in have]
    if new:
        atomic_write(path, "\n".join([*have, *new]) + "\n", mode=0o600)
    return len(new)


def key_fingerprint(entry: str) -> str | None:
    """The `SHA256:...` fingerprint of one known_hosts entry; None when ssh-keygen cannot read it."""
    for shown in fingerprints([entry]):
        found = next((word for word in shown.split() if word.startswith("SHA256:")), None)
        if found is not None:
            return found
    return None


# `fleet add --yes` pins what the owner SAW, not whatever a second scan returns: the first run files the fingerprints it showed
# here, the second pins only the scanned keys that match them, within a few minutes.
def _shown_path() -> Path:
    return fleet_dir() / "shown-host-keys.json"


def _shown() -> dict[str, dict[str, object]]:
    try:
        loaded: object = json.loads(_shown_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {name: as_dict(entry) for name, entry in as_dict(loaded).items()}


def remember_shown(name: str, route: Route, entries: Sequence[str]) -> None:
    """Record that the owner was just shown the fingerprints of `entries` for member `name`."""
    shown = _shown()
    shown[name] = {
        "key_name": route.key_name,
        "expires": time.time() + SCAN_CONFIRM_SECONDS,
        "fingerprints": [found for found in (key_fingerprint(entry) for entry in entries) if found],
    }
    _shown_path().parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_write(_shown_path(), json.dumps(shown, indent=2) + "\n", mode=0o600)


def entries_shown(name: str, route: Route, entries: Sequence[str]) -> list[str]:
    """The `entries` whose fingerprint the owner was shown for member `name` and this route, not more than
    `SCAN_CONFIRM_SECONDS` ago; none when nothing matching was shown."""
    record = _shown().get(name)
    if record is None or record.get("key_name") != route.key_name:
        return []
    expires = record.get("expires")
    if not isinstance(expires, (int, float)) or time.time() >= expires:
        return []
    listed = record.get("fingerprints")
    shown = {item for item in cast("list[object]", listed) if isinstance(item, str)} if isinstance(listed, list) else set[str]()
    return [entry for entry in entries if key_fingerprint(entry) in shown]


def host_keys_known(route: Route) -> bool:
    return bool(_entries_in(known_hosts_path(), route))
