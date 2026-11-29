"""Who a machine says it is: what a member's `computer mcp serve --local-only` adds to its initialize answer, and what the hub
shows for itself.

WHY on the MCP stream: the hub's key may only start that one command on a member (forced command), so the MCP handshake is the
only channel a member has to report its version, host, CPU, memory and whether write_pdf can work. The facts travel in the
`_meta` of the initialize result under `computer/member`, which MCP clients ignore.
"""

from __future__ import annotations

import os
import platform
import socket
from dataclasses import asdict, dataclass
from pathlib import Path

from computerlib import package_version, pdf_sandbox


@dataclass(frozen=True)
class Identity:
    computer_version: str
    hostname: str
    os: str
    arch: str
    mem_total_mb: int | None
    mem_available_mb: int | None
    rss_mb: int | None  # resident memory of the serving process and the Desktop Commander it started
    write_pdf: str  # "ok" or "unavailable: <why>"


def _meminfo() -> tuple[int | None, int | None]:
    try:
        text = Path("/proc/meminfo").read_text()
    except OSError:
        return None, None
    values = {line.split(":")[0]: int(line.split(":")[1].split()[0]) // 1024 for line in text.splitlines() if ":" in line}
    return values.get("MemTotal"), values.get("MemAvailable")


def _rss_mb(pids: list[int]) -> int | None:
    total = 0
    for pid in pids:
        try:
            for line in Path(f"/proc/{pid}/status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    total += int(line.split()[1]) // 1024
        except (OSError, ValueError, IndexError):
            continue
    return total or None


def write_pdf_state() -> str:
    if not pdf_sandbox.browser_present():
        cpu = platform.machine()
        why = "no Chrome for Testing is installed" + (
            f" (puppeteer publishes no Linux {cpu} build)" if cpu in ("aarch64", "arm64") else ""
        )
        return f"unavailable: {why}; shell, file and search tools are not affected"
    sandbox = pdf_sandbox.problem()
    return f"unavailable: {sandbox.detail}" if sandbox else "ok"


def gather(child_pid: int | None = None) -> Identity:
    total, available = _meminfo()
    return Identity(
        computer_version=package_version(),
        hostname=socket.gethostname(),
        os=f"{platform.system()} {platform.release()}",
        arch=platform.machine(),
        mem_total_mb=total,
        mem_available_mb=available,
        rss_mb=_rss_mb([os.getpid(), *([child_pid] if child_pid else [])]),
        write_pdf=write_pdf_state(),
    )


def as_meta(identity: Identity) -> dict[str, object]:
    return {key: value for key, value in asdict(identity).items() if value is not None}


def announce(child_pid: int | None) -> dict[str, object]:
    """The `_meta["computer/member"]` value a member adds to its initialize answer."""
    return as_meta(gather(child_pid))
