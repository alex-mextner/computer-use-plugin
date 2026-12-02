# computer

`computer` connects a chat client to this PC through an MCP server ([Desktop Commander](https://github.com/wonderwhy-er/DesktopCommanderMCP)),
so the client can run commands and edit files here. The first target is ChatGPT: `computer chatgpt <command>`.

Private repository. License: MIT.

## Install

```sh
uv tool install "hyper-computer @ git+https://github.com/alex-mextner/chatgpt-computer-use-plugin.git"
```

Needs Python 3.13, Node.js 20+ (Desktop Commander), systemd `--user` for the always-on setup, and for the public mode a domain on
Cloudflare (for the tunnel mode an OpenAI Platform tunnel and key instead). Nothing is downloaded by "latest": every binary is pinned with its sha256 and Desktop Commander is installed from a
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

The default is `public` and never changes by itself: no command, no fallback and no detected prerequisite switches to `tunnel`; only
`init --mode tunnel` does, explicitly. A saved choice wins over the default, a flag wins over the saved choice, and `init` refuses to
switch while the other mode's units are installed (`uninstall` first).

## Tunnel mode (experimental)

OpenAI's `tunnel-client` v0.0.17 runs the pinned Desktop Commander over stdio and relays ChatGPT's requests through OpenAI's own tunnel
service: no domain, no Cloudflare, no proxy or shim, nothing listening on the internet. One unit, `computer-chatgpt-tunnel-client.service`.

```sh
computer chatgpt init --mode tunnel --tunnel-id tunnel_...   # pinned tunnel-client + Desktop Commander, one unit
computer chatgpt login --key-stdin < runtime-key              # store the runtime API key (or run login for a hidden prompt)
computer chatgpt start                                        # waits until tunnel-client is ready and polling OpenAI
computer chatgpt connect                                      # Tunnel-connection fields for ChatGPT, then a live checklist
```

- You need an OpenAI Platform tunnel, associated with your ChatGPT workspace, and a runtime API key restricted to **Tunnels Read+Use**.
  Create both in the Platform; this tool never creates or manages them.
- The key is stored in `~/.config/computer/chatgpt/tunnel.key` (mode 600, even over an older wider file) and reaches the daemon as
  `file:<path>`: never in an argument list, the environment, a unit, a log or any output. It is never read from an argument: `login`
  takes it from standard input (`--key-stdin`) or a hidden prompt. `end --revoke` deletes the local copy (revoke the key in the
  Platform too); `uninstall --purge` deletes it with the rest.
- The tunnel id (`tunnel_` + 32 characters) is validated at `init` and `start`. Exactly one daemon may serve a tunnel id (stdio limit),
  so never reuse an id that another `tunnel-client` already serves. The health endpoint is `127.0.0.1:8794` (`--tunnel-health-port`).
- Installs: only the `tunnel-client` member of the pinned release zip (the zip's sha256 is checked before it is opened, the member's
  after it is extracted; the bundled `cloudflared` and the rest are never extracted).
- `status`, `doctor` and the `connect` checklist read the daemon's own health port: `unavailable`, `not_ready`, `awaiting_poll` (the control
  plane has not accepted the key / id / network), `awaiting_discovery`, `awaiting_tool_call`, `connected`. Counters are baselined when the
  watch starts. `connected` means a `tools/call` came through **your tunnel**; the daemon cannot say which OpenAI surface (ChatGPT, Codex,
  the Responses API) sent it, so unlike the public mode no client label is verified.
- `connect` prints the dialog fields of a Tunnel connection: Connection `Tunnel`, the tunnel id, authentication `None`, the 120 s per-request
  budget and the one-daemon-per-tunnel rule. Anyone in your OpenAI org/workspace with Tunnels Use can attach the tunnel, and Desktop
  Commander is a shell: use a personal org/workspace or keep the association tight.

**Proven** (tests): the real `tunnel-client` v0.0.17 binary, started with the generated command line against a stand-in control plane and a
stub stdio MCP server, polls with the key from its file, forwards `initialize`, `tools/list` and `tools/call`, posts the answers, and the
state machine above follows it (opt-in: `COMPUTER_INTEGRATION=1 COMPUTER_TUNNEL_BIN=<binary>`). Everything else runs hermetically against a
fake systemd and a stand-in health endpoint.

**Not proven**: a real ChatGPT tool call through OpenAI's hosted tunnel on this machine; whether ChatGPT offers authentication `None` for a
tunnel connector (the field list says so, the dialog may differ); that the 120 s budget suits long Desktop Commander calls.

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
| `init` | choose the mode (default `public`), write the config, install the pinned pieces, create the password (public) and unit files. Flags: `--mode`, `--hostname`, `--scheme`, `--tunnel-name`, `--tunnel-id`, `--tunnel-health-port`, `--proxy-port`, `--shim-port`, `--lang`, `--no-install`, `--no-units` |
| `login` | public: Cloudflare login, create the named tunnel, route the hostname (asks before touching DNS). Flags: `--tunnel-name`, `--yes`, `--skip-dns`. Tunnel mode: store the runtime API key. Flag: `--key-stdin` |
| `start` | enable and start the stack, wait until it serves. Flags: `--no-wait`, `--no-linger` |
| `stop` | stop the stack now (stays enabled for the next boot) |
| `restart` | restart in start order and wait until it serves |
| `end` | stop and disable; `--revoke` also deletes all OAuth sessions and registered clients (tunnel mode: the stored runtime key). Fails (exit 1) when a unit is still running or enabled afterwards, and refuses a symlinked data dir |
| `status` | units, local probes, last request and verified ChatGPT tool calls (tunnel mode: the daemon's state and counters); `--json`; exit 3 when unhealthy |
| `logs` | the compact access log. Flags: `-n`/`--lines`, `--all`, `--tool`, `--rpc`, `--status`, `--client`, `--oauth` |
| `doctor` | diagnose the chain end to end and say how to fix it, never restarts (tunnel mode: its own chain, nothing public). Flags: `--local`, `--json` |
| `connect` | ChatGPT dialog fields, clipboard, live checklist. Flags: `--name`, `--no-open`, `--no-copy`, `--no-wait`, `--timeout` |
| `run` | run the stack in the foreground without systemd (development, proofs on scratch ports); `--no-tunnel` (public mode) |
| `uninstall` | remove the unit files; `--purge` also deletes config, password, tunnel key, OAuth state, logs and binaries |
| `shim`, `quiet` | internal: what the units run. `shim` takes `--external-url`, `--listen-port`, `--upstream-port`, `--log-file` |

Exit codes: 0 ok, 1 internal error, 2 usage or configuration, 3 unhealthy or not connected, 5 something missing, 7 network, 8
permission, 127 a required tool is not installed. Failures print what, why and how to fix.

## The access log

`~/.local/state/computer/chatgpt/access.log`, one line per request, rotated by size, mode 600:

```
<ISO time> <status> <method> <path> <latency>ms client=<label> [rpc=<method>] [tool=<name>] [suppressed=<n>]
```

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
COMPUTER_INTEGRATION=1 COMPUTER_TUNNEL_BIN=/path/to/tunnel-client uv run pytest tests/chatgpt/test_tunnel_end_to_end.py
```

The integration tests start the real `mcp-auth-proxy`, or the real `tunnel-client` against a stand-in control plane, on scratch ports with a stub MCP server behind it. Never develop against a running
install: use a scratch `HOME` and other ports (see AGENTS.md).
