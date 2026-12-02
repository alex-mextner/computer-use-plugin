"""The `tunnel` mode: OpenAI's `tunnel-client` runs Desktop Commander over stdio and relays ChatGPT's requests through OpenAI's own
tunnel service. EXPERIMENTAL: no tool call from ChatGPT has gone through it on this machine (see README); what is proven is the daemon
plus Desktop Commander's stdio child against a stand-in control plane (tests/chatgpt/test_tunnel_end_to_end.py).

WHAT: the process definition (argv), the runtime-key file and the tunnel-id check. Nothing here is public: there is no proxy, shim,
OAuth or Cloudflare in this mode.
INVARIANTS: the runtime API key (restricted to Tunnels Read+Use) lives in a 0600 file and reaches the daemon as `file:<path>`, never in
an argument list, the environment or a log; the daemon's health/admin port is loopback only and defaults to 8794 so it never collides
with the guardian tunnel (8793); exactly ONE daemon may run per tunnel id (stdio limit), so the id is never shared with another unit.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from computerlib.targets.chatgpt.stack import Process

TUNNEL_ID = re.compile(r"^tunnel_(?:[a-z0-9]{4}_)?[a-z0-9]{32}$")
KEY_FILE_MODE = 0o600


def valid_tunnel_id(value: str) -> bool:
    return TUNNEL_ID.match(value) is not None


def write_key(path: Path, key: str) -> None:
    """Store the runtime key (0600, in a 0700 directory); the value is never echoed."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, KEY_FILE_MODE)
    with os.fdopen(fd, "w") as handle:
        handle.write(key.strip() + "\n")


def has_key(path: Path) -> bool:
    try:
        return bool(path.read_text().strip())
    except OSError:
        return False


def tunnel_client(binary: Path, tunnel_id: str, key_file: Path, dc_launcher: Path, health_port: int, path_env: str) -> Process:
    return Process(
        name="tunnel-client",
        description="OpenAI tunnel-client relaying ChatGPT to Desktop Commander (stdio), experimental",
        argv=(
            str(binary),
            "run",
            "--control-plane.tunnel-id",
            tunnel_id,
            "--control-plane.api-key",
            f"file:{key_file}",
            "--mcp.command",
            str(dc_launcher),
            "--health.listen-addr",
            f"127.0.0.1:{health_port}",
        ),
        env=(("PATH", path_env),),
        restart_seconds=5,
    )
