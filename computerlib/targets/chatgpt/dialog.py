"""What the user types into ChatGPT's "Add custom MCP server" dialog, and what the known failures mean.

ChatGPT has no URL scheme, API or CLI to create a custom MCP server (checked 2026-11-08: two open feature requests, no prefill link),
so the CLI can only show every field with its value and reason, and then verify from the server side. If OpenAI ever ships a prefill
link only `prefill_url` changes. Labels are the dialog's own wording.
"""

from __future__ import annotations

import socket
from dataclasses import dataclass

SETTINGS_PAGE = "https://chatgpt.com/plugins"
PERSONAL_PAGE = "https://chatgpt.com/plugins?view=personal"


@dataclass(frozen=True)
class Field:
    label: str
    value: str
    why: str


def prefill_url(server_url: str) -> str | None:
    """A link that opens the dialog filled in; ChatGPT offers none, so there is nothing to return."""
    del server_url
    return None


def public_fields(server_url: str, name: str = "Computer", host: str | None = None) -> list[Field]:
    machine = host or socket.gethostname()
    return [
        Field("Icon (optional)", "skip", "cosmetic only"),
        Field("Name", name, "the name you @-mention in a chat; letters only avoids confusion"),
        Field("Description (optional)", f"Files and terminal on {machine}", "helps ChatGPT pick the tool; shown in the plugin list"),
        Field("Connection", "Server URL", 'not "Tunnel": this PC is reached through a public hostname'),
        Field("Server URL", server_url, "the MCP endpoint, including /mcp (copied to the clipboard)"),
        Field("Authentication", "OAuth", "the proxy runs OAuth 2.1 with dynamic client registration"),
        Field("Advanced OAuth settings", "leave closed", "ChatGPT discovers them from the server"),
        Field("I understand and want to continue", "tick it", "required: this server can run commands on this PC"),
        Field("Button", "Create as a plugin", "then install the plugin and start a NEW chat"),
    ]


def steps() -> list[str]:
    return [
        f"Open {SETTINGS_PAGE} in a signed-in ChatGPT web session (web only, not mobile).",
        'Click "+" (plus) -> "Add custom MCP server".',
        "Fill the fields below, tick the risk checkbox, click Create as a plugin.",
        "ChatGPT then sends you to the login page of this PC: enter the password (it is in the file named below, never printed).",
        f"Install the plugin ({PERSONAL_PAGE}), open a new chat, type @ and pick it.",
    ]


FAILURES: tuple[tuple[str, str], ...] = (
    (
        "Couldn't discover OAuth settings. Check the server URL or enter settings manually",
        (
            "the URL does not answer 401 with a WWW-Authenticate resource_metadata challenge: run `computer chatgpt doctor`; "
            "also check the hostname, the tunnel and that the path ends in /mcp"
        ),
    ),
    (
        "This app does not provide a browser setup URL right now",
        "turn on multi-factor authentication in ChatGPT (Settings -> Security) and retry; otherwise run `computer chatgpt doctor`",
    ),
    ("Couldn't create MCP app, try again.", "retry; nothing reached this PC, so it is on ChatGPT's side"),
    ("invalid_client later on", "the OAuth state of this PC was wiped (`end --revoke`): create the connector again"),
    ("the login page says the password is wrong", "the password is the PASSWORD value in the file shown by `computer chatgpt connect`"),
)
