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
- The shim bounds what an unauthenticated client can make it hold: a request without credentials (and every OAuth step) is capped at
  1 MiB, bodies held at once are capped at 256 MiB over all connections (503 beyond that), a body must arrive within 5 minutes, at most
  256 connections get a thread, and the shim unit carries `MemoryMax=1G`.
- Hostile JSON nested past the recursion limit no longer drops a request from the access log or prints a traceback per request; a failing
  rule costs one journal line a minute. A trailing newline can no longer reach a log field.
- Failing requests to the OAuth steps and bogus-credential calls collapse like other noise, so a flood cannot roll the access log over;
  successful steps and calls are still always logged.
- The CLI's own probes (`connect`, `status`, `doctor`) log as `client=probe`, collapse among themselves and never tick a checklist step;
  a refused step counts as "something reached this PC".
- A token grant of another type than `authorization_code`/`refresh_token` (for example `client_credentials`) is never credited to a client.
- `init` stops, disables and removes units of the stack the configuration no longer names (`--tunnel-name ""` takes the tunnel down),
  says when running units need a `restart`, rejects a hostname that is not a bare DNS name (optionally `:port`); `doctor` flags units that
  are not in the configuration and names the bridge unit for a silent proxy; `quiet` exits 128+N when its child ends on signal N.
- The tunnel mode, Cloudflare login and the watchdog are not in this release.