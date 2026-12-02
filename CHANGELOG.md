# Changelog

## 0.2.0

The tunnel mode and the Cloudflare login. `public` stays the default and nothing ever switches the mode by itself.

- `init --mode tunnel --tunnel-id <id> [--tunnel-health-port 8794]`: OpenAI `tunnel-client` v0.0.17 runs Desktop Commander over stdio as
  ONE unit (`<prefix>-tunnel-client`); no proxy, shim, cloudflared or password. The tunnel-client zip is pinned (zip and member sha256,
  x86_64 and aarch64): the zip is verified before it is opened, only the `tunnel-client` member is read by its exact name and verified,
  then installed atomically. `init` refuses to switch modes while the other mode's units are installed.
- `login`: public mode keeps the Cloudflare flow (login, create the named tunnel, route the hostname with consent); tunnel mode stores the
  runtime API key from stdin (`--key-stdin`) or a hidden prompt into a 0600 file that tunnel-client reads as `file:<path>`; the key never
  appears in an argument list, a unit, the environment or any output.
- `start`, `stop`, `restart`, `end` (`--revoke` deletes the stored key), `uninstall` (`--purge` also deletes it) and `run` work in both modes.
- `status`, `doctor` and `connect` read tunnel-client's health port: `unavailable`, `not_ready`, `awaiting_poll`, `awaiting_discovery`,
  `awaiting_tool_call`, `connected`. `connect` prints the Tunnel-connection dialog fields and says `connected` only after a `tools/call`
  came through the tunnel, noting that the daemon cannot tell which OpenAI surface sent it.
- Fix: a secret written over an existing wider file keeps no old permissions (one `write_private` for the password and the key: fchmod
  0600 before the first byte, then truncate).
- Tested: the real tunnel-client v0.0.17 against a stand-in control plane and a stub stdio MCP server (opt-in). Not proven: a real ChatGPT
  tool call through OpenAI's hosted tunnel, and whether ChatGPT offers authentication `None` for a tunnel connector.

## 0.1.0

First release: `computer chatgpt` in public mode.

- `init`, `start`, `stop`, `restart`, `end`, `status`, `logs`, `doctor`, `connect`, `run`, `uninstall` (and the internal `shim`, `quiet`).
- Pinned installs: mcp-auth-proxy v2.10.2 and cloudflared 2026.10.7 (sha256), Desktop Commander 0.3.1 from a bundled lock.
- The shim: challenge header on 401, protected-resource path rewrite, SSE open comment, access log with a verified client label.
- `init` shows the mode comparison (English and Russian). The default mode stays `public`.
- `connect`: every field of ChatGPT's dialog with value and reason, and a live checklist that says "connected" only after a verified
  `tools/call`.
- `stop`, `end` and `uninstall` check that the units really are off and fail otherwise; `end --revoke` verifies the deletion.
- The tunnel mode, Cloudflare login and the watchdog are not in this release (the first two arrive in 0.2.0).
