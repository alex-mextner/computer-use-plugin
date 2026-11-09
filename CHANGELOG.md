# Changelog

## 0.1.0

First release: `computer chatgpt` in public mode.

- `init`, `start`, `stop`, `restart`, `end`, `status`, `logs`, `doctor`, `connect`, `run`, `uninstall` (and the internal `shim`, `quiet`).
- Pinned installs: mcp-auth-proxy v2.10.2 and cloudflared 2026.10.7 (sha256), Desktop Commander 0.3.1 from a bundled lock.
- The shim: challenge header on 401, protected-resource path rewrite, SSE open comment, access log with a verified client label.
- `init` shows the mode comparison (English and Russian). The default mode stays `public`.
- `connect`: every field of ChatGPT's dialog with value and reason, and a live checklist that says "connected" only after a verified
  `tools/call`.
- `init` and `doctor` check that Node.js is 22.12 or newer (Desktop Commander's requirement) before running `npm ci`.
- The access log gains `outcome=ok|error` for POST /mcp; `connect` and `status` count a tool call only when the tool returned a result,
  not an HTTP 200 that carries a JSON-RPC error.
- `stop`, `end` and `uninstall` check that the units really are off and fail otherwise; `end --revoke` verifies the deletion.
- The shim never buffers a whole stream for a client that stopped reading, ends the upstream connection when a client leaves an idle
  stream, closes the connection after an upstream response that was cut short, and attributes no token to a client when the request
  names it ambiguously (repeated `Authorization`/`Content-Type`, a leading `?`, a repeated `client_id`).
- The foreground `run` and the privacy filter of `quiet` cover process groups and both output streams of the proxy.
- The tunnel mode, Cloudflare login and the watchdog are not in this release.
