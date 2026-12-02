"""fleet.toml: the machines a hub reaches (the hub itself is the implicit member `local`) and where the fleet's own files live.

WHAT: `FleetConfig` is the list of members plus the session timings; `config_path()` / `fleet_dir()` say where the file, the hub's
dedicated ssh key, the fleet known_hosts and the probe cache live (all under the chatgpt target's config directory, so one
`computer chatgpt` directory holds everything a hub owns).
HOW IT IS REACHED: `computer chatgpt fleet add|remove|...` edit it; `computer mcp serve` reads it on every tools/list and call
(mtime-checked), so a member added while the hub runs is routable within a second (the connector's public tools/list needs the
bridge restarted to show it, README).
INVARIANTS: an absent or empty file means "no fleet": nothing else in the program changes behaviour. A member name or ssh target
that could be read as an ssh option (leading `-`) or carry whitespace is refused, because both end up in an ssh argv and in an
authorized_keys line.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path

from agenttools_errors import ConfigError, UsageError

from computerlib.fileio import atomic_write
from computerlib.jsonvalue import as_dict
from computerlib.paths import config_home
from computerlib.tomlquote import quote

LOCAL = "local"
MEMBER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
SSH_TARGET = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.@:%-]{0,254}$")
SSH_USER = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,31}$")
COMPUTER_COMMAND = re.compile(r"^[A-Za-z0-9_./+@-]{1,200}$")

DEFAULT_CALL_TIMEOUT = 600.0
DEFAULT_CONNECT_TIMEOUT = 20.0
DEFAULT_CONNECT_RETRY_SECONDS = 60.0
# Below this a retry never begins (session._MIN_ATTEMPT plus the first pause leave no room for one): the setting would be 0 in all
# but name, so it is refused instead.
MIN_CONNECT_RETRY_SECONDS = 10.0
# The connector cuts a request at about 100 s (hub._MAX_ROUND_SECONDS keeps list_machines under it too): a call still waiting to
# start its machine's session after that would run its command for a caller that was already told it failed.
MAX_CONNECT_RETRY_SECONDS = 80.0
MAX_SECONDS = 86400.0  # one day: far beyond any call, far below what `Event.wait` accepts
DEFAULT_IDLE_SECONDS = 900
DEFAULT_MAX_OUTPUT = 1_000_000


@dataclass(frozen=True)
class Member:
    name: str
    ssh: str
    user: str = ""
    enabled: bool = True
    # How the member's forced command and the hub's fallback call it: a bare name (on the member's PATH) or the absolute path
    # `fleet install` found. A non-interactive ssh session often lacks ~/.local/bin, hence the absolute path.
    computer: str = "computer"
    note: str = ""
    # Seconds without a call before the hub closes this member's stdio session (frees the member's RAM); None: the fleet default.
    idle_seconds: int | None = None
    # Characters of tool output one call may return before the hub cuts it; None: the fleet default.
    max_output: int | None = None


@dataclass(frozen=True)
class FleetConfig:
    members: tuple[Member, ...] = ()
    call_timeout: float = DEFAULT_CALL_TIMEOUT
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT
    # How long a call keeps retrying a member that is not reachable yet (a machine that is still booting, a network that is not up
    # yet) before it reports the member down; 0 tries once.
    connect_retry_seconds: float = DEFAULT_CONNECT_RETRY_SECONDS
    idle_seconds: int = DEFAULT_IDLE_SECONDS
    max_output: int = DEFAULT_MAX_OUTPUT

    def member(self, name: str) -> Member | None:
        return next((m for m in self.members if m.name == name), None)

    def names(self) -> list[str]:
        return [m.name for m in self.members]

    def idle_for(self, member: Member) -> int:
        return self.idle_seconds if member.idle_seconds is None else member.idle_seconds

    def output_cap_for(self, member: Member) -> int:
        return self.max_output if member.max_output is None else member.max_output


def fleet_root() -> Path:
    return config_home() / "computer" / "chatgpt"


def config_path() -> Path:
    return fleet_root() / "fleet.toml"


def fleet_dir() -> Path:
    """The hub's dedicated ssh key, the fleet known_hosts and the probe cache."""
    return fleet_root() / "fleet"


def validate_member(member: Member) -> Member:
    if member.name == LOCAL:
        raise UsageError(
            what=f"{LOCAL!r} cannot name a member",
            why="`local` is the hub itself, the default of every tool's `machine` parameter",
            fix="choose another name",
        )
    if not MEMBER_NAME.match(member.name):
        raise UsageError(
            what=f"{member.name!r} is not a usable machine name",
            why="a name is 1-32 letters, digits, '_' or '-', starting with a letter or digit (it is shown to the model and is "
            "the value of the `machine` parameter)",
            fix="use a short name such as the machine's hostname",
        )
    if not SSH_TARGET.match(member.ssh):
        raise UsageError(
            what=f"{member.ssh!r} is not a usable ssh target",
            why="an ssh host or alias is letters, digits and `_ . @ : % -`, not starting with '-' (ssh takes that for an option)",
            fix="give a host name, an address or an alias from ~/.ssh/config",
        )
    if member.user and not SSH_USER.match(member.user):
        raise UsageError(
            what=f"{member.user!r} is not a usable ssh user", why="a user name has no spaces or '@'", fix="fix --user"
        )
    if not COMPUTER_COMMAND.match(member.computer):
        raise UsageError(
            what=f"{member.computer!r} is not a usable `computer` command",
            why="it must be a plain name or path (letters, digits, `_ . / + @ -`): it is written into an authorized_keys line",
            fix="give the absolute path of `computer` on that machine, e.g. /home/ultra/.local/bin/computer",
        )
    for label, value in (("idle_seconds", member.idle_seconds), ("max_output", member.max_output)):
        if value is not None and value < 0:
            raise UsageError(
                what=f"{label} of {member.name} is negative", why="it counts seconds or characters", fix="use 0 or more"
            )
    return member


def _text(raw: dict[str, object], key: str, default: str, where: str) -> str:
    value = raw.get(key, default)
    if not isinstance(value, str):
        raise ConfigError(what=f"{where}: {key} must be a string", why=f"got {value!r}", fix=f"fix {config_path()}")
    return value


def _count(raw: dict[str, object], key: str, where: str) -> int | None:
    value = raw.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(what=f"{where}: {key} must be a whole number", why=f"got {value!r}", fix=f"fix {config_path()}")
    if value < 0:
        raise ConfigError(
            what=f"{where}: {key} must be 0 or more",
            why=f"got {value!r}; it counts seconds or characters",
            fix=f"fix {config_path()}",
        )
    return value


def _seconds(
    raw: dict[str, object],
    key: str,
    default: float,
    where: str,
    *,
    zero_ok: bool = False,
    lowest: float = 0.0,
    upper: float = MAX_SECONDS,
) -> float:
    value = raw.get(key, default)
    # The bound keeps every value safe for `Event.wait`, which raises OverflowError past `threading.TIMEOUT_MAX` and ValueError
    # for nan; a TOML file may spell inf and nan.
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not ((zero_ok and value == 0) or (value >= lowest if lowest > 0 else value > 0))
        or not value <= upper
    ):
        if lowest > 0:
            floor = f"{'0 (off) or ' if zero_ok else ''}{lowest:g} or more"
        else:
            floor = "0 or more" if zero_ok else "above 0"
        raise ConfigError(
            what=f"{where}: {key} must be a number of seconds {floor} and at most {upper:g}",
            why=f"got {value!r}",
            fix=f"fix {config_path()}",
        )
    return float(value)


_MEMBER_KEYS = frozenset({"ssh", "user", "enabled", "computer", "note", "idle_seconds", "max_output"})
_SETTING_KEYS = frozenset({"call_timeout", "connect_timeout", "connect_retry_seconds", "idle_seconds", "max_output"})


def parse(text: str) -> FleetConfig:
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(what="fleet.toml is not valid TOML", why=str(error), fix=f"fix or delete {config_path()}") from error
    unknown = sorted(set(raw) - {"settings", "members"})
    if unknown:
        raise ConfigError(
            what=f"unknown table(s) {', '.join(unknown)} in fleet.toml",
            why="fleet.toml has [settings] and one [members.<name>] table per machine",
            fix=f"remove them from {config_path()}",
        )
    settings = as_dict(raw.get("settings"))
    bad = sorted(set(settings) - _SETTING_KEYS)
    if bad:
        raise ConfigError(
            what=f"unknown setting(s) {', '.join(bad)} in fleet.toml [settings]",
            why=f"known: {', '.join(sorted(_SETTING_KEYS))}",
            fix=f"remove them from {config_path()}",
        )
    members: list[Member] = []
    for name, table in as_dict(raw.get("members")).items():
        entry = as_dict(table)
        extra = sorted(set(entry) - _MEMBER_KEYS)
        if extra:
            raise ConfigError(
                what=f"unknown key(s) {', '.join(extra)} for member {name} in fleet.toml",
                why=f"known: {', '.join(sorted(_MEMBER_KEYS))}",
                fix=f"remove them from {config_path()}",
            )
        where = f"member {name}"
        enabled = entry.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ConfigError(what=f"{where}: enabled must be true or false", why=f"got {enabled!r}", fix=f"fix {config_path()}")
        ssh = _text(entry, "ssh", "", where)
        if not ssh:
            raise ConfigError(
                what=f"{where} has no ssh target", why='every member needs `ssh = "<host or alias>"`', fix=f"fix {config_path()}"
            )
        member = Member(
            name=name,
            ssh=ssh,
            user=_text(entry, "user", "", where),
            enabled=enabled,
            computer=_text(entry, "computer", "computer", where),
            note=_text(entry, "note", "", where),
            idle_seconds=_count(entry, "idle_seconds", where),
            max_output=_count(entry, "max_output", where),
        )
        try:
            members.append(validate_member(member))
        except (
            UsageError
        ) as refused:  # the validator also serves `fleet add` arguments; an entry read from the file is a file error
            raise ConfigError(
                what=f"{where} in fleet.toml: {refused.what}", why=refused.why, fix=f"fix {config_path()}"
            ) from refused
    idle = _count(settings, "idle_seconds", "[settings]")
    cap = _count(settings, "max_output", "[settings]")
    return FleetConfig(
        members=tuple(members),
        call_timeout=_seconds(settings, "call_timeout", DEFAULT_CALL_TIMEOUT, "[settings]"),
        connect_timeout=_seconds(settings, "connect_timeout", DEFAULT_CONNECT_TIMEOUT, "[settings]"),
        connect_retry_seconds=_seconds(
            settings,
            "connect_retry_seconds",
            DEFAULT_CONNECT_RETRY_SECONDS,
            "[settings]",
            zero_ok=True,
            lowest=MIN_CONNECT_RETRY_SECONDS,
            upper=MAX_CONNECT_RETRY_SECONDS,
        ),
        idle_seconds=DEFAULT_IDLE_SECONDS if idle is None else idle,
        max_output=DEFAULT_MAX_OUTPUT if cap is None else cap,
    )


def render(config: FleetConfig) -> str:
    lines = [
        "# computer chatgpt fleet: the machines this hub reaches over ssh (`computer chatgpt fleet add|remove|list|status`).",
        "# The hub itself is the member `local` and is not listed here.",
        "",
        "[settings]",
        f"call_timeout = {config.call_timeout:g}",
        f"connect_timeout = {config.connect_timeout:g}",
        # Only when set: a 0.6.1 hub that hot-reloads this file refuses a setting it does not know.
        *(
            [f"connect_retry_seconds = {config.connect_retry_seconds:g}"]
            if config.connect_retry_seconds != DEFAULT_CONNECT_RETRY_SECONDS
            else []
        ),
        f"idle_seconds = {config.idle_seconds}",
        f"max_output = {config.max_output}",
    ]
    for member in sorted(config.members, key=lambda m: m.name):
        lines += ["", f"[members.{member.name}]", f"ssh = {quote(member.ssh)}"]
        if member.user:
            lines.append(f"user = {quote(member.user)}")
        if not member.enabled:
            lines.append("enabled = false")
        if member.computer != "computer":
            lines.append(f"computer = {quote(member.computer)}")
        if member.note:
            lines.append(f"note = {quote(member.note)}")
        if member.idle_seconds is not None:
            lines.append(f"idle_seconds = {member.idle_seconds}")
        if member.max_output is not None:
            lines.append(f"max_output = {member.max_output}")
    return "\n".join(lines) + "\n"


def load(path: Path | None = None) -> FleetConfig:
    """The fleet, or an empty one when there is no file (a machine that is not a hub)."""
    target = path or config_path()
    if not target.exists():
        return FleetConfig()
    return parse(target.read_text(encoding="utf-8"))


def save(config: FleetConfig, path: Path | None = None) -> Path:
    target = path or config_path()
    atomic_write(target, render(config), mode=0o600)
    return target


def with_member(config: FleetConfig, member: Member) -> FleetConfig:
    validate_member(member)
    others = tuple(m for m in config.members if m.name != member.name)
    return replace(config, members=(*others, member))


def without_member(config: FleetConfig, name: str) -> FleetConfig:
    if config.member(name) is None:
        raise UsageError(
            what=f"no member named {name!r}",
            why=f"the fleet has: {', '.join(config.names()) or 'no members'}",
            fix="`fleet list`",
        )
    return replace(config, members=tuple(m for m in config.members if m.name != name))
