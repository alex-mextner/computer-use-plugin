"""`computer chatgpt connect`: walk through ChatGPT's "Add custom MCP server" dialog, then WAIT and show what reached this PC.

ChatGPT cannot be pre-filled, so this prints every field with its value and reason, copies the server URL to the clipboard, opens the
right page, and then ticks a live checklist from the access log: discovery, client registration, login, token, initialize, tools/list
and a real tools/call. Only a tools/call from a client the shim could verify as ChatGPT, with a successful tool result, counts as connected.
Nothing here automates the ChatGPT page, reads its cookies or calls its undocumented backend; the password is never printed or copied.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import time
from collections.abc import Callable

from agenttools_errors import DriftError

from computerlib.targets.chatgpt import dialog
from computerlib.targets.chatgpt.accessview import LogTail
from computerlib.targets.chatgpt.checklist import STEPS, Checklist
from computerlib.targets.chatgpt.commands import Command
from computerlib.targets.chatgpt.context import Context, load_context
from computerlib.targets.chatgpt.probe import challenge_ok, local_alive
from computerlib.targets.chatgpt.stack import external_url

POLL_SECONDS = 1.0
DEFAULT_TIMEOUT_SECONDS = 600.0
CLIPBOARD_TOOLS: tuple[tuple[str, list[str]], ...] = (("wl-copy", []), ("xclip", ["-selection", "clipboard"]), ("pbcopy", []))


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--name", default="Computer", help="name to give the connector (default Computer)")
    parser.add_argument("--no-open", action="store_true", help="do not open the ChatGPT page in a browser")
    parser.add_argument("--no-copy", action="store_true", help="do not copy the server URL to the clipboard")
    parser.add_argument("--no-wait", action="store_true", help="print the fields and return, without the live checklist")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS, help="seconds to wait for the connection (default 600)")


def copy_to_clipboard(text: str) -> str | None:
    """Copy `text` with the first clipboard tool found; returns the tool name, or None when there is none or it failed."""
    for tool, extra in CLIPBOARD_TOOLS:
        path = shutil.which(tool)
        if path is None:
            continue
        # wl-copy and xclip fork a background process that serves the clipboard and inherits our pipes: capturing their output (or no
        # timeout) would wait for that process for ever.
        try:
            result = subprocess.run(
                [path, *extra], input=text, text=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=False
            )
        except subprocess.TimeoutExpired:
            continue
        if result.returncode == 0:
            return tool
    return None


def open_page(url: str) -> bool:
    opener = shutil.which("xdg-open") or shutil.which("open")
    if opener is None:
        return False
    subprocess.Popen([opener, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return True


def print_instructions(ctx: Context, name: str, url: str) -> None:
    print("Steps:")
    for number, step in enumerate(dialog.steps(), start=1):
        print(f"  {number}. {step}")
    fields = dialog.public_fields(url, name)
    width = max(len(f.label) for f in fields)
    print("\nFields:")
    for field in fields:
        print(f"  {field.label:<{width}}  {field.value}   ({field.why})")
    print(f"\nLogin password: the PASSWORD value in {ctx.layout.password_file} (never printed here)")
    print("If something fails:")
    for toast, cause in dialog.FAILURES:
        print(f"  - {toast}\n      {cause}")
    print()


def watch(
    ctx: Context,
    timeout: float,
    out: Callable[[str], None] = print,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Checklist:
    """Tail the access log from its current end, tick the checklist, and stop on `connected` or the timeout."""
    tail = LogTail(ctx.layout.access_log)
    checklist = Checklist()
    deadline = clock() + timeout
    out("Waiting for ChatGPT (Ctrl-C to stop). Create the connector now.")
    try:
        while not checklist.connected and clock() < deadline:
            for record in tail.poll():
                for event in checklist.feed(record):
                    out(f"  [{'!' if event.warning else 'x'}] {event.text}")
            if not checklist.connected:
                sleep(POLL_SECONDS)
    finally:
        tail.close()
    return checklist


def report_timeout(checklist: Checklist, out: Callable[[str], None] = print) -> None:
    pending = [text for key, text in STEPS if key not in checklist.done]
    out("Not connected yet. Still missing:")
    for text in pending:
        out(f"  [ ] {text}")
    if not checklist.heard:
        out("No request reached this PC: the click did not happen, ChatGPT failed before contacting it, or the URL is wrong.")


def run(args: argparse.Namespace) -> int:
    ctx = load_context()
    if not local_alive(ctx.settings.shim_port):
        raise DriftError(
            what="the stack is not running",
            why=f"nothing answers on 127.0.0.1:{ctx.settings.shim_port}",
            fix="run `computer chatgpt start` first",
        )
    base = external_url(ctx.settings)
    server_url = f"{base}/mcp"
    ok, detail = challenge_ok(base)
    if not ok:
        print(f"warning: the public URL does not look ready ({detail}); ChatGPT would say it could not discover the OAuth settings")
    print_instructions(ctx, args.name, server_url)
    if not args.no_copy:
        tool = copy_to_clipboard(server_url)
        print(f"server URL copied to the clipboard ({tool})" if tool else f"server URL (no clipboard tool found): {server_url}")
    if not args.no_open and not open_page(dialog.SETTINGS_PAGE):
        print(f"open {dialog.SETTINGS_PAGE} yourself (no browser opener found)")
    if args.no_wait:
        return 0
    try:
        checklist = watch(ctx, args.timeout)
    except KeyboardInterrupt:
        print("\nstopped waiting", file=sys.stderr)
        return 130
    if checklist.connected:
        print("Connected: ChatGPT ran a tool on this PC. Smoke prompt for later: ask it to run `get_config` and report the platform.")
        return 0
    report_timeout(checklist)
    raise DriftError(
        what="ChatGPT did not connect in time", why="see the missing steps above", fix="run `computer chatgpt doctor`, then connect again"
    )


COMMAND = Command("connect", "show ChatGPT's dialog fields and verify the connection live", configure, run)
