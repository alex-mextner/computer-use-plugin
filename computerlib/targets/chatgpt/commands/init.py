"""`computer chatgpt init`: choose the mode, write the config, install the pinned pieces, create the password, write the unit files.

Idempotent: re-running changes only what differs (config values, a missing download, a changed unit). It never starts anything and never
changes the default mode `public` by itself: the comparison table is always shown, and `--mode` or a saved config choice is the only
way to another mode (a saved choice wins over the default, a flag wins over the saved choice).
Tunnel mode installs tunnel-client (a pinned zip, one member) and Desktop Commander, writes ONE unit, and creates no password: the
runtime key is stored by `login`.
"""

from __future__ import annotations

import argparse
import os
import shutil
from dataclasses import replace

from agenttools_errors import UsageError

from computerlib.targets.chatgpt import compare
from computerlib.targets.chatgpt.commands import Command
from computerlib.targets.chatgpt.install import ensure_binary, ensure_desktop_commander, ensure_zip_member
from computerlib.targets.chatgpt.password import ensure_password
from computerlib.targets.chatgpt.pins import binary_pin, zip_member_pin
from computerlib.targets.chatgpt.processes import TUNNEL_SERVICE, processes
from computerlib.targets.chatgpt.settings import MODES, Layout, Settings, load_settings, save_settings, validate
from computerlib.targets.chatgpt.stack import SERVICES, unit_launcher
from computerlib.targets.chatgpt.systemd import Systemd
from computerlib.targets.chatgpt.tunnel import has_key, require_tunnel_id
from computerlib.targets.chatgpt.units import render_unit, unit_name


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--mode", choices=MODES, help="connection mode (default: the saved choice, else public)")
    parser.add_argument("--hostname", help="public hostname of the connector, e.g. dc.example.com (public mode)")
    parser.add_argument("--scheme", choices=("https", "http"), help="http only for local development on a scratch port (default https)")
    parser.add_argument("--tunnel-name", help="Cloudflare named tunnel that serves the hostname (leave out to run without cloudflared)")
    parser.add_argument("--tunnel-id", help="OpenAI tunnel id to serve, tunnel_... (tunnel mode)")
    parser.add_argument(
        "--tunnel-health-port", type=int, help="loopback port of tunnel-client's health endpoint (tunnel mode, default 8794)"
    )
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
            "tunnel_id": args.tunnel_id,
            "tunnel_health_port": args.tunnel_health_port,
        }.items()
        if value is not None
    }
    return validate(replace(saved, **changes))


def _pinned(name: str, pin: object | None) -> None:
    if pin is None:
        raise UsageError(what=f"no pinned {name} for this CPU", why="the pin table covers x86_64 and aarch64", fix="install it by hand")


def _install_tunnel_client(layout: Layout) -> list[str]:
    zip_pin = zip_member_pin("tunnel-client")
    if zip_pin is None:
        _pinned("tunnel-client", None)
        return []
    installed = ensure_zip_member(zip_pin, layout.bin_dir)
    return [f"tunnel-client {zip_pin.version}: {'installed' if installed.changed else 'already installed'}"]


def _install_public_binaries(settings: Settings, layout: Layout) -> list[str]:
    done: list[str] = []
    for name in ["mcp-auth-proxy", *(["cloudflared"] if settings.tunnel_name else [])]:
        pin = binary_pin(name)
        if pin is None:
            _pinned(name, None)
            continue
        installed = ensure_binary(pin, layout.bin_dir)
        done.append(f"{name} {pin.version}: {'installed' if installed.changed else 'already installed'}")
    return done


def _install(settings: Settings, layout: Layout) -> list[str]:
    done = _install_tunnel_client(layout) if settings.mode == "tunnel" else _install_public_binaries(settings, layout)
    dc = ensure_desktop_commander(layout.desktop_commander_dir, shutil.which("npm"))
    done.append(f"desktop-commander: {'installed' if dc.changed else 'already installed'}")
    return done


def _refuse_other_mode_units(settings: Settings, layout: Layout) -> None:
    """Switching modes with the other mode's units still installed would leave two stacks fighting over one ChatGPT connector."""
    foreign = SERVICES if settings.mode == "tunnel" else (TUNNEL_SERVICE,)
    present = [name for name in (unit_name(settings.unit_prefix, service) for service in foreign) if (layout.unit_dir / name).exists()]
    if present:
        raise UsageError(
            what=f"units of the other mode are installed: {', '.join(present)}",
            why=f"`--mode {settings.mode}` would run next to them; the mode never switches by itself",
            fix="run `computer chatgpt uninstall` (it removes the units, keeps your data) and then init again",
        )


def _require_mode_inputs(settings: Settings) -> None:
    if settings.mode == "tunnel":
        require_tunnel_id(settings.tunnel_id)
    elif not settings.hostname:
        raise UsageError(
            what="no public hostname",
            why="public mode serves ChatGPT through a hostname you own",
            fix="run `computer chatgpt init --hostname <name>` (and `--tunnel-name <cloudflare tunnel>` to run cloudflared)",
        )


def _prepare_secret(settings: Settings, layout: Layout) -> None:
    if settings.mode == "tunnel":
        state = "present" if has_key(layout.tunnel_key_file) else "not stored yet (run `computer chatgpt login`)"
        print(f"runtime key: {state} in {layout.tunnel_key_file} (mode 600, never printed)")
    else:
        created = ensure_password(layout.password_file)
        print(f"password: {'created' if created else 'kept'} in {layout.password_file} (mode 600, never printed)")


def _write_units(settings: Settings, layout: Layout) -> None:
    units = {
        unit_name(settings.unit_prefix, p.name): render_unit(p, settings.unit_prefix) for p in processes(settings, layout, unit_launcher())
    }
    changed = Systemd(layout.unit_dir).install(units)
    print(f"units: {', '.join(units)} ({'written' if changed else 'unchanged'}) in {layout.unit_dir}")


def run(args: argparse.Namespace) -> int:
    settings = _apply_flags(load_settings(), args)
    lang = args.lang or compare.language_from_environment(os.environ.get("LANG", ""))
    print(compare.render(lang))
    _require_mode_inputs(settings)
    layout = Layout.of(settings)
    if not args.no_units:
        _refuse_other_mode_units(settings, layout)
    print(f"config: {save_settings(settings)}")
    _prepare_secret(settings, layout)
    if not args.no_install:
        for line in _install(settings, layout):
            print(line)
    if not args.no_units:
        _write_units(settings, layout)
    if settings.mode == "tunnel":
        print("next: computer chatgpt login (stores the runtime key), computer chatgpt start, then computer chatgpt connect")
    else:
        print("next: computer chatgpt start, then computer chatgpt connect")
    return 0


COMMAND = Command("init", "choose the mode, install the pinned pieces, create the password and unit files", configure, run)
