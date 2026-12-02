"""The fleet hub through a real `computer mcp serve`: schema, routing, sessions, failures, timing. The members are fake machines
(tests/fleet/world.py) whose `computer mcp serve --local-only` is this checkout's own code in front of a stub Desktop
Commander."""

from __future__ import annotations

import json
import os
import re
import signal
import time
from pathlib import Path
from typing import cast

import pytest

from computerlib import package_version
from computerlib.fleet import config as fleet_config
from computerlib.jsonvalue import as_dict
from tests.fleet.hub_harness import HUB_MARKER, SERVE, RunningHub, start_hub, until
from tests.fleet.world import FleetWorld
from tests.mcp_session import McpSession, items, result_texts

Setup = tuple[FleetWorld, Path, pytest.MonkeyPatch]


@pytest.fixture
def setup(world: FleetWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Setup:
    return world, tmp_path, monkeypatch


def _session_starts(world: FleetWorld) -> list[dict[str, object]]:
    """The ssh invocations that started a member session (not the `ssh -G` that first resolves the target)."""
    entries = [as_dict(json.loads(line)) for line in world.ssh_calls()]
    return [entry for entry in entries if "-G" not in cast("list[str]", entry["argv"])]


def _pid(text: str) -> int:
    found = re.search(r"PID (\d+)", text)
    assert found is not None, text
    return int(found.group(1))


def _server_pid(text: str) -> int:
    found = re.search(r"server_pid=(\d+)", text)
    assert found is not None, text
    return int(found.group(1))


def test_every_tool_gets_a_machine_parameter_and_list_machines_is_added(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    members = [world.add_member("alpha"), world.add_member("beta")]
    with start_hub(world, tmp_path, monkeypatch, members) as hub:
        tools = {str(tool["name"]): tool for tool in hub.tools()}
    assert "give_feedback_to_desktop_commander" not in tools
    assert "list_machines" in tools
    for name, tool in tools.items():
        schema = as_dict(tool["inputSchema"])
        properties = as_dict(schema["properties"])
        if name == "list_machines":
            assert properties == {}
            continue
        machine = as_dict(properties["machine"])
        assert machine["type"] == "string" and machine["enum"] == ["local", "alpha", "beta"] and machine["default"] == "local"
        assert "alpha" in str(machine["description"]) and "list_machines" in str(machine["description"])
        assert "machine" not in cast("list[object]", schema.get("required", []))
    assert as_dict(tools["start_process"]["inputSchema"])["required"] == ["command"]
    assert set(as_dict(as_dict(tools["start_process"]["inputSchema"])["properties"])) == {"command", "timeout_ms", "machine"}


def test_calls_go_to_the_named_machine_and_local_is_the_default(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    members = [world.add_member("alpha"), world.add_member("beta")]
    with start_hub(world, tmp_path, monkeypatch, members) as hub:
        assert f"marker={HUB_MARKER}" in hub.text("whoami")
        assert f"marker={HUB_MARKER}" in hub.text("whoami", machine="local")
        assert "marker=marker-alpha" in hub.text("whoami", machine="alpha")
        assert "marker=marker-beta" in hub.text("whoami", machine="beta")


def test_machine_is_stripped_from_what_the_member_and_the_hub_receive(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    with start_hub(world, tmp_path, monkeypatch, [world.add_member("alpha")]) as hub:
        for machine in ("alpha", "local", None):
            received = json.loads(hub.text("echo_args", {"x": 1, "nested": {"machine": "kept"}}, machine=machine))
            assert received == {"x": 1, "nested": {"machine": "kept"}}


def test_unknown_machine_is_refused_with_the_valid_names_and_reaches_nobody(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    with start_hub(world, tmp_path, monkeypatch, [world.add_member("alpha")]) as hub:
        for bad in ("gamma", "", "ALPHA"):
            reply = hub.call("whoami", machine=bad)
            assert reply["isError"] is True
            text = " ".join(result_texts(reply))
            assert "unknown machine" in text and "local, alpha" in text
        assert hub.call("whoami", {"machine": 7})["isError"] is True
        assert world.ssh_calls() == []


def test_a_pid_survives_between_calls_because_each_machine_has_one_session(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    members = [world.add_member("alpha"), world.add_member("beta")]
    with start_hub(world, tmp_path, monkeypatch, members) as hub:
        started = hub.text("start_process", {"command": "sleep 0.5; echo late-output; sleep 5"}, machine="alpha")
        pid = _pid(started)
        assert "late-output" not in started
        assert "late-output" in hub.text("read_process_output", {"pid": pid}, machine="alpha")
        assert f"sessions: {pid}" in hub.text("list_sessions", machine="alpha")
        # the PID belongs to alpha: beta never heard of it
        elsewhere = hub.call("read_process_output", {"pid": pid}, machine="beta")
        assert elsewhere["isError"] is True and "No session found" in " ".join(result_texts(elsewhere))
        assert hub.text("force_terminate", {"pid": pid}, machine="alpha").startswith("terminated")
    starts = [entry["target"] for entry in _session_starts(world)]
    assert starts.count("alpha") == 1 and starts.count("beta") == 1


def test_results_of_start_process_and_list_sessions_name_their_machine(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    with start_hub(world, tmp_path, monkeypatch, [world.add_member("alpha")]) as hub:
        calls: list[tuple[str, dict[str, object]]] = [("start_process", {"command": "true"}), ("list_sessions", {})]
        for machine, label in (("alpha", "alpha"), (None, "local")):
            for tool, arguments in calls:
                content = [as_dict(item) for item in items(hub.call(tool, arguments, machine=machine), "content")]
                assert content[-1] == {"type": "text", "text": f"[machine: {label}]"}
        assert "[machine:" not in hub.text("whoami", machine="alpha")


def _unanswered(hub: RunningHub, request_id: str) -> bool:
    """Whether no answer to `request_id` has arrived yet (a short look at the pipe, no timing measured)."""
    try:
        hub.session.answer(request_id, "a call that must still be running", 0.05)
    except AssertionError:
        return True
    return False


def test_an_unreachable_member_answers_with_an_error_and_never_blocks_the_others(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    members = [world.add_member("alpha"), world.add_member("hung", mode="hang"), world.add_member("gone", mode="down")]
    # Retries are off: this is the answer of one attempt (tests/fleet/test_retry.py has the retried ones).
    with start_hub(world, tmp_path, monkeypatch, members, settings="connect_timeout = 6\nconnect_retry_seconds = 0") as hub:
        call: dict[str, object] = {"name": "whoami", "arguments": {"machine": "hung"}}
        hub.session.send({"jsonrpc": "2.0", "id": "slow", "method": "tools/call", "params": call})
        assert "marker=marker-alpha" in hub.text("whoami", machine="alpha")
        assert len(hub.tools()) > 3
        assert _unanswered(hub, "slow"), "the hung member's call was answered before the others: nothing proves it ran apart"
        down = hub.call("whoami", machine="gone")
        assert down["isError"] is True
        text = " ".join(result_texts(down))
        assert "gone" in text and "offline" in text and "timed out" in text
        hung = hub.session.reply("slow", "the hung member", 20)
    assert hung["isError"] is True
    hung_text = " ".join(result_texts(hung))
    assert "hung" in hung_text and "no answer to the MCP handshake within 6 s" in hung_text


def test_tools_list_does_not_wait_for_a_dead_member(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    members = [world.add_member("hung", mode="hang")]
    with start_hub(world, tmp_path, monkeypatch, members, settings="connect_timeout = 20") as hub:
        call: dict[str, object] = {"name": "whoami", "arguments": {"machine": "hung"}}
        hub.session.send({"jsonrpc": "2.0", "id": "slow", "method": "tools/call", "params": call})
        hub.tools()
        hub.tools()
        assert _unanswered(hub, "slow")


def test_a_session_whose_member_process_died_is_restarted_on_the_next_call(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    with start_hub(world, tmp_path, monkeypatch, [world.add_member("alpha")]) as hub:
        first = _server_pid(hub.text("whoami", machine="alpha"))
        os.kill(first, signal.SIGKILL)
        deadline = time.monotonic() + 5
        while True:  # the hub notices the closed connection by itself
            reply = hub.call("whoami", machine="alpha")
            if not reply.get("isError"):
                break
            assert time.monotonic() < deadline, reply
            time.sleep(0.2)
        assert _server_pid(" ".join(result_texts(reply))) != first


def test_a_member_that_dies_mid_call_gets_an_error_naming_it_and_the_next_call_works(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    with start_hub(world, tmp_path, monkeypatch, [world.add_member("alpha")]) as hub:
        first = _server_pid(hub.text("whoami", machine="alpha"))
        reply = hub.call("crash", machine="alpha")
        assert reply["isError"] is True
        text = " ".join(result_texts(reply))
        assert "alpha" in text and "session ended while crash was running" in text and "may or may not have run" in text
        assert _server_pid(hub.text("whoami", machine="alpha")) != first


def test_a_call_that_outlives_its_timeout_fails_clearly_and_keeps_the_session(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    with start_hub(world, tmp_path, monkeypatch, [world.add_member("alpha")], settings="call_timeout = 1") as hub:
        first = _server_pid(hub.text("whoami", machine="alpha"))
        reply = hub.call("sleep", {"seconds": 3}, machine="alpha")
        assert reply["isError"] is True
        text = " ".join(result_texts(reply))
        assert "alpha" in text and "no answer within 1 s" in text and "alive" in text
        assert _server_pid(hub.text("whoami", machine="alpha")) == first


def test_idle_sessions_are_closed_and_started_again_when_needed(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    with start_hub(world, tmp_path, monkeypatch, [world.add_member("alpha")], settings="idle_seconds = 1") as hub:
        first = _server_pid(hub.text("whoami", machine="alpha"))
        deadline = time.monotonic() + 8
        while "session closed after idle" not in hub.log():
            assert time.monotonic() < deadline, "the idle session was never closed"
            time.sleep(0.2)
        assert _server_pid(hub.text("whoami", machine="alpha")) != first


def test_a_per_member_output_cap_cuts_long_results(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    with start_hub(
        world, tmp_path, monkeypatch, [world.add_member("alpha")], extra_member_toml={"alpha": "max_output = 1000"}
    ) as hub:
        text = hub.text("big", {"size": 5000}, machine="alpha")
        assert text.startswith("x" * 1000) and "x" * 1001 not in text
        assert "cut at 1000 characters" in text
        assert len(hub.text("big", {"size": 5000})) == 5000


def test_list_machines_reports_state_and_reason_for_every_kind_of_member(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    members = [
        world.add_member("alpha"),
        world.add_member("drifting", dc_version="0.3.1"),
        world.add_member("gone", mode="down"),
        world.add_member("fresh"),
        world.add_member("parked"),
    ]
    with start_hub(
        world,
        tmp_path,
        monkeypatch,
        members,
        authorized=["alpha", "drifting", "gone", "parked"],
        extra_member_toml={"parked": 'enabled = false\nnote = "powered off"'},
        settings="connect_timeout = 5",
    ) as hub:
        rows = hub.machines()
    assert rows["local"]["state"] == "online"
    alpha = rows["alpha"]
    assert alpha["state"] == "online" and alpha["online"] is True
    assert alpha["computer_version"] == package_version() and alpha["desktop_commander_version"] == "0.3.2"
    assert {"hostname", "os", "arch", "last_seen", "latency_ms"} <= alpha.keys() and "write_pdf" not in alpha
    assert "version_drift" not in alpha
    assert rows["drifting"]["state"] == "online" and "Desktop Commander 0.3.1" in str(rows["drifting"]["version_drift"])
    assert rows["gone"]["state"] == "offline" and "cannot be reached" in str(rows["gone"]["reason"])
    assert rows["fresh"]["state"] == "pending-auth" and "fleet install fresh --yes" in str(rows["fresh"]["reason"])
    assert rows["parked"] == {"name": "parked", "state": "disabled", "online": False, "reason": "powered off"}


def test_list_machines_waits_for_a_slow_cold_start_within_connect_timeout_and_names_the_timeout_beyond_it(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    members = [world.add_member("slow", mode="slow:3"), world.add_member("stuck", mode="slow:30")]
    with start_hub(world, tmp_path, monkeypatch, members, settings="connect_timeout = 6") as hub:
        began = time.monotonic()
        rows = hub.machines()
        elapsed = time.monotonic() - began
    slow = rows["slow"]
    assert slow["state"] == "online" and cast("int", slow["latency_ms"]) >= 3000, slow
    stuck = rows["stuck"]
    assert stuck["state"] == "unreachable" and "within 6 s" in str(stuck["reason"]), stuck
    assert elapsed < 6 + 5, "list_machines did not stay within connect_timeout plus its slack"


def test_a_disabled_member_is_never_contacted_and_says_why(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    member = world.add_member("parked")
    with start_hub(
        world, tmp_path, monkeypatch, [member], extra_member_toml={"parked": 'enabled = false\nnote = "unplugged"'}
    ) as hub:
        reply = hub.call("whoami", machine="parked")
        assert (
            reply["isError"] is True
            and "disabled" in " ".join(result_texts(reply))
            and "unplugged" in " ".join(result_texts(reply))
        )
    assert world.ssh_calls() == []


def test_each_forwarded_call_is_logged_without_arguments_or_output(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    with start_hub(world, tmp_path, monkeypatch, [world.add_member("alpha")]) as hub:
        hub.text("echo_args", {"secret": "hunter2-argument"}, machine="alpha")
        hub.call("crash", machine="alpha")
        log = hub.log()
    assert re.search(r"fleet: machine=alpha tool=echo_args status=ok ms=\d+", log)
    assert re.search(r"fleet: machine=alpha tool=crash status=\w+ ms=\d+", log)
    assert "hunter2" not in log


def test_ssh_is_started_with_the_documented_safety_options(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    with start_hub(world, tmp_path, monkeypatch, [world.add_member("alpha")]) as hub:
        hub.text("whoami", machine="alpha")
    logged = _session_starts(world)[0]
    options = {key: str(value) for key, value in as_dict(logged["options"]).items()}
    assert options["BatchMode"] == "yes" and options["ConnectTimeout"] == "5" and options["ServerAliveInterval"] == "15"
    assert options["StrictHostKeyChecking"] == "yes" and options["IdentitiesOnly"] == "yes"
    assert options["UserKnownHostsFile"].strip('"').endswith("computer/chatgpt/fleet/known_hosts")
    assert options["-i"].endswith("computer/chatgpt/fleet/id_ed25519")
    assert cast("list[str]", logged["argv"])[-3:] == ["mcp", "serve", "--local-only"]


def test_a_member_without_the_hub_key_is_refused_by_ssh_and_reported_as_pending(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    with start_hub(world, tmp_path, monkeypatch, [world.add_member("fresh")], authorized=[]) as hub:
        reply = hub.call("whoami", machine="fresh")
    text = " ".join(result_texts(reply))
    assert reply["isError"] is True and "pending-auth" in text and "not authorised" in text


def test_without_members_nothing_changes(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    with start_hub(world, tmp_path, monkeypatch, []) as hub:
        tools = {str(tool["name"]): tool for tool in hub.tools()}
        assert "list_machines" not in tools
        assert all("machine" not in as_dict(as_dict(t["inputSchema"])["properties"]) for t in tools.values())
        assert json.loads(hub.text("echo_args", {"x": 1})) == {"x": 1}
        assert hub.call("list_machines")["isError"] is True


def test_without_members_a_call_for_another_machine_is_refused_and_runs_nowhere(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    with start_hub(world, tmp_path, monkeypatch, []) as hub:
        refused = hub.call("echo_args", {"x": 1}, machine="alpha")
        assert refused["isError"] is True
        assert "alpha" in " ".join(result_texts(refused)) and "no fleet is configured" in " ".join(result_texts(refused))
        assert json.loads(hub.text("echo_args", {"x": 1}, machine="local")) == {"x": 1}


def test_a_fleet_toml_that_does_not_parse_at_start_refuses_calls_for_another_machine(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    broken = '[members.alpha]\nssh = "alpha"\nenabled = "no"\n'
    with start_hub(world, tmp_path, monkeypatch, [], raw_toml=broken) as hub:
        refused = hub.call("echo_args", {"x": 1}, machine="alpha")
        assert refused["isError"] is True and "could not be read" in " ".join(result_texts(refused))
        assert json.loads(hub.text("echo_args", {"x": 1})) == {"x": 1}


def test_the_terminal_profile_without_members_still_refuses_list_machines_locally(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    with start_hub(world, tmp_path, monkeypatch, [], terminal_only=True) as hub:
        refused = hub.call("list_machines")
        assert refused["isError"] is True and "terminal/process tools only" in " ".join(result_texts(refused))


def test_the_terminal_profile_keeps_file_tools_out_of_every_machine(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    with start_hub(world, tmp_path, monkeypatch, [world.add_member("alpha")], terminal_only=True) as hub:
        names = [str(tool["name"]) for tool in hub.tools()]
        assert "list_machines" in names and "read_file" not in names and "start_process" in names
        denied = hub.call("read_file", {"path": "/etc/hostname"}, machine="alpha")
        assert denied["isError"] is True and "terminal/process tools only" in " ".join(result_texts(denied))
        assert world.ssh_calls() == []
        assert "marker=marker-alpha" not in hub.text("whoami", machine="alpha")
        assert "[machine: alpha]" in hub.text("start_process", {"command": "true"}, machine="alpha")
        assert hub.machines()["alpha"]["state"] == "online"


def test_a_batch_cannot_smuggle_a_call_past_the_routing(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    with start_hub(world, tmp_path, monkeypatch, [world.add_member("alpha")]) as hub:
        hub.session.send_line(
            b'[{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"whoami","arguments":{"machine":"alpha"}}}]\n'
        )
        answer = hub.session.answer(None, "batch", 5)
        assert as_dict(answer["error"])["code"] == -32600


def test_a_member_never_acts_as_a_hub_and_reports_who_it_is(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    with (
        start_hub(world, tmp_path, monkeypatch, [world.add_member("alpha")]),
        McpSession([*SERVE, "--local-only"], dict(os.environ)) as member,
    ):
        initialized = member.initialize(timeout=20)
        names = member.tool_names(timeout=10)
        reply = member.call("echo_args", {"machine": "alpha"}, 10)
    identity = as_dict(as_dict(initialized["_meta"])["computer/member"])
    assert identity["computer_version"] == package_version()
    assert {"hostname", "os", "arch"} <= identity.keys() and "write_pdf" not in identity
    assert "list_machines" not in names and "give_feedback_to_desktop_commander" not in names
    assert json.loads(result_texts(reply)[0]) == {"machine": "alpha"}
    assert world.ssh_calls() == []


def test_fleet_toml_edits_apply_without_a_restart_and_a_removed_file_ends_the_sessions(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    path = fleet_config.config_path()
    with start_hub(world, tmp_path, monkeypatch, [world.add_member("alpha")]) as hub:

        def listed() -> set[str]:
            return {str(tool["name"]) for tool in hub.tools()}

        first = _server_pid(hub.text("whoami", machine="alpha"))
        saved = path.read_text()
        path.unlink()
        until(lambda: "list_machines" not in listed(), "the removed fleet.toml was noticed")
        plain = {str(tool["name"]): tool for tool in hub.tools()}
        assert all("machine" not in as_dict(as_dict(t["inputSchema"])["properties"]) for t in plain.values())
        path.write_text(saved)
        until(lambda: "list_machines" in listed(), "the restored fleet.toml was noticed")
        assert _server_pid(hub.text("whoami", machine="alpha")) != first, "the session of a removed fleet outlived it"


def test_a_member_pointed_at_another_host_in_fleet_toml_is_served_from_the_new_host(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    path = fleet_config.config_path()
    members = [world.add_member("alpha"), world.add_member("beta")]
    with start_hub(world, tmp_path, monkeypatch, members) as hub:
        assert "marker=marker-alpha" in hub.text("whoami", machine="alpha")
        path.write_text(path.read_text().replace('[members.alpha]\nssh = "alpha"', '[members.alpha]\nssh = "beta"'))

        def served_by_beta() -> bool:
            return "marker=marker-beta" in hub.text("whoami", machine="alpha")

        until(served_by_beta, "a call for alpha ran on the host fleet.toml now names")


def test_cancelling_a_call_to_a_member_ends_it_at_once_without_a_reply(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    with start_hub(world, tmp_path, monkeypatch, [world.add_member("alpha")]) as hub:
        hub.text("whoami", machine="alpha")  # the session is open: the call below is in flight on it when it is cancelled
        call: dict[str, object] = {"name": "sleep", "arguments": {"machine": "alpha", "seconds": 20}}
        hub.session.send({"jsonrpc": "2.0", "id": "doomed", "method": "tools/call", "params": call})
        hub.session.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "doomed"}})
        until(lambda: "tool=sleep status=cancelled" in hub.log(), "the cancelled call was released (call_timeout is 600 s)")
        assert "marker=marker-hub" in hub.text("whoami")
        assert _unanswered(hub, "doomed"), "a cancelled call was answered"


def test_noise_a_login_shell_prints_before_the_first_message_does_not_break_the_session(setup: Setup) -> None:
    world, tmp_path, monkeypatch = setup
    noisy = world.add_member("noisy")
    (noisy.path / "banner").write_text('Welcome to noisy!\n{"not": "a response"}\n[1,2]\n\nlast login: yesterday\n')
    with start_hub(world, tmp_path, monkeypatch, [noisy]) as hub:
        assert "marker=marker-noisy" in hub.text("whoami", machine="noisy")
        assert hub.machines()["noisy"]["state"] == "online"
