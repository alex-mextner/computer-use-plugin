"""`computer chatgpt fleet`: make this machine a hub whose one connector reaches other machines too (#81).

Members are listed in fleet.toml next to the chatgpt config; the hub reaches each over ssh with ONE dedicated key and starts its
Desktop Commander on demand (no tunnel, no public URL, no connector, no long-running unit on a member). Subcommands: `add`,
`remove`, `list`, `status`, `install`, `doctor`. `computer mcp serve` reads the file within a second, but the connector's public
tools/list stays stale until the bridge is restarted (README, ticket #87). Nothing is written to a member without `--yes`, after
the exact authorized_keys line has been shown; the key is
authorised over the owner's own ssh access, never by guessing a password. The private key and the login password are never
printed.
`fleet add` on a member that exists changes only the flags given (user, computer path, idle time ... survive: the tool's own
remediation messages tell people to re-run it). A host key nobody has vouched for is pinned only by `--yes` AFTER an earlier run
showed its fingerprints, and only if they are still the ones the machine offers. Whatever a member reports about itself is
stripped of control characters before it reaches the terminal. `status` and `doctor` exit 3 when an ENABLED member is not online
or has drifted; a disabled member is listed, never contacted and not a failure.
"""

from __future__ import annotations

import argparse
import json
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace

from agenttools_errors import AgentToolError, NetworkError, UsageError

from computerlib import package_version
from computerlib.commandtree import Command
from computerlib.fleet import config as fleet_config
from computerlib.fleet import ssh
from computerlib.fleet import status as fleet_status
from computerlib.fleet.config import Member
from computerlib.fleet.session import DISABLED, ONLINE

_STATUS_COLUMNS = (
    "name",
    "state",
    "latency",
    "computer",
    "desktop commander",
    "host",
    "os / cpu",
    "free mem",
    "session rss",
    "write_pdf",
)


def _add_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("name", help="the machine's name as the model sees it (the `machine` value); not `local`")
    parser.add_argument("ssh_target", metavar="ssh-target", help="host name, address or ~/.ssh/config alias to reach it with")
    parser.description = (
        "On a member that already exists only the flags you give change; everything else (user, computer path, idle time, note, "
        "...) is kept, so re-running `fleet add NAME TARGET --yes` after a host key change is safe."
    )
    parser.add_argument("--user", help="ssh user (default for a new member: the one ssh_config gives the target)")
    parser.add_argument(
        "--computer",
        help="path of `computer` on the member (default `computer`; `fleet install` stores the absolute path)",
    )
    parser.add_argument("--note", help="a note shown as the reason while the machine is disabled")
    enabled = parser.add_mutually_exclusive_group()
    enabled.add_argument(
        "--disabled",
        dest="enabled",
        action="store_const",
        const=False,
        help="list the machine but never contact it (no host key scan either; offline for now)",
    )
    enabled.add_argument("--enabled", dest="enabled", action="store_const", const=True, help="contact the machine again")
    parser.add_argument(
        "--idle-seconds",
        type=int,
        help="close this member's session after this many idle seconds (0 never; default 900; use ~90 on small boards)",
    )
    parser.add_argument("--max-output", type=int, help="cut a call's text output at this many characters (default 1000000)")
    parser.add_argument("--install", action="store_true", help="after adding, run `fleet install` for it")
    parser.add_argument(
        "--yes",
        action="store_true",
        help=(
            "do what is shown: pin a host key whose fingerprints an EARLIER run of this command showed you (within 10 minutes, "
            "unchanged; a first run with --yes only shows them), and with --install change the member"
        ),
    )


def configure(parser: argparse.ArgumentParser) -> None:
    parser.set_defaults(_fleet_parser=parser)
    subs = parser.add_subparsers(dest="fleet_command", metavar="<subcommand>")

    def sub(name: str, help: str) -> argparse.ArgumentParser:
        child = subs.add_parser(name, help=help, description=help, allow_abbrev=False)
        child.set_defaults(_fleet=name)
        return child

    _add_flags(sub("add", "add (or update) a member and make the hub's ssh key and host key ready for it"))
    remove = sub("remove", "remove a member from fleet.toml; with --revoke also take the hub key off the member")
    remove.add_argument("name")
    remove.add_argument(
        "--revoke", action="store_true", help="also delete the hub key's line from the member's authorized_keys (needs --yes)"
    )
    remove.add_argument("--yes", action="store_true", help="do what is shown")
    listing = sub("list", "the members in fleet.toml with the last known state (no network)")
    listing.add_argument("--json", action="store_true", help="print one JSON object instead of text")
    status = sub(
        "status",
        "reachability, versions, latency and drift of every member (probes are cached for 30 s); exit 3 when an enabled member "
        "is not online or has drifted",
    )
    status.add_argument("--json", action="store_true", help="print one JSON object instead of text")
    status.add_argument("--refresh", action="store_true", help="probe now instead of using a cached probe")
    install = sub("install", "install the pinned computer and Desktop Commander on a member over ssh and authorise the hub key")
    install.add_argument("name")
    install.add_argument("--yes", action="store_true", help="make the changes shown (without it: a dry run that changes nothing)")
    doctor = sub("doctor", "check the hub key, host keys, fleet.toml and every member, with the fix for each problem")
    doctor.add_argument("--json", action="store_true", help="print one JSON object instead of text")


def _hub_comment() -> str:
    return f"{ssh.HUB_COMMENT_PREFIX}{socket.gethostname()}"


def _say(text: str = "") -> None:
    print(ssh.plain(text), flush=True)


def _member(name: str) -> Member:
    config = fleet_config.load()
    found = config.member(name)
    if found is None:
        raise UsageError(
            what=f"no member named {name!r}",
            why=f"fleet.toml has: {', '.join(config.names()) or 'no members'}",
            fix="`computer chatgpt fleet add <name> <ssh-target>`",
        )
    return found


# ---- add ------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class HostKeyOutcome:
    text: str
    trusted: bool  # the hub can now verify this member's host key (pinned before or by this run)


def _pin_host_keys(member: Member, *, trust_scan: bool) -> HostKeyOutcome:
    route = ssh.route_of(member)
    if ssh.host_keys_known(route):
        return HostKeyOutcome(f"host key of {route.key_name}: already pinned in the fleet known_hosts", True)
    owned = ssh.owner_host_keys(route)
    if owned:
        added = ssh.pin_host_keys(owned)
        return HostKeyOutcome(
            f"host key of {route.key_name}: pinned {added} key(s) your own ssh already trusts (from your known_hosts)", True
        )
    scanned = ssh.scan_host_keys(route)
    again = f"`computer chatgpt fleet add {member.name} {member.ssh} --yes`"
    if not scanned:
        return HostKeyOutcome(
            f"host key of {route.key_name}: could not be read (the machine is unreachable?); it stays pending-auth until it is "
            f"pinned: when it is up, run `computer chatgpt fleet add {member.name} {member.ssh}` to see its fingerprints, "
            "compare them with the machine's own, then run it again with --yes",
            False,
        )
    lines = [f"host key of {route.key_name}: not trusted anywhere yet; it offers"]
    lines += [f"    {fingerprint}" for fingerprint in ssh.fingerprints(scanned)]
    shown = ssh.entries_shown(member.name, route, scanned) if trust_scan else []
    if shown:
        ssh.pin_host_keys(shown)
        lines.append(
            "  pinned (--yes): an earlier run showed you these fingerprints. Compare them with the machine's own "
            "`ssh-keygen -lf /etc/ssh/ssh_host_*_key.pub`."
        )
        return HostKeyOutcome("\n".join(lines), True)
    ssh.remember_shown(member.name, route, scanned)  # what is on screen now is what the next `--yes` may pin
    if trust_scan:
        lines.append(
            "  NOT pinned: --yes pins only keys whose fingerprints an EARLIER run showed you (within 10 minutes), and no such "
            f"run showed these. Compare the fingerprints above with the machine's, then run {again} again."
        )
    else:
        lines.append(f"  NOT pinned: check these fingerprints on the machine, then re-run {again}")
    return HostKeyOutcome("\n".join(lines), False)


_FIELDS = ("ssh", "user", "computer", "note", "enabled", "idle_seconds", "max_output")


def _merged_member(args: argparse.Namespace, existing: Member | None) -> Member:
    """The member `fleet add` stores: a new one from the flags, or the existing one with only the given flags applied."""
    base = existing or Member(name=args.name, ssh=args.ssh_target)
    given = {
        "user": args.user,
        "computer": args.computer,
        "note": args.note,
        "enabled": args.enabled,
        "idle_seconds": args.idle_seconds,
        "max_output": args.max_output,
    }
    return fleet_config.validate_member(
        replace(base, ssh=args.ssh_target, **{key: value for key, value in given.items() if value is not None})
    )


def _update_summary(old: Member, new: Member) -> str:
    """What re-adding an existing member changed and what it left alone (only settings that are not the defaults)."""
    defaults = Member(name=new.name, ssh=new.ssh)
    changed = [
        f"{name}: {getattr(old, name)!r} -> {getattr(new, name)!r}"
        for name in _FIELDS
        if getattr(old, name) != getattr(new, name)
    ]
    kept = [
        f"{name}={getattr(new, name)!r}"
        for name in _FIELDS
        if getattr(old, name) == getattr(new, name) and getattr(new, name) != getattr(defaults, name)
    ]
    text = f"member {new.name} already existed: " + (f"changed {'; '.join(changed)}" if changed else "nothing changed")
    return text + (f"; kept {', '.join(kept)} (give the flag to change one)" if kept else "")


def run_add(args: argparse.Namespace) -> int:
    config = fleet_config.load()
    existing = config.member(args.name)
    member = _merged_member(args, existing)
    created = ssh.ensure_key(_hub_comment())
    path = fleet_config.save(fleet_config.with_member(config, member))
    fleet_status.forget(member.name)  # what was cached describes the member as it was before this change
    if existing is not None:
        _say(_update_summary(existing, member))
    _say(f"member {member.name} saved in {path} ({'enabled' if member.enabled else 'disabled'})")
    _say(f"hub ssh key: {'created' if created else 'exists'} at {ssh.key_path()} (private half stays there, mode 600)")
    _say(f"public key: {ssh.public_key()}")
    if member.enabled:
        host_keys = _pin_host_keys(member, trust_scan=args.yes)
    else:
        route = ssh.route_of(member)
        host_keys = HostKeyOutcome(
            f"host key of {route.key_name}: not read (the member is disabled and is never contacted); `fleet add "
            f"{member.name} {member.ssh} --enabled` brings it back",
            ssh.host_keys_known(route),
        )
    _say(host_keys.text)
    _say()
    _say("the line that lets this hub's key start Desktop Commander on the member and nothing else:")
    _say(f"  {ssh.authorized_line(member, ssh.public_key())}")
    if member.computer == "computer":
        _say("  (a bare `computer` must be on the member's non-interactive ssh PATH; `fleet install` writes the absolute path)")
    _say(
        f"`computer chatgpt fleet install {member.name} --yes` puts it there using your own ssh access "
        "(and installs what is missing)."
    )
    if args.install:
        if args.yes and not host_keys.trusted:
            raise UsageError(
                what=f"not installing on {member.name}: its host key is not trusted yet",
                why="--install --yes would change the machine over a connection whose host key nobody has vouched for",
                fix=f"run `computer chatgpt fleet add {member.name} {member.ssh}` to see the fingerprints, compare them with the "
                "machine's own, then `fleet add ... --install --yes` (or connect once with plain `ssh` yourself)",
            )
        _say()
        return _install(member, args.yes)
    return 0


# ---- remove ---------------------------------------------------------------------------------------------------------------


def _hub_public_key(member: Member) -> str:
    """The hub's public key, derived from the private one when only that is left (as `ensure_key` does); never a new key."""
    if not ssh.public_key_path().exists():
        if not ssh.key_path().exists():
            raise UsageError(
                what=f"cannot tell which authorized_keys line on {member.name} is the hub's",
                why=f"neither {ssh.public_key_path()} nor {ssh.key_path()} exists",
                fix="delete by hand the line on the member whose forced command is `computer mcp serve --local-only` and whose "
                "comment is `computer-fleet-hub@<this host>`",
            )
        ssh.ensure_key(_hub_comment())
    return ssh.public_key()


def _revoke(member: Member, public: str) -> str:
    """Take the hub's key `public` off `member` over the owner's ssh, and the lines this hub made for an earlier key of its own
    (a replaced key); what happened, as a sentence. Writes only if there is something to take."""
    existing = ssh.read_authorized_keys(member)
    lines = ssh.hub_key_lines(existing, public)
    if not lines:
        return f"hub key was not authorised on {member.name}"
    ssh.write_authorized_keys(member, ssh.drop_authorized_key(existing, public))
    earlier = sum(public.split()[1] not in line for line in lines)
    return f"hub key revoked on {member.name}: removed {len(lines)} line(s)" + (
        f", {earlier} of them for an earlier hub key" if earlier else ""
    )


def run_remove(args: argparse.Namespace) -> int:
    member = _member(args.name)
    if args.revoke and not args.yes:
        _say(f"would delete the hub key's line from authorized_keys on {member.name} ({member.ssh}); re-run with --yes")
        return 0
    # The member leaves fleet.toml whatever happens to the revoke: a machine that cannot be reached must not stay in the fleet.
    fleet_config.save(fleet_config.without_member(fleet_config.load(), args.name))
    fleet_status.forget(member.name)
    _say(f"member {member.name} removed from fleet.toml")
    if not args.revoke:
        _say(
            f"its authorized_keys on {member.ssh} still lists the hub key: `fleet remove {member.name} --revoke --yes` removes it"
        )
        return 0
    public = _hub_public_key(member)
    try:
        _say(_revoke(member, public))
    except AgentToolError as failure:
        raise NetworkError(
            what=f"the hub key is STILL authorised on {member.name} (the member is already removed from fleet.toml)",
            why=ssh.plain(f"{failure.what}: {failure.why}"),
            fix=f"delete the hub key's line from ~/.ssh/authorized_keys on {member.ssh} by hand, or `fleet add {member.name} "
            f"{member.ssh}` and `fleet remove {member.name} --revoke --yes` again once it is reachable",
        ) from failure
    return 0


# ---- list / status --------------------------------------------------------------------------------------------------------


def _row(status: fleet_status.MemberStatus, member: Member) -> list[str]:
    age = f" ({max(0, round(time.time() - status.checked_at))} s ago)" if status.checked_at else ""
    cells = [
        member.name,
        status.state + age,
        f"{status.latency_ms} ms" if status.latency_ms is not None else "-",
        status.computer_version or "-",
        status.dc_version or "-",
        status.hostname or "-",
        f"{status.os or '-'} / {status.arch or '-'}",
        f"{status.mem_available_mb} MB" if status.mem_available_mb is not None else "-",
        f"{status.rss_mb} MB" if status.rss_mb is not None else "-",
        (status.write_pdf or "-").split(":")[0],
    ]
    return [ssh.plain(cell) for cell in cells]  # a member's own words: the column widths are measured on what is shown


def _table(rows: list[list[str]]) -> list[str]:
    rows = [list(_STATUS_COLUMNS), *rows]
    widths = [max(len(row[i]) for row in rows) for i in range(len(_STATUS_COLUMNS))]
    return ["  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip() for row in rows]


def _status_dict(status: fleet_status.MemberStatus, member: Member) -> dict[str, object]:
    return {**asdict(status), "online": status.online, "ssh": member.ssh, "enabled": member.enabled, "drift": list(status.drift)}


def member_statuses(members: tuple[Member, ...], *, refresh: bool) -> list[fleet_status.MemberStatus]:
    """One status per member: the cached probe when it is under 30 s old (and `refresh` is off), else a new probe, in parallel."""
    config = fleet_config.load()
    cache = fleet_status.load_cache()
    now = time.time()

    def one(member: Member) -> fleet_status.MemberStatus:
        cached = cache.get(member.name)
        if not member.enabled:
            return fleet_status.disabled(member, now)
        if (
            not refresh
            and cached is not None
            and cached.state != DISABLED
            and now - cached.checked_at < fleet_status.CACHE_MAX_AGE
        ):
            return cached
        return fleet_status.probe(member, config.connect_timeout, cached)

    if not members:
        return []
    with ThreadPoolExecutor(max_workers=len(members)) as pool:
        found = list(pool.map(one, members))
    fleet_status.record(*found)
    return found


def _details(s: fleet_status.MemberStatus) -> list[str]:
    """The lines under the table for one member: why it is not online, how it drifted, what write_pdf cannot do."""
    lines = [f"  {s.name}: {s.reason}"] if s.reason else []
    lines += [
        f"  {s.name}: DRIFT {note}; `computer chatgpt fleet install {s.name} --yes` brings it to the hub's release"
        for note in s.drift
    ]
    if s.write_pdf and s.write_pdf != "ok":
        lines.append(f"  {s.name}: write_pdf {s.write_pdf}")
    return lines


def _healthy(statuses: list[fleet_status.MemberStatus]) -> bool:
    """Exit 0 only when every ENABLED member is online and in step with the hub; a disabled member was switched off on purpose."""
    return all(s.state in (ONLINE, DISABLED) and not (s.state == ONLINE and s.drift) for s in statuses)


def _print_table(statuses: list[fleet_status.MemberStatus], by_name: dict[str, Member]) -> None:
    for line in _table([_row(s, by_name[s.name]) for s in statuses]):
        _say(line)
    for s in statuses:
        for line in _details(s):
            _say(line)


def report_statuses(statuses: list[fleet_status.MemberStatus], members: tuple[Member, ...], *, as_json: bool) -> int:
    by_name = {m.name: m for m in members}
    healthy = _healthy(statuses)
    if as_json:
        print(json.dumps({"healthy": healthy, "members": [_status_dict(s, by_name[s.name]) for s in statuses]}, indent=2))
    elif statuses:
        _print_table(statuses, by_name)
    else:
        _say("no members: add one with `computer chatgpt fleet add <name> <ssh-target>`")
    return 0 if healthy else 3


def run_list(args: argparse.Namespace) -> int:
    config = fleet_config.load()
    cache = fleet_status.load_cache()
    members = config.members
    statuses = [cache.get(m.name) or fleet_status.MemberStatus(name=m.name, state="unknown") for m in members]
    statuses = [fleet_status.disabled(m, time.time()) if not m.enabled else s for m, s in zip(members, statuses, strict=True)]
    if args.json:
        print(json.dumps({"members": [_status_dict(s, m) for s, m in zip(statuses, members, strict=True)]}, indent=2))
        return 0
    if not members:
        _say("no members: add one with `computer chatgpt fleet add <name> <ssh-target>`")
        return 0
    _say("local  (this machine, always present)")
    for member, status in zip(members, statuses, strict=True):
        user = f"{member.user}@" if member.user else ""
        _say(f"{member.name}  {user}{member.ssh}  {status.state}  computer={member.computer}")
    _say("`computer chatgpt fleet status` probes them")
    return 0


def run_status(args: argparse.Namespace) -> int:
    members = fleet_config.load().members
    return report_statuses(member_statuses(members, refresh=args.refresh), members, as_json=args.json)


# ---- install --------------------------------------------------------------------------------------------------------------


def _install(member: Member, yes: bool) -> int:
    from computerlib.fleet import install  # lazily: only this subcommand needs it

    ssh.ensure_key(_hub_comment())
    route = ssh.route_of(member)
    ssh.pin_host_keys(ssh.owner_host_keys(route))
    report = install.install_member(member, hub_version=package_version(), yes=yes, say=_say)
    # A host the owner accepted at ssh's own prompt DURING the run was not in their known_hosts before it: pin it now, or the
    # check over the hub key below would end as a confusing pending-auth.
    accepted = ssh.pin_host_keys(ssh.owner_host_keys(route))
    if accepted:
        _say(f"host key of {route.key_name}: pinned {accepted} key(s) your own ssh accepted during this run")
    if report is None:
        _say("nothing was changed (dry run): re-run with --yes")
        return 0
    updated = replace(
        member,
        computer=report.computer_path,
        idle_seconds=member.idle_seconds if member.idle_seconds is not None else report.suggested_idle_seconds,
    )
    fleet_config.save(fleet_config.with_member(fleet_config.load(), updated))
    for action in report.actions:
        _say(f"  {action}")
    for warning in report.warnings:
        _say(f"  warning: {warning}")
    _say(f"verifying over the hub key: `ssh {member.ssh} {report.computer_path} mcp serve --local-only`")
    found = fleet_status.probe(updated, fleet_config.load().connect_timeout, None)
    fleet_status.record(found)
    for line in _table([_row(found, updated)]):
        _say(line)
    if found.state != ONLINE:
        _say(f"  {found.reason}")
        if not ssh.host_keys_known(route):
            _say(
                f"  the hub has no pinned host key for {route.key_name} (your own ssh did not record one in a known_hosts file): "
                f"run `computer chatgpt fleet add {member.name} {member.ssh}`, compare the fingerprints it shows with the "
                "machine's own, then run it again with --yes"
            )
        return 3
    return 0


def run_install(args: argparse.Namespace) -> int:
    return _install(_member(args.name), args.yes)


# ---- doctor ---------------------------------------------------------------------------------------------------------------


def _key_problems(config: fleet_config.FleetConfig) -> list[tuple[str, str]]:
    key = ssh.key_path()
    add = "`computer chatgpt fleet add <name> <ssh-target>`"
    found: list[tuple[str, str]] = []
    if not config.members:
        found.append(("fleet.toml has no members: the hub serves only itself", add))
    if config.members and not key.exists():
        found.append((f"the hub ssh key {key} is missing", f"{add} creates it"))
    elif key.exists() and key.stat().st_mode & 0o077:
        found.append((f"{key} is readable by others (mode {key.stat().st_mode & 0o777:o})", f"chmod 600 {key}"))
    if key.exists() and not ssh.public_key_path().exists():
        found.append((f"{ssh.public_key_path()} is missing", f"{add} derives it again"))
    return found


def _member_problems(member: Member, status: fleet_status.MemberStatus) -> list[tuple[str, str]]:
    install = f"`computer chatgpt fleet install {member.name} --yes`"
    found: list[tuple[str, str]] = []
    if member.enabled and not ssh.host_keys_known(ssh.route_of(member)):
        found.append(
            (
                f"{member.name}: its host key is not pinned in {ssh.known_hosts_path()}",
                f"`computer chatgpt fleet add {member.name} {member.ssh}` (shows its fingerprints), then again with --yes",
            )
        )
    if status.state not in (ONLINE, DISABLED):
        found.append((f"{member.name}: {status.state}: {status.reason}", f"{install} or fix the network"))
    found += [(f"{member.name}: {note}", install) for note in status.drift]
    return found


def run_doctor(args: argparse.Namespace) -> int:
    config = fleet_config.load()
    problems = _key_problems(config)
    for member, status in zip(config.members, member_statuses(config.members, refresh=True), strict=True):
        problems += _member_problems(member, status)
    if args.json:
        print(json.dumps({"ok": not problems, "problems": [{"what": w, "fix": f} for w, f in problems]}, indent=2))
    elif problems:
        for what, fix in problems:
            _say(f"problem: {what}\n  fix: {fix}")
    else:
        _say(f"fleet healthy: {len(config.members)} member(s), hub key {ssh.key_path()}")
    return 0 if not problems else 3


_RUNNERS = {
    "add": run_add,
    "remove": run_remove,
    "list": run_list,
    "status": run_status,
    "install": run_install,
    "doctor": run_doctor,
}


def run(args: argparse.Namespace) -> int:
    chosen = getattr(args, "_fleet", None)
    if chosen is None:
        parser: object = getattr(args, "_fleet_parser", None)
        if isinstance(parser, argparse.ArgumentParser):
            parser.print_help()
        return 0
    return _RUNNERS[chosen](args)


COMMAND = Command(
    name="fleet",
    help="one connector, many machines: add, remove, list, status, install and doctor for the members this hub reaches over ssh",
    run=run,
    configure=configure,
)
