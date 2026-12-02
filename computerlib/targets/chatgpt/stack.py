"""The processes of the public-mode stack and how each one is started.

WHAT: three processes, each described once here and used both by the systemd units (`units.py`) and by `computer chatgpt run`
(foreground, no systemd, for development and tests):
  bridge  mcp-auth-proxy (OAuth 2.1 login) with Desktop Commander as its stdio backend, stdout filtered by `quiet`
  shim    the rules of shim/ in front of the bridge (challenge header, path rewrite, access log)
  tunnel  cloudflared named tunnel to the shim (only when a tunnel name is configured)
The public hostname reaches cloudflared -> shim -> bridge -> Desktop Commander; nothing but cloudflared talks to the internet.
INVARIANTS: no secret is ever in an argv (the password reaches the bridge as PASSWORD= from a 0600 env file); every process listens
on 127.0.0.1 only.
"""

from __future__ import annotations

import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from computerlib.targets.chatgpt.install import desktop_commander_launcher
from computerlib.targets.chatgpt.settings import Layout, Settings

SERVICES = ("bridge", "shim", "tunnel")


@dataclass(frozen=True)
class Process:
    name: str
    description: str
    argv: tuple[str, ...]
    env: tuple[tuple[str, str], ...] = ()
    env_files: tuple[Path, ...] = ()
    after: str | None = None  # the service of this stack it is ordered after (and wants)
    restart_seconds: int = 3
    memory_max: str = ""  # systemd MemoryMax=; empty = unlimited


def external_url(settings: Settings) -> str:
    return f"{settings.scheme}://{settings.hostname}"


Launcher = tuple[str, ...]
# The shim buffers request bodies before anything is authenticated (at most 256 MiB at once, twice over while one is assembled); a leak
# or a hostile flood must end in a restart of the shim, not in the desktop's OOM killer.
SHIM_MEMORY_MAX = "1G"


def unit_launcher() -> Launcher:
    """How a unit calls back into this CLI (`shim`, `quiet`): the absolute path of the installed `computer`."""
    found = shutil.which("computer")
    return (found if found else str(Path(sys.argv[0]).resolve()),)


def module_launcher() -> Launcher:
    """How `run` calls back into this CLI: the interpreter that runs it, so a source checkout needs no install."""
    return (sys.executable, "-m", "computerlib.cli")


def node_path() -> str:
    """PATH of the bridge unit: the directory of the node found now first (Desktop Commander's launcher is `#!/usr/bin/env node`), then the
    user's ~/.local/bin as on the unit this replaces (the tools ChatGPT's commands run: uv and the like), then the system directories."""
    node = shutil.which("node")
    directories = [str(Path(node).parent)] if node else []
    directories += [str(Path.home() / ".local" / "bin"), "/usr/local/bin", "/usr/bin", "/bin"]
    return ":".join(dict.fromkeys(directories))


def bridge(settings: Settings, layout: Layout, launcher: Launcher) -> Process:
    return Process(
        name="bridge",
        description="Desktop Commander MCP behind mcp-auth-proxy (OAuth 2.1 login for ChatGPT)",
        argv=(
            *launcher,
            "chatgpt",
            "quiet",
            "--",
            str(layout.bin_dir / "mcp-auth-proxy"),
            "--external-url",
            external_url(settings),
            "--no-auto-tls",
            "--listen",
            f"127.0.0.1:{settings.proxy_port}",
            "--data-path",
            str(layout.data_dir),
            "--",
            str(desktop_commander_launcher(layout.desktop_commander_dir)),
        ),
        env=(("PATH", node_path()),),
        env_files=(layout.password_file,),
    )


def shim(settings: Settings, layout: Layout, launcher: Launcher) -> Process:
    return Process(
        name="shim",
        description="Shim in front of mcp-auth-proxy (WWW-Authenticate challenge, protected-resource path, access log)",
        argv=(
            *launcher,
            "chatgpt",
            "shim",
            "--external-url",
            external_url(settings),
            "--listen-port",
            str(settings.shim_port),
            "--upstream-port",
            str(settings.proxy_port),
            "--log-file",
            str(layout.access_log),
        ),
        after="bridge",
        restart_seconds=2,
        memory_max=SHIM_MEMORY_MAX,
    )


def tunnel(settings: Settings, layout: Layout) -> Process:
    return Process(
        name="tunnel",
        description="Cloudflare named tunnel to the shim",
        argv=(
            str(layout.bin_dir / "cloudflared"),
            "tunnel",
            "--no-autoupdate",
            "--metrics",
            f"127.0.0.1:{settings.metrics_port}",
            "run",
            "--url",
            f"http://127.0.0.1:{settings.shim_port}",
            settings.tunnel_name,
        ),
        after="shim",
        restart_seconds=5,
    )


def stack(settings: Settings, layout: Layout, launcher: Launcher) -> list[Process]:
    """The processes of this configuration, in start order. The tunnel is part of it only when a tunnel name is configured."""
    processes = [bridge(settings, layout, launcher), shim(settings, layout, launcher)]
    if settings.tunnel_name:
        processes.append(tunnel(settings, layout))
    return processes
