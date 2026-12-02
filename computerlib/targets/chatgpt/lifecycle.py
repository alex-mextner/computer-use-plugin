"""Shared by start/stop/restart/end/status: which units belong to this stack and whether it is serving."""

from __future__ import annotations

import time
from collections.abc import Callable

from computerlib.targets.chatgpt.context import Context
from computerlib.targets.chatgpt.probe import local_alive
from computerlib.targets.chatgpt.settings import Layout
from computerlib.targets.chatgpt.stack import SERVICES
from computerlib.targets.chatgpt.systemd import Systemd
from computerlib.targets.chatgpt.units import unit_name

READY_TIMEOUT_SECONDS = 45.0


def services(ctx: Context) -> list[str]:
    """The service names of this configuration in start order (the tunnel only when one is configured)."""
    return ["bridge", "shim", *(["tunnel"] if ctx.settings.tunnel_name else [])]


def unit_names(ctx: Context) -> list[str]:
    return [unit_name(ctx.settings.unit_prefix, service) for service in services(ctx)]


def present_unit_names(systemd: Systemd, layout: Layout, prefix: str) -> list[str]:
    """Every unit of this prefix that exists or is still running, in start order, whatever the saved configuration says."""
    present: list[str] = []
    for service in SERVICES:
        name = unit_name(prefix, service)
        state = systemd.state(name)
        if (layout.unit_dir / name).exists() or state.enabled or state.active not in ("inactive", "failed", "not-found"):
            present.append(name)
    return present


def installed_unit_names(ctx: Context) -> list[str]:
    """The units teardown (`stop`, `end`, `uninstall`) acts on: what is installed, not what the config names today.

    After `init --tunnel-name ""` on an older install the tunnel unit could still be enabled, and the shim and bridge it `Wants=` would be
    started by it at the next boot.
    """
    return present_unit_names(ctx.systemd, ctx.layout, ctx.settings.unit_prefix)


def wait_until_serving(
    ctx: Context,
    timeout: float | None = None,
    alive: Callable[[int], bool] = local_alive,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Poll until the shim answers (it proxies the bridge, which opens its port only once Desktop Commander speaks MCP)."""
    deadline = clock() + (READY_TIMEOUT_SECONDS if timeout is None else timeout)
    while clock() < deadline:
        if alive(ctx.settings.shim_port) and alive(ctx.settings.proxy_port):
            return True
        sleep(0.5)
    return False
