"""`computer chatgpt status`: units, local probes, and what reached this PC (last request, verified ChatGPT calls).

Exit 0 when every unit is active and the shim and the proxy answer, 3 otherwise. `--json` prints the same facts as one JSON object.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass

from computerlib.targets.chatgpt.accessview import Record, read_records
from computerlib.targets.chatgpt.commands import Command
from computerlib.targets.chatgpt.context import Context, load_context
from computerlib.targets.chatgpt.lifecycle import unit_names
from computerlib.targets.chatgpt.probe import local_alive
from computerlib.targets.chatgpt.stack import external_url
from computerlib.targets.chatgpt.systemd import UnitState


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="print one JSON object instead of text")


def _chatgpt_calls(records: list[Record]) -> list[Record]:
    return [
        r
        for r in records
        if r.path == "/mcp" and r.verified_openai and "tools/call" in r.rpc and 200 <= r.status < 300 and r.outcome == "ok"
    ]


@dataclass(frozen=True)
class StatusReport:
    mode: str
    url: str
    healthy: bool
    units: list[UnitState]
    local: dict[str, bool]
    last_request: str | None
    chatgpt_tool_calls: int
    last_chatgpt_tool_call: str | None

    def text(self) -> str:
        lines = [f"mode: {self.mode}   url: {self.url}   {'healthy' if self.healthy else 'UNHEALTHY'}"]
        lines += [f"  {u.name}: {u.active}/{u.sub} restarts={u.restarts} enabled={u.enabled}" for u in self.units]
        lines.append("  local: " + ", ".join(f"{name} {'answers' if ok else 'DOES NOT ANSWER'}" for name, ok in self.local.items()))
        lines.append(f"  last request: {self.last_request or 'none yet'}")
        lines.append(f"  verified ChatGPT tool calls: {self.chatgpt_tool_calls} (last: {self.last_chatgpt_tool_call or 'never'})")
        return "\n".join(lines)


def gather(ctx: Context) -> StatusReport:
    units = [ctx.systemd.state(name) for name in unit_names(ctx)]
    local = {"shim": local_alive(ctx.settings.shim_port), "proxy": local_alive(ctx.settings.proxy_port)}
    records = [r for r in read_records(ctx.layout.access_log) if not r.is_probe]
    calls = _chatgpt_calls(records)
    return StatusReport(
        mode=ctx.settings.mode,
        url=f"{external_url(ctx.settings)}/mcp",
        healthy=all(u.active == "active" for u in units) and all(local.values()),
        units=units,
        local=local,
        last_request=records[-1].raw if records else None,
        chatgpt_tool_calls=len(calls),
        last_chatgpt_tool_call=calls[-1].time if calls else None,
    )


def run(args: argparse.Namespace) -> int:
    report = gather(load_context())
    print(json.dumps(asdict(report), indent=2) if args.json else report.text())
    return 0 if report.healthy else 3


COMMAND = Command("status", "units, local probes and the last ChatGPT activity (--json)", configure, run)
