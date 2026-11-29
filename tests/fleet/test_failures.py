"""How a failed ssh session is read: the state `list_machines` shows and the fix named in its reason."""

from __future__ import annotations

import pytest

from computerlib import package_version
from computerlib.fleet.session import OFFLINE, PENDING_AUTH, UNREACHABLE, classify_failure
from computerlib.fleet.status import drift_of


@pytest.mark.parametrize(
    ("stderr", "code", "state", "needle"),
    [
        ("ultra@box: Permission denied (publickey,password).", 255, PENDING_AUTH, "fleet install box --yes"),
        ("Too many authentication failures", 255, PENDING_AUTH, "not authorised"),
        ("Host key verification failed.", 255, PENDING_AUTH, "compare the printed fingerprints"),
        ("WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!", 255, PENDING_AUTH, "again with `--yes`"),
        ("ssh: connect to host box port 22: Connection timed out", 255, OFFLINE, "cannot be reached"),
        ("ssh: connect to host box port 22: No route to host", 255, OFFLINE, "No route"),
        ("ssh: Could not resolve hostname box: Name or service not known", 255, OFFLINE, "resolve"),
        ("ssh: connect to host box port 22: Connection refused", 255, UNREACHABLE, "refuses ssh"),
        ("computer: error: unrecognized arguments: --local-only", 2, UNREACHABLE, "too old for fleet mode"),
        ("sh: 1: computer: not found", 127, UNREACHABLE, "was not found on box"),
        ("sh: 1: /home/u/.local/bin/computer: Permission denied", 126, UNREACHABLE, "not executable"),
        ("something odd", 1, UNREACHABLE, "something odd"),
        ("", 255, UNREACHABLE, "status 255"),
    ],
)
def test_each_kind_of_ssh_failure_becomes_a_state_and_an_actionable_reason(
    stderr: str, code: int, state: str, needle: str
) -> None:
    error = classify_failure("box", stderr, code)
    assert error.state == state
    assert needle in error.reason


def test_a_member_matching_the_hub_has_no_drift() -> None:
    assert drift_of(package_version(), "0.3.2") == ()


def test_drift_names_what_differs() -> None:
    notes = drift_of("0.0.1", "0.3.1")
    assert any("computer 0.0.1 here" in note for note in notes) and any("Desktop Commander 0.3.1" in note for note in notes)
    assert "not reported" in drift_of(None, "0.3.2")[0]
