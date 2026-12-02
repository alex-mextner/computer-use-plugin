"""`computer chatgpt login`: set up the Cloudflare named tunnel for the public hostname (login, create the tunnel, route the DNS name).

Each step is skipped when it is already done, so re-running is safe. The DNS route changes the zone of the logged-in Cloudflare account,
so it asks first (`--yes` answers it). The account certificate and tunnel credentials stay in ~/.cloudflared where cloudflared keeps
them; nothing secret or identifying (tunnel id, credentials) is printed.
"""

from __future__ import annotations

import argparse
import socket
import sys
from dataclasses import replace

from agenttools_errors import MissingTargetError, UsageError

from computerlib.targets.chatgpt.cloudflare import Cloudflare
from computerlib.targets.chatgpt.commands import Command
from computerlib.targets.chatgpt.context import load_context
from computerlib.targets.chatgpt.settings import save_settings


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--tunnel-name", help="name of the Cloudflare tunnel (default: the saved one, else computer-<short hostname>)")
    parser.add_argument("--yes", action="store_true", help="create the DNS record without asking")
    parser.add_argument("--skip-dns", action="store_true", help="do not touch DNS (you route the hostname yourself)")


def _confirmed(question: str, assume_yes: bool) -> bool:
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        return False
    return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")


def run(args: argparse.Namespace) -> int:
    ctx = load_context()
    binary = ctx.layout.bin_dir / "cloudflared"
    if not binary.exists():
        raise MissingTargetError(
            what="cloudflared is not installed",
            why=f"{binary} does not exist",
            fix="run `computer chatgpt init --tunnel-name <name>` to install the pinned build, then login",
        )
    name = args.tunnel_name or ctx.settings.tunnel_name or f"computer-{socket.gethostname().split('.')[0]}"
    cloudflare = Cloudflare(binary)
    if cloudflare.logged_in():
        print("cloudflare: already logged in")
    else:
        print("cloudflare: opening the login (authorize the domain in the browser page cloudflared shows)")
        cloudflare.login()
    if cloudflare.tunnel_exists(name):
        print(f"tunnel {name}: exists")
    else:
        cloudflare.create_tunnel(name)
        print(f"tunnel {name}: created")
    if not args.skip_dns:
        if not ctx.settings.hostname:
            raise UsageError(
                what="no hostname to route", why="the config has no hostname", fix="run `computer chatgpt init --hostname <name>`"
            )
        if _confirmed(f"Create the DNS record {ctx.settings.hostname} -> tunnel {name} in your Cloudflare zone?", args.yes):
            created = cloudflare.route_dns(name, ctx.settings.hostname)
            print(f"dns {ctx.settings.hostname}: {'routed' if created else 'already routed'}")
        else:
            print(f"dns: skipped; run `cloudflared tunnel route dns {name} {ctx.settings.hostname}` yourself")
    if ctx.settings.tunnel_name != name:
        save_settings(replace(ctx.settings, tunnel_name=name))
        print(f"config: tunnel_name = {name}; run `computer chatgpt init` to write the cloudflared unit")
    return 0


COMMAND = Command("login", "set up the Cloudflare tunnel (login, create, route the hostname)", configure, run)
