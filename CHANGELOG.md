# Changelog

## 0.1.0

First release: `computer chatgpt` in public mode.

- `init`, `start`, `stop`, `restart`, `end`, `status`, `logs`, `doctor`, `connect`, `run`, `uninstall` (and the internal `shim`, `quiet`).
- Pinned installs: mcp-auth-proxy v2.10.2 and cloudflared 2026.10.7 (sha256), Desktop Commander 0.3.1 from a bundled lock.
- The shim: challenge header on 401, protected-resource path rewrite, SSE open comment, access log with a verified client label.
- `init` shows the mode comparison (English and Russian). The default mode stays `public`.
- `connect`: every field of ChatGPT's dialog with value and reason, and a live checklist that says "connected" only after a verified
  `tools/call`.
- `stop`, `end` and `uninstall` check that the units really are off and fail otherwise; `end --revoke` verifies the deletion.
- The tunnel mode, Cloudflare login and the watchdog are not in this release.
