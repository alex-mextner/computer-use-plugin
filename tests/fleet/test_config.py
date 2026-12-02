"""fleet.toml: what is accepted, what is refused (a name or target ends up in an ssh argv and an authorized_keys line), and that a
saved file reads back as it was."""

from __future__ import annotations

from pathlib import Path

import pytest
from agenttools_errors import ConfigError, UsageError

from computerlib.fleet import config
from computerlib.fleet.config import FleetConfig, Member

SAMPLE = """
[settings]
call_timeout = 120
idle_seconds = 60
max_output = 5000

[members.bananapi-m4]
ssh = "bananapi-m4"
user = "ultra"
computer = "/home/ultra/.local/bin/computer"
idle_seconds = 90

[members.parked]
ssh = "do-edge"
enabled = false
note = "offline since October"
max_output = 0
"""


def test_a_missing_file_is_an_empty_fleet(tmp_path: Path) -> None:
    assert config.load(tmp_path / "absent.toml") == FleetConfig()
    assert config.load(tmp_path / "absent.toml").members == ()


def test_the_sample_parses_with_defaults_and_overrides() -> None:
    fleet = config.parse(SAMPLE)
    assert fleet.names() == ["bananapi-m4", "parked"]
    banana = fleet.member("bananapi-m4")
    assert banana is not None
    assert banana == Member(
        name="bananapi-m4", ssh="bananapi-m4", user="ultra", computer="/home/ultra/.local/bin/computer", idle_seconds=90
    )
    parked = fleet.member("parked")
    assert parked is not None
    assert parked.enabled is False and parked.note == "offline since October"
    assert fleet.call_timeout == 120.0 and fleet.connect_timeout == config.DEFAULT_CONNECT_TIMEOUT
    assert fleet.idle_for(banana) == 90 and fleet.idle_for(parked) == 60
    assert fleet.output_cap_for(banana) == 5000 and fleet.output_cap_for(parked) == 0


def test_a_saved_fleet_reads_back_identically(tmp_path: Path) -> None:
    fleet = config.parse(SAMPLE)
    path = config.save(fleet, tmp_path / "fleet.toml")
    assert config.load(path) == fleet
    assert path.stat().st_mode & 0o777 == 0o600


def test_special_characters_in_a_note_survive_a_round_trip() -> None:
    member = Member(name="a", ssh="a", note='he said "hi"\\ \t and left')
    assert config.parse(config.render(FleetConfig(members=(member,)))).members == (member,)


@pytest.mark.parametrize(
    "member",
    [
        Member(name="local", ssh="host"),
        Member(name="has space", ssh="host"),
        Member(name="-flag", ssh="host"),
        Member(name="x" * 40, ssh="host"),
        Member(name="ok", ssh="-oProxyCommand=evil"),
        Member(name="ok", ssh="host name"),
        Member(name="ok", ssh="host", user="a b"),
        Member(name="ok", ssh="host", computer='computer"; rm'),
        Member(name="ok", ssh="host", computer="two words"),
        Member(name="ok", ssh="host", idle_seconds=-1),
    ],
)
def test_members_that_could_inject_into_ssh_or_authorized_keys_are_refused(member: Member) -> None:
    with pytest.raises(UsageError):
        config.validate_member(member)


@pytest.mark.parametrize(
    "text",
    [
        "[members.a]\n",
        '[members.a]\nssh = "h"\nenabled = "yes"\n',
        '[members.a]\nssh = "h"\nunknown = 1\n',
        "[settings]\ncall_timeout = 0\n",
        "[settings]\nbogus = 1\n",
        "[other]\nx = 1\n",
        "not toml [",
    ],
)
def test_a_malformed_fleet_file_is_a_configuration_error(text: str) -> None:
    with pytest.raises(ConfigError):
        config.parse(text)


def test_with_member_replaces_by_name_and_without_member_checks_the_name() -> None:
    fleet = config.with_member(FleetConfig(), Member(name="a", ssh="one"))
    fleet = config.with_member(fleet, Member(name="a", ssh="two"))
    assert [m.ssh for m in fleet.members] == ["two"]
    assert config.without_member(fleet, "a").members == ()
    with pytest.raises(UsageError, match="no member named 'b'"):
        config.without_member(fleet, "b")


def test_files_live_under_the_chatgpt_config_directory(tmp_path: Path) -> None:
    home = tmp_path / "home"
    assert config.config_path() == home / ".config/computer/chatgpt/fleet.toml"
    assert config.fleet_dir() == home / ".config/computer/chatgpt/fleet"


@pytest.mark.parametrize("value", ["inf", "-inf", "nan", "1e10", "86401"])
@pytest.mark.parametrize("key", ["call_timeout", "connect_timeout"])
def test_a_timeout_that_would_crash_a_wait_is_refused_when_the_file_is_read(key: str, value: str) -> None:
    # `Event.wait(inf)` raises OverflowError and `nan` ValueError at call time, so the file is refused up front.
    with pytest.raises(ConfigError, match=f"{key} must be") as refused:
        config.parse(f"[settings]\n{key} = {value}\n")
    assert "86400" in refused.value.what


def test_the_longest_accepted_timeout_is_one_day() -> None:
    fleet = config.parse("[settings]\ncall_timeout = 86400\nconnect_timeout = 0.5\n")
    assert (fleet.call_timeout, fleet.connect_timeout) == (86400.0, 0.5)


@pytest.mark.parametrize("key", ["idle_seconds", "max_output"])
@pytest.mark.parametrize(
    "text",
    ["[settings]\n{key} = -1\n", '[members.a]\nssh = "h"\n{key} = -1\n'],
    ids=["settings", "member"],
)
def test_a_negative_count_is_refused_at_both_levels_the_same_way(key: str, text: str) -> None:
    with pytest.raises(ConfigError, match=f"{key} must be 0 or more"):
        config.parse(text.format(key=key))


def test_zero_counts_are_still_accepted_at_both_levels() -> None:
    fleet = config.parse('[settings]\nidle_seconds = 0\nmax_output = 0\n[members.a]\nssh = "h"\nidle_seconds = 0\n')
    assert (fleet.idle_seconds, fleet.max_output, fleet.members[0].idle_seconds) == (0, 0, 0)


def test_a_member_the_validator_refuses_is_reported_as_a_file_error_naming_the_member() -> None:
    # `validate_member` serves `fleet add` arguments (a UsageError); a bad entry read from the file is a configuration error.
    with pytest.raises(ConfigError) as refused:
        config.parse('[members.bad]\nssh = "-oProxyCommand=evil"\n')
    assert "member bad" in refused.value.what and "fleet.toml" in refused.value.fix


def test_connect_retry_seconds_defaults_to_a_minute_and_zero_turns_retries_off() -> None:
    assert config.parse("").connect_retry_seconds == config.DEFAULT_CONNECT_RETRY_SECONDS == 60.0
    assert config.parse("[settings]\nconnect_retry_seconds = 0\n").connect_retry_seconds == 0.0
    assert config.parse("[settings]\nconnect_retry_seconds = 10\n").connect_retry_seconds == 10.0
    assert config.parse("[settings]\nconnect_retry_seconds = 80\n").connect_retry_seconds == 80.0


@pytest.mark.parametrize("value", ["-1", "inf", "nan", "0.5", "9.9", "80.5", "86401", "true", '"60"'])
def test_connect_retry_seconds_that_is_not_off_or_a_workable_bounded_number_of_seconds_is_refused(value: str) -> None:
    # Under 10 s no retry could begin (the setting would be 0 in all but name); over 80 s a start would outlive the connector's
    # ~100 s request and run the command for a caller that was already told it failed.
    with pytest.raises(
        ConfigError, match=r"connect_retry_seconds must be a number of seconds 0 \(off\) or 10 or more and at most 80"
    ):
        config.parse(f"[settings]\nconnect_retry_seconds = {value}\n")


def test_connect_retry_seconds_survives_a_save_and_is_written_only_when_set() -> None:
    fleet = config.parse("[settings]\nconnect_retry_seconds = 15\n")
    assert config.parse(config.render(fleet)).connect_retry_seconds == 15.0
    # A hub of 0.6.1 refuses a setting it does not know, so a file nobody set it in must stay readable by it.
    assert "connect_retry_seconds" not in config.render(config.parse(""))
