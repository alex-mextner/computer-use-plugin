"""`computer chatgpt doctor`: diagnose the whole chain and say how to fix what is wrong. It never restarts or changes anything.

Checks: configuration, pinned installs (digest of every binary), password file mode, unit files up to date, units active and
lingering, local probes (shim, proxy), the 401 challenge through the shim, the cloudflared readiness endpoint, and (unless --local)
the same challenge through the public URL. Exit 0 when all pass, 3 otherwise. `--json` prints the list.
"""

from __future__ import annotations

import argparse
import getpass
import json
import shutil
import stat
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from computerlib.targets.chatgpt.commands import Command
from computerlib.targets.chatgpt.context import Context, load_context
from computerlib.targets.chatgpt.install import LOCK_STAMP, node_minimum_text, node_version, sha256_file
from computerlib.targets.chatgpt.lifecycle import installed_unit_names, unit_names
from computerlib.targets.chatgpt.password import read_password
from computerlib.targets.chatgpt.pins import LOCK_SHA256, NODE_MINIMUM, binary_pin
from computerlib.targets.chatgpt.probe import challenge_ok, local_alive, request
from computerlib.targets.chatgpt.stack import external_url, stack, unit_launcher
from computerlib.targets.chatgpt.units import render_unit, unit_name


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str
    fix: str = ""


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--local", action="store_true", help="skip the checks through the public URL")
    parser.add_argument("--json", action="store_true", help="print the checks as JSON")


def _binary(ctx: Context, name: str) -> Check:
    pin = binary_pin(name)
    path = ctx.layout.bin_dir / name
    if pin is None:
        return Check(f"{name} installed", False, "no pinned build for this CPU", "install it by hand")
    if not path.is_file():
        return Check(f"{name} installed", False, f"missing: {path}", "run `computer chatgpt init`")
    if sha256_file(path) != pin.sha256:
        return Check(f"{name} installed", False, f"{path} does not match the pinned {pin.version} digest", "run `computer chatgpt init`")
    return Check(f"{name} installed", True, f"{pin.version}, digest matches the pin")


def _desktop_commander(ctx: Context) -> Check:
    stamp = ctx.layout.desktop_commander_dir / LOCK_STAMP
    launcher = ctx.layout.desktop_commander_dir / "node_modules" / ".bin" / "desktop-commander"
    ok = launcher.exists() and stamp.exists() and stamp.read_text().strip() == LOCK_SHA256
    return Check(
        "desktop-commander installed",
        ok,
        "locked tree installed" if ok else "missing or from another lock",
        "" if ok else "run `computer chatgpt init`",
    )


def _node() -> Check:
    path = shutil.which("node")
    needed = node_minimum_text()
    fix = f"install Node.js {needed} or newer (https://nodejs.org/en/download)"
    if path is None:
        return Check("node available", False, "not on PATH", fix)
    found = node_version(path, Path.cwd())
    if found is None:
        return Check("node available", False, f"{path}: `node --version` did not print a version", fix)
    text = ".".join(map(str, found))
    return Check("node available", found >= NODE_MINIMUM, f"{path} v{text} (needs {needed} or newer)", "" if found >= NODE_MINIMUM else fix)


def _password(ctx: Context) -> Check:
    path = ctx.layout.password_file
    if not read_password(path):
        return Check("login password", False, f"no PASSWORD in {path}", "run `computer chatgpt init`")
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        return Check("login password", False, f"{path} is mode {mode:o}, readable by others", f"chmod 600 {path}")
    return Check("login password", True, f"present in {path}, mode 600")


def _unit_files(ctx: Context) -> Check:
    stale: list[str] = []
    for process in stack(ctx.settings, ctx.layout, unit_launcher()):
        path = ctx.layout.unit_dir / unit_name(ctx.settings.unit_prefix, process.name)
        if not path.exists() or path.read_text() != render_unit(process, ctx.settings.unit_prefix):
            stale.append(path.name)
    stale += [name for name in installed_unit_names(ctx) if name not in unit_names(ctx)]
    return Check(
        "unit files current",
        not stale,
        "match the configuration" if not stale else f"missing, stale or not in the configuration: {', '.join(stale)}",
        "" if not stale else "run `computer chatgpt init`",
    )


def _units(ctx: Context) -> list[Check]:
    checks: list[Check] = []
    for name in unit_names(ctx):
        state = ctx.systemd.state(name)
        ok = state.active == "active"
        checks.append(
            Check(
                f"{name} active",
                ok,
                f"{state.active}/{state.sub}, {state.restarts} restart(s)",
                "" if ok else "run `computer chatgpt start`",
            )
        )
    return checks


def _linger(ctx: Context) -> Check:
    on = ctx.systemd.lingering(getpass.getuser())
    return Check(
        "lingering (starts at boot)",
        on,
        "enabled" if on else "off: the stack stops when you log out",
        "" if on else "run `computer chatgpt start`",
    )


def _local(ctx: Context) -> list[Check]:
    checks = [
        Check(
            f"{label} answers",
            local_alive(port),
            f"127.0.0.1:{port}",
            f"journalctl --user -u {unit_name(ctx.settings.unit_prefix, service)}",
        )
        # the proxy has no unit of its own: the bridge unit runs it
        for label, service, port in (("proxy", "bridge", ctx.settings.proxy_port), ("shim", "shim", ctx.settings.shim_port))
    ]
    ok, detail = challenge_ok(f"http://127.0.0.1:{ctx.settings.shim_port}")
    checks.append(
        Check("401 challenge through the shim", ok, detail, "the shim or the proxy is not serving: run `computer chatgpt restart`")
    )
    return checks


def _tunnel(ctx: Context) -> list[Check]:
    if not ctx.settings.tunnel_name:
        return []
    answer = request(f"http://127.0.0.1:{ctx.settings.metrics_port}/ready")
    ok = answer is not None and answer.status == 200
    return [
        Check(
            "cloudflared has an edge connection",
            ok,
            "ready" if ok else "not ready",
            "check the Cloudflare login and tunnel credentials; a public outage is not fixed by restarting",
        )
    ]


def _edge(ctx: Context) -> list[Check]:
    ok, detail = challenge_ok(external_url(ctx.settings))
    return [
        Check(
            "401 challenge through the public URL",
            ok,
            f"{external_url(ctx.settings)}: {detail}",
            "check DNS, the tunnel and `computer chatgpt status`",
        )
    ]


def collect(ctx: Context, local_only: bool) -> list[Check]:
    builders: list[Callable[[], list[Check]]] = [
        lambda: [_binary(ctx, "mcp-auth-proxy")],
        lambda: [_binary(ctx, "cloudflared")] if ctx.settings.tunnel_name else [],
        lambda: [_desktop_commander(ctx), _node(), _password(ctx), _unit_files(ctx)],
        lambda: [*_units(ctx), _linger(ctx)],
        lambda: _local(ctx),
        lambda: _tunnel(ctx),
        lambda: [] if local_only else _edge(ctx),
    ]
    return [check for build in builders for check in build()]


def run(args: argparse.Namespace) -> int:
    ctx = load_context()
    checks = collect(ctx, args.local)
    if args.json:
        print(json.dumps([asdict(c) for c in checks], indent=2))
    else:
        for check in checks:
            print(f"[{'ok' if check.ok else 'FAIL'}] {check.name}: {check.detail}")
            if not check.ok and check.fix:
                print(f"       fix: {check.fix}")
    return 0 if all(c.ok for c in checks) else 3


COMMAND = Command("doctor", "diagnose the chain end to end and say how to fix it (never restarts)", configure, run)
