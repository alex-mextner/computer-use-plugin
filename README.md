# computer

`computer` connects a chat client to this PC through an MCP server ([Desktop Commander](https://github.com/wonderwhy-er/DesktopCommanderMCP)),
so the client can run commands and edit files here. The first target is ChatGPT: `computer chatgpt <command>`.

Private repository. License: MIT.

## Install

```sh
uv tool install "hyper-computer @ git+https://github.com/alex-mextner/chatgpt-computer-use-plugin.git"
```

Needs Python 3.13, Node.js 22.12+ (Desktop Commander; `init` and `doctor` check the version), systemd `--user` for the always-on setup, and for the public mode a domain on
Cloudflare. Nothing is downloaded by "latest": every binary is pinned with its sha256 and Desktop Commander is installed from a
bundled `package-lock.json` (`npm ci --ignore-scripts`).

## Quick start (ChatGPT, public mode)

```sh
computer chatgpt init --hostname mcp.example.com --tunnel-name my-tunnel   # config, pinned installs, password, unit files
computer chatgpt start                                                      # enable and start the stack, wait until it serves
computer chatgpt connect                                                    # fields for ChatGPT's dialog, then a live checklist
computer chatgpt status
```

`init` shows the comparison below and changes nothing you did not ask for. `connect` prints every field of ChatGPT's
"Add custom MCP server" dialog with its value and reason, copies the server URL to the clipboard, opens the page and then waits.
ChatGPT cannot be pre-filled (no link, API or CLI exists), so the clicking is yours; the verification is ours: the checklist ticks from
what actually reaches this PC (OAuth discovery, client registration, login, token, `initialize`, `tools/list`) and says "connected"
only after a real `tools/call` from a client the shim could verify as ChatGPT.

## Modes

```
                              public                            tunnel
needs a domain + Cloudflare   yes                               no
needs an OpenAI Platform key  no                                yes (Tunnels Read+Use)
URL on the internet           yes (OAuth login)                 no
processes                     4 (proxy, shim, cloudflared, DC)  2 (tunnel-client, DC)
ChatGPT app must be open      no                                no
works while the PC sleeps     no                                no
request time limit            ~100 s (Cloudflare)               120 s (OpenAI)
proven on this PC             yes                               not yet
```

The default is `public` and never changes by itself. The `tunnel` mode (OpenAI Secure MCP Tunnel) is not in this release.

## How public mode runs

```
ChatGPT -> Cloudflare tunnel -> shim (127.0.0.1:8767) -> mcp-auth-proxy (127.0.0.1:8766) -> Desktop Commander (stdio)
```

- **mcp-auth-proxy** does all authentication (OAuth 2.1, dynamic client registration, PKCE, a password login page).
- **shim** adds what ChatGPT's setup needs and the proxy lacks: a `WWW-Authenticate: Bearer resource_metadata=...` challenge on every
  401 outside the login pages, the path-suffix form of `/.well-known/oauth-protected-resource`, and an SSE comment on an idle event
  stream so Cloudflare releases the headers. It also writes the access log.
- Units `computer-chatgpt-{bridge,shim,tunnel}.service` run with `Restart=always` and `StartLimitIntervalSec=0`: a crash loop or a
  network that is down at boot never leaves a unit dead for good. `start` enables lingering so the stack starts at boot.

The login password is generated locally into `~/.config/computer/chatgpt/auth.env` (mode 600). It is never printed, logged or put in
an argument list.

## Commands

| Command | What it does |
|---|---|
| `init` | choose the mode, write the config, install the pinned pieces, create the password and unit files. Flags: `--mode`, `--hostname`, `--scheme`, `--tunnel-name`, `--proxy-port`, `--shim-port`, `--lang`, `--no-install`, `--no-units` |
| `start` | enable and start the stack, wait until it serves. Flags: `--no-wait`, `--no-linger` |
| `stop` | stop the stack now (stays enabled for the next boot) |
| `restart` | restart in start order and wait until it serves |
| `end` | stop and disable; `--revoke` also deletes all OAuth sessions and registered clients. Fails (exit 1) when a unit is still running or enabled afterwards, and refuses a symlinked data dir |
| `status` | units, local probes, last request and verified ChatGPT tool calls; `--json`; exit 3 when unhealthy |
| `logs` | the compact access log. Flags: `-n`/`--lines`, `--all`, `--tool`, `--rpc`, `--status`, `--client`, `--oauth` |
| `doctor` | diagnose the chain end to end and say how to fix it, never restarts. Flags: `--local`, `--json` |
| `connect` | ChatGPT dialog fields, clipboard, live checklist. Flags: `--name`, `--no-open`, `--no-copy`, `--no-wait`, `--timeout` |
| `run` | run the stack in the foreground without systemd (development, proofs on scratch ports); `--no-tunnel` |
| `uninstall` | remove the unit files; `--purge` also deletes config, password, OAuth state, logs and binaries |
| `shim`, `quiet` | internal: what the units run. `shim` takes `--external-url`, `--listen-port`, `--upstream-port`, `--log-file` |

Exit codes: 0 ok, 1 internal error, 2 usage or configuration, 3 unhealthy or not connected, 5 something missing, 7 network, 8
permission, 127 a required tool is not installed. Failures print what, why and how to fix.

## The access log

`~/.local/state/computer/chatgpt/access.log`, one line per request, rotated by size, mode 600:

```
<ISO time> <status> <method> <path> <latency>ms client=<label> [rpc=<method>] [tool=<name>] [outcome=ok|error] [suppressed=<n>]
```

`outcome=` appears on a POST /mcp whose response the shim could read: `ok` when every JSON-RPC response in it has a `result` (and a
tool result is not `isError`), `error` otherwise (an HTTP 200 can carry a JSON-RPC error). No `outcome=` means unknown: a notification
(202, no body), a body over 16 KiB, a non-JSON body, or a line written before the field existed. Only that word is logged, never the
response. `connect` and `status` count a tool call only with `outcome=ok`.

Never written: query strings, bodies, tool arguments, Authorization headers, cookies, passwords, tokens or the full User-Agent.
`client=` is the User-Agent kind (for example `openai-mcp`) only when a second signal agrees: the call carries a token the proxy
accepted and that token belongs to an OAuth client registered with `https://chatgpt.com/...` redirect URIs. Anything else, including a
forged User-Agent, is `client=unverified`. A token request that names its client ambiguously (an `Authorization` header, a leading `?`,
a repeated `client_id`, a body too big to read whole) is attributed to nobody.

## Development

```sh
uv sync --group dev
uv run ruff check . && uv run pyright && uv run pytest -q
COMPUTER_INTEGRATION=1 COMPUTER_PROXY_BIN=/path/to/mcp-auth-proxy uv run pytest tests/chatgpt/test_end_to_end.py
```

The integration tests start the real `mcp-auth-proxy` on scratch ports with a stub MCP server behind it. Never develop against a running
install: use a scratch `HOME` and other ports (see AGENTS.md).
