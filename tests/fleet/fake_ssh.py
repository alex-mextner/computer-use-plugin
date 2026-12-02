"""A fake `ssh` (and `ssh-keyscan`) for fleet tests: it behaves like sshd in front of local directories instead of machines.

Layout under $FAKE_FLEET_ROOT: `members/<target>/` is one machine: `home/` (its HOME; `.ssh/authorized_keys` is read like sshd
reads it), `bin/` (its PATH, first), `host_key` + `host_key.pub` (its host key), an optional `banner` file (text written to
stdout before the command runs, like a noisy login shell) and an optional `mode` file: `down` (no route: connection timed out),
`refused` (connection refused), `flaky:<n>` (refuses the first n connections, then works: a machine whose sshd is not up yet),
`hang` (never answers), `denied` (every key refused), `slow:<seconds>` (logs in, then the
command starts only after that long: a cold start of the member's Desktop Commander).
A target without a directory does not resolve.
What it emulates, because the fleet's security rests on it:
  * the identities ssh OFFERS are the `-i` key plus every `IdentityFile` of the ssh configuration in force (`-F <file>`; `-F
    /dev/null` is none; without `-F`, the owner's `$HOME/.ssh/config`, whose `Host` blocks match by glob), exactly like OpenSSH,
    where `IdentitiesOnly=yes` does NOT drop configured identity files. The first offered key found in the member's
    authorized_keys logs in; none found is `Permission denied (publickey)`. Nothing offered at all (the owner's plain access):
    the owner is let in;
  * HostName/Port/User/HostKeyAlias/ProxyJump come from `-o`/`-l`/`-p`/`-J`, then the configuration, then the target itself;
    the machine reached is `members/<HostName>`;
  * an authorized_keys entry with `command="..."` runs THAT command whatever the client asked for, the client's own command
    arriving in SSH_ORIGINAL_COMMAND; `restrict` is honoured by never allocating a pty (there is none anyway);
  * `StrictHostKeyChecking=yes` with `UserKnownHostsFile=<f>` needs the member's host key filed in <f> under the target;
  * `-G` prints what the real one resolves for the target (an empty `$FAKE_FLEET_ROOT/g_fails` file makes it fail, like a broken
    ssh configuration);
  * every invocation's argv is appended as one JSON line to $FAKE_FLEET_ROOT/ssh.log; every ssh-keyscan's host as a line of
    $FAKE_FLEET_ROOT/keyscan.log.
The command runs with the member's HOME and PATH (`<member bin>:/usr/bin:/bin`), stdin/stdout/stderr passed straight through.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import NoReturn

VALUE_OPTIONS = set("bcDEeFIiJLlmOopQRSWw")


def _take(argv: list[str], index: int, options: dict[str, str]) -> int:
    """Read the option with a value at argv[index]; the index after it."""
    word = argv[index]
    value = word[2:] or argv[index + 1]
    if word[1] == "o":
        key, _, setting = value.partition("=")
        options[key] = setting
    else:
        options["-" + word[1]] = value
    return index + (1 if word[2:] else 2)


def parse(argv: list[str]) -> tuple[dict[str, str], list[str], str, list[str]]:
    """(-o options, flags and other values as seen, target, remote command words)."""
    options: dict[str, str] = {}
    seen: list[str] = []
    index = 0
    while index < len(argv) and argv[index] != "--" and argv[index].startswith("-") and argv[index] != "-":
        seen.append(argv[index][1])
        index = _take(argv, index, options) if argv[index][1] in VALUE_OPTIONS else index + 1
    index += argv[index : index + 1] == ["--"]
    return options, seen, argv[index], argv[index + 1 :]


def fail(message: str, code: int = 255) -> NoReturn:
    sys.stderr.write(message + "\n")
    sys.exit(code)


def blob(text: str) -> str | None:
    found = re.search(r"\bssh-ed25519 ([A-Za-z0-9+/=]+)", text)
    return found.group(1) if found else None


def delay_by_mode(member: Path) -> None:
    """`slow:<seconds>`: a member whose Desktop Commander takes that long to answer once logged in (a cold node start)."""
    mode = (member / "mode").read_text().strip() if (member / "mode").exists() else "ok"
    if mode.startswith("slow:"):
        time.sleep(float(mode.removeprefix("slow:")))


def refuse_by_mode(member: Path, target: str) -> None:
    """The member's `mode` file: a machine that is down, unreachable or never answers."""
    mode = (member / "mode").read_text().strip() if (member / "mode").exists() else "ok"
    if mode == "down":
        fail(f"ssh: connect to host {target} port 22: Connection timed out")
    if mode == "hang":
        time.sleep(60)  # a black hole: neither an answer nor a refusal
    if mode == "refused":
        fail(f"ssh: connect to host {target} port 22: Connection refused")
    if mode.startswith("flaky:"):  # sshd that is not up yet: the first N connections are refused, the next ones work
        counter = member / "flaky_refused"
        refused = int(counter.read_text()) if counter.exists() else 0
        if refused < int(mode.removeprefix("flaky:")):
            counter.write_text(str(refused + 1))
            fail(f"ssh: connect to host {target} port 22: Connection refused")


def read_config(path: Path | None, target: str) -> dict[str, list[str]]:
    """The values (lowercase key -> every value, in file order) the `Host` blocks matching `target` give; no file: none."""
    values: dict[str, list[str]] = {}
    if path is None or not path.is_file():
        return values
    active = True
    for raw in path.read_text().splitlines():
        words = raw.split(None, 1)
        if len(words) < 2 or words[0].startswith("#"):
            continue
        key, value = words[0].lower(), words[1].strip()
        if key == "host":
            active = any(fnmatch.fnmatch(target, pattern) for pattern in value.split())
        elif active:
            values.setdefault(key, []).append(value)
    return values


def config_file(options: dict[str, str]) -> Path | None:
    given = options.get("-F")
    if given is not None:
        return None if given == "/dev/null" else Path(given)
    return Path(os.environ["HOME"]) / ".ssh" / "config"


def resolve(options: dict[str, str], target: str) -> dict[str, list[str]]:
    """What ssh settles for `target`: the command line first, then the configuration, then the target itself."""
    found = read_config(config_file(options), target)
    for key, option in (("user", "-l"), ("port", "-p"), ("proxyjump", "-J")):
        if option in options:
            found[key] = [options[option]]
    for key in ("HostName", "HostKeyAlias", "ProxyCommand"):
        if key in options:
            found[key.lower()] = [options[key]]
    found.setdefault("hostname", [target])
    found.setdefault("user", ["ultra"])
    found.setdefault("port", ["22"])
    return found


def known_hosts_name(resolved: dict[str, list[str]]) -> str:
    """The name ssh looks the host key up under: a HostKeyAlias as is, else the host (in brackets with its port when not 22)."""
    if resolved.get("hostkeyalias"):
        return resolved["hostkeyalias"][0]
    name, port = resolved["hostname"][0], resolved["port"][0]
    return name if port == "22" else f"[{name}]:{port}"


def print_resolved(resolved: dict[str, list[str]], options: dict[str, str]) -> None:
    """`ssh -G`: one `key value` line per setting."""
    if (Path(os.environ["FAKE_FLEET_ROOT"]) / "g_fails").exists():
        fail("ssh: Bad configuration option", 255)
    shown = {key: values for key, values in resolved.items() if key != "identityfile"}
    for key, values in shown.items():
        for value in values:
            sys.stdout.write(f"{key} {value}\n")
    for identity in offered_identities(resolved, options):
        sys.stdout.write(f"identityfile {identity}\n")
    if "userknownhostsfile" not in shown:
        sys.stdout.write("userknownhostsfile ~/.ssh/known_hosts ~/.ssh/known_hosts2\n")


def offered_identities(resolved: dict[str, list[str]], options: dict[str, str]) -> list[str]:
    """The private keys ssh would offer: `-i` and every `IdentityFile` in force (`IdentitiesOnly` does not remove the latter)."""
    given = [options["-i"]] if "-i" in options else []
    return given + [str(Path(path.replace("~", os.environ["HOME"], 1))) for path in resolved.get("identityfile", [])]


def check_host_key(member: Path, name: str, options: dict[str, str]) -> None:
    if options.get("StrictHostKeyChecking") != "yes":
        return
    # ssh splits the value on whitespace (several files); a path with spaces has to be in double quotes.
    files = shlex.split(options.get("UserKnownHostsFile", ""))
    offered = blob((member / "host_key.pub").read_text())
    known: set[str | None] = set()
    for file in files:
        listed = subprocess.run(["ssh-keygen", "-F", name, "-f", file], capture_output=True, text=True, check=False).stdout
        known |= {blob(line) for line in listed.splitlines()}
    if not files or offered not in known:
        fail("Host key verification failed.")


def hop_name(spec: str) -> str:
    """The host a jump spec `[ssh://][user@]host[:port]` names."""
    name = spec.removeprefix("ssh://").rpartition("@")[2]
    return name.rpartition(":")[0] if name.count(":") == 1 else name


def check_jumps(root: Path, resolved: dict[str, list[str]], options: dict[str, str]) -> None:
    """The hops in front of the member, resolved like OpenSSH does. `-J`/ProxyJump spawn `ssh -F <the same -F> ... <jump>`, so
    with `-F /dev/null` an alias has no configuration; a ProxyCommand is the command it says: its own options, so no `-F` is the
    owner's ~/.ssh/config. A hop that does not resolve to a machine fails like the real one."""
    hops: list[tuple[str, Path | None]] = []
    if resolved.get("proxyjump", ["none"])[0] != "none":
        hops += [(spec, config_file(options)) for spec in resolved["proxyjump"][0].split(",")]
    if resolved.get("proxycommand", ["none"])[0] != "none":
        inner_options, _, inner_target, _ = parse(shlex.split(resolved["proxycommand"][0])[1:])
        specs = [*inner_options.get("-J", "").split(","), inner_target] if "-J" in inner_options else [inner_target]
        hops += [(spec, config_file(inner_options)) for spec in specs if spec != "%h"]
    for spec, config in hops:
        name = hop_name(spec)
        reached = read_config(config, name).get("hostname", [name])[0]
        if not (root / "members" / reached).is_dir():
            fail(f"ssh: Could not resolve hostname {name}: Name or service not known")


def forced_command(home: Path, target: str, identities: list[str]) -> str | None:
    """Authenticate the first of `identities` (private key paths) that authorized_keys holds; the command its entry forces, if
    any. No identity at all is the owner's own access: let in, unrestricted."""
    if not identities:
        return None
    authorized = home / ".ssh" / "authorized_keys"
    lines = authorized.read_text().splitlines() if authorized.exists() else []
    for identity in identities:
        match = authorizing_line(lines, Path(identity + ".pub"))
        if match is not None:
            command = re.match(r'^(?:[a-z-]+(?:="[^"]*")?,)*command="([^"]*)"', match)
            return command.group(1) if command else None
    fail(f"ultra@{target}: Permission denied (publickey).")


def authorizing_line(lines: list[str], public: Path) -> str | None:
    """The authorized_keys line that holds the key in `public`, if both exist."""
    wanted = blob(public.read_text()) if public.exists() else None
    return next((line for line in lines if wanted is not None and blob(line) == wanted), None)


def keyscan(root: Path, host: str) -> None:
    with (root / "keyscan.log").open("a", encoding="utf-8") as log:
        log.write(host + "\n")
    key = root / "members" / host / "host_key.pub"
    if key.exists():
        sys.stdout.write(f"{host} {key.read_text().strip()}\n")


def main() -> None:
    root = Path(os.environ["FAKE_FLEET_ROOT"])
    argv = sys.argv[1:]
    if os.environ.get("FAKE_AS") == "ssh-keyscan":
        keyscan(root, argv[-1])
        return
    options, flags, target, remote = parse(argv)
    with (root / "ssh.log").open("a", encoding="utf-8") as log:
        log.write(json.dumps({"argv": argv, "target": target, "options": options}) + "\n")
    resolved = resolve(options, target)
    if "G" in flags:
        print_resolved(resolved, options)
        return
    check_jumps(root, resolved, options)
    reached = resolved["hostname"][0]
    member = root / "members" / reached
    if not member.is_dir():
        fail(f"ssh: Could not resolve hostname {reached}: Name or service not known")
    refuse_by_mode(member, reached)
    check_host_key(member, known_hosts_name(resolved), options)
    if (member / "mode").exists() and (member / "mode").read_text().strip() == "denied":
        fail(f"ultra@{target}: Permission denied (publickey,password).")
    home = member / "home"
    forced = forced_command(home, reached, offered_identities(resolved, options))
    delay_by_mode(member)
    env = {**os.environ, "HOME": str(home), "PATH": f"{member / 'bin'}:/usr/bin:/bin", "FAKE_SSH_TARGET": target}
    if forced is not None:
        env["SSH_ORIGINAL_COMMAND"] = " ".join(remote)
    to_run = forced if forced is not None else " ".join(remote)
    if not to_run:
        fail("PTY allocation request failed (no command)", 1)
    if (member / "banner").exists():  # what a noisy login shell (.bashrc, motd) writes to stdout before the command's own bytes
        sys.stdout.write((member / "banner").read_text())
        sys.stdout.flush()
    os.chdir(home)
    os.execve("/bin/sh", ["sh", "-c", to_run], env)


if __name__ == "__main__":
    main()
