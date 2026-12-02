"""`computer chatgpt login`: public mode: set up the Cloudflare named tunnel for the public hostname (login, create the tunnel, route
the DNS name). Tunnel mode: store the OpenAI runtime API key (Tunnels Read+Use) for tunnel-client.

Each step is skipped when it is already done, so re-running is safe. The DNS route changes the zone of the logged-in Cloudflare account,
so it asks first (`--yes` answers it). The account certificate and tunnel credentials stay in ~/.cloudflared where cloudflared keeps
them; nothing secret or identifying (tunnel id, credentials) is printed.

Tunnel mode never takes the key as an argument (it would sit in the process list and the shell history): `--key-stdin` reads one line
from standard input, otherwise a hidden prompt asks for it. It is written to a 0600 file (`tunnel.key` next to config.toml), which
tunnel-client reads as `file:<path>`; it is never echoed, printed or logged. login never changes the mode.
"""

from __future__ import annotations

import argparse
import getpass
import socket
import sys
from dataclasses import replace

from agenttools_errors import MissingTargetError, UsageError

from computerlib.targets.chatgpt.cloudflare import Cloudflare
from computerlib.targets.chatgpt.commands import Command
from computerlib.targets.chatgpt.context import Context, load_context
from computerlib.targets.chatgpt.settings import save_settings
from computerlib.targets.chatgpt.tunnel import write_key


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--tunnel-name", help="name of the Cloudflare tunnel (default: the saved one, else computer-<short hostname>)")
    parser.add_argument("--yes", action="store_true", help="create the DNS record without asking")
    parser.add_argument(
        "--key-stdin", action="store_true", help="tunnel mode: read the runtime API key from standard input (else a hidden prompt)"
    )
    parser.add_argument("--skip-dns", action="store_true", help="do not touch DNS (you route the hostname yourself)")


def _confirmed(question: str, assume_yes: bool) -> bool:
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        return False
    return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")


def _read_key(from_stdin: bool) -> str:
    if from_stdin:
        key = sys.stdin.readline().strip()
    elif sys.stdin.isatty():
        key = getpass.getpass("OpenAI runtime API key (Tunnels Read+Use; input is hidden): ").strip()
    else:
        raise UsageError(
            what="no terminal to ask for the key",
            why="the key is never taken from an argument, and standard input is not a terminal",
            fix="pipe it in: `computer chatgpt login --key-stdin < keyfile`",
        )
    if not key or any(c.isspace() for c in key):
        raise UsageError(what="that is not a runtime API key", why="it is empty or contains whitespace", fix="paste the key as one line")
    return key


def run_tunnel(ctx: Context, args: argparse.Namespace) -> int:
    if args.tunnel_name or args.yes or args.skip_dns:
        raise UsageError(
            what="--tunnel-name, --yes and --skip-dns belong to the public mode",
            why="in tunnel mode login only stores the runtime key",
            fix="drop them",
        )
    write_key(ctx.layout.tunnel_key_file, _read_key(args.key_stdin))
    print(f"runtime key stored in {ctx.layout.tunnel_key_file} (mode 600, never printed)")
    print("next: computer chatgpt start (or restart, when it is already running)")
    return 0


def _ensure_cloudflare_tunnel(cloudflare: Cloudflare, name: str) -> None:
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


def _route_hostname(cloudflare: Cloudflare, ctx: Context, name: str, assume_yes: bool) -> None:
    hostname = ctx.settings.hostname
    if not hostname:
        raise UsageError(what="no hostname to route", why="the config has no hostname", fix="run `computer chatgpt init --hostname <name>`")
    if _confirmed(f"Create the DNS record {hostname} -> tunnel {name} in your Cloudflare zone?", assume_yes):
        created = cloudflare.route_dns(name, hostname)
        print(f"dns {hostname}: {'routed' if created else 'already routed'}")
    else:
        print(f"dns: skipped; run `cloudflared tunnel route dns {name} {hostname}` yourself")


def run(args: argparse.Namespace) -> int:
    ctx = load_context()
    if ctx.settings.mode == "tunnel":
        return run_tunnel(ctx, args)
    if args.key_stdin:
        raise UsageError(what="--key-stdin belongs to tunnel mode", why="the public mode logs in to Cloudflare", fix="drop the flag")
    binary = ctx.layout.bin_dir / "cloudflared"
    if not binary.exists():
        raise MissingTargetError(
            what="cloudflared is not installed",
            why=f"{binary} does not exist",
            fix="run `computer chatgpt init --tunnel-name <name>` to install the pinned build, then login",
        )
    name = args.tunnel_name or ctx.settings.tunnel_name or f"computer-{socket.gethostname().split('.')[0]}"
    cloudflare = Cloudflare(binary)
    _ensure_cloudflare_tunnel(cloudflare, name)
    if not args.skip_dns:
        _route_hostname(cloudflare, ctx, name, args.yes)
    if ctx.settings.tunnel_name != name:
        save_settings(replace(ctx.settings, tunnel_name=name))
        print(f"config: tunnel_name = {name}; run `computer chatgpt init` to write the cloudflared unit")
    return 0


COMMAND = Command(
    "login", "public: set up the Cloudflare tunnel (login, create, route the hostname); tunnel: store the runtime key", configure, run
)
