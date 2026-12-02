"""`computer chatgpt init`: choose the mode, write the config, install the pinned pieces, create the password, write the unit files.

Idempotent: re-running changes only what differs (config values, a missing download, a changed unit). It never starts anything and never
changes the default mode `public` by itself: the comparison table is always shown, and `--mode` or a saved config choice is the only
way to another mode.
"""

from __future__ import annotations

import argparse
import os
import shutil
from dataclasses import replace

from agenttools_errors import UsageError

from computerlib.targets.chatgpt import compare
from computerlib.targets.chatgpt.commands import Command
from computerlib.targets.chatgpt.install import ensure_binary, ensure_desktop_commander
from computerlib.targets.chatgpt.lifecycle import present_unit_names
from computerlib.targets.chatgpt.password import ensure_password
from computerlib.targets.chatgpt.pins import binary_pin
from computerlib.targets.chatgpt.settings import MODES, Layout, Settings, load_settings, save_settings, validate
from computerlib.targets.chatgpt.stack import stack, unit_launcher
from computerlib.targets.chatgpt.systemd import Systemd
from computerlib.targets.chatgpt.units import render_unit, unit_name


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--mode", choices=MODES, help="connection mode (default: the saved choice, else public)")
    parser.add_argument("--hostname", help="public hostname of the connector, e.g. dc.example.com (public mode)")
    parser.add_argument("--scheme", choices=("https", "http"), help="http only for local development on a scratch port (default https)")
    parser.add_argument("--tunnel-name", help="Cloudflare named tunnel that serves the hostname (leave out to run without cloudflared)")
    parser.add_argument("--proxy-port", type=int, help="loopback port of mcp-auth-proxy (default 8766)")
    parser.add_argument("--shim-port", type=int, help="loopback port of the shim, where the tunnel points (default 8767)")
    parser.add_argument("--lang", choices=compare.LANGUAGES, help="language of the comparison table (default: from LANG)")
    parser.add_argument("--no-install", action="store_true", help="do not download or install anything")
    parser.add_argument("--no-units", action="store_true", help="do not write systemd unit files")


def _apply_flags(saved: Settings, args: argparse.Namespace) -> Settings:
    changes = {
        key: value
        for key, value in {
            "mode": args.mode,
            "scheme": args.scheme,
            "hostname": args.hostname,
            "tunnel_name": args.tunnel_name,
            "proxy_port": args.proxy_port,
            "shim_port": args.shim_port,
        }.items()
        if value is not None
    }
    return validate(replace(saved, **changes))


def _install(settings: Settings, layout: Layout) -> list[str]:
    done: list[str] = []
    wanted = ["mcp-auth-proxy"] + (["cloudflared"] if settings.tunnel_name else [])
    for name in wanted:
        pin = binary_pin(name)
        if pin is None:
            raise UsageError(what=f"no pinned {name} for this CPU", why="the pin table covers x86_64 and aarch64", fix="install it by hand")
        installed = ensure_binary(pin, layout.bin_dir)
        done.append(f"{name} {pin.version}: {'installed' if installed.changed else 'already installed'}")
    dc = ensure_desktop_commander(layout.desktop_commander_dir, shutil.which("npm"), shutil.which("node"))
    done.append(f"desktop-commander: {'installed' if dc.changed else 'already installed'}")
    return done


def _remove_unlisted_units(systemd: Systemd, layout: Layout, prefix: str, wanted: set[str]) -> list[str]:
    """Stop, disable and delete the units of this stack that the configuration no longer names (`--tunnel-name ""` drops the tunnel):
    a leftover tunnel unit would keep the PC reachable from the internet, and its `Wants=` would bring the stack back at every boot."""
    leftover = [name for name in present_unit_names(systemd, layout, prefix) if name not in wanted]
    if leftover:
        systemd.disable_now(leftover)
        systemd.remove(leftover)
    return leftover


def _install_units(settings: Settings, layout: Layout) -> None:
    systemd = Systemd(layout.unit_dir)
    units = {
        unit_name(settings.unit_prefix, p.name): render_unit(p, settings.unit_prefix) for p in stack(settings, layout, unit_launcher())
    }
    changed = systemd.install(units)
    print(f"units: {', '.join(units)} ({'written' if changed else 'unchanged'}) in {layout.unit_dir}")
    running = [name for name in units if changed and systemd.state(name).active == "active"]
    if running:
        print(f"running with the old unit files: {', '.join(running)}; run `computer chatgpt restart` to apply the change")
    gone = _remove_unlisted_units(systemd, layout, settings.unit_prefix, set(units))
    if gone:
        print(f"removed (no longer in the configuration): {', '.join(gone)}")


def run(args: argparse.Namespace) -> int:
    settings = _apply_flags(load_settings(), args)
    lang = args.lang or compare.language_from_environment(os.environ.get("LANG", ""))
    print(compare.render(lang))
    if settings.mode != "public":
        raise UsageError(
            what="the tunnel mode is not available in this release",
            why="only the public mode has a backend so far",
            fix="use `computer chatgpt init` (public mode)",
        )
    if not settings.hostname:
        raise UsageError(
            what="no public hostname",
            why="public mode serves ChatGPT through a hostname you own",
            fix="run `computer chatgpt init --hostname <name>` (and `--tunnel-name <cloudflare tunnel>` to run cloudflared)",
        )
    layout = Layout.of(settings)
    path = save_settings(settings)
    print(f"config: {path}")
    print(f"password: {'created' if ensure_password(layout.password_file) else 'kept'} in {layout.password_file} (mode 600, never printed)")
    if not args.no_install:
        for line in _install(settings, layout):
            print(line)
    if not args.no_units:
        _install_units(settings, layout)
    print("next: computer chatgpt start, then computer chatgpt connect")
    return 0


COMMAND = Command("init", "choose the mode, install the pinned pieces, create the password and unit files", configure, run)
