"""Fixtures of the fleet tests: a world of fake machines and the hub's environment pointing at the fake ssh."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fleet.world import FleetWorld


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FleetWorld:
    owner_home = Path(str(tmp_path / "home"))
    built = FleetWorld(tmp_path / "world", owner_home)
    for name, value in built.hub_env().items():
        monkeypatch.setenv(name, value)
    return built
