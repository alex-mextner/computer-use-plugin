# Cutover: from the `.files` dc-mcp module to `computer chatgpt`

For the machine that already runs the stack from `~/.files/ubuntu/modules/dc-mcp` (work package C, done after a release of this repo is
tagged). Goal: the same public URL, the same OAuth state, the same password and the same unit names, with this CLI owning the unit
files, the shim, the pinned binaries and the logs. Nothing here is automated by this repo; it is the checklist for the person or agent
doing it. `tests/chatgpt/test_cutover_adoption.py` rehearses steps 2 and 3 on a scratch HOME and reads the `config.toml` below out of
this file, so the document cannot drift from what the CLI does.

What the switch costs: each unit restart drops the connections through it for a few seconds (ChatGPT retries). Nothing is
re-authorised: the OAuth data directory, the password and the Cloudflare tunnel are never modified or recreated. Do not do this while
a long tool call from ChatGPT is running.

## Compatibility, exactly

| Thing | Live value (module `dc-mcp`) | New value | Same? |
|---|---|---|---|
| Unit names | `dc-mcp-bridge`, `dc-mcp-shim`, `dc-mcp-tunnel` (`.service`) | `unit_prefix = "dc-mcp"` gives these three | yes |
| Unit text | hand-written, `%h`, `${DC_MCP_*}` from `~/.config/dc-mcp.env`, `Restart=always`, `StartLimitIntervalSec=0` | generated, absolute paths, same `Restart=always`, `StartLimitIntervalSec=0`, same `RestartSec` (3 / 2 / 5), same `After=`/`Wants=` chain | text differs, behaviour is the same |
| Unit files on disk | symlinks into the `.files` checkout | regular files (`init` replaces the link, never its target) | replaced |
| Ports | proxy `DC_MCP_PORT=8766`, shim `DC_MCP_SHIM_PORT=8767` | `proxy_port`, `shim_port` | yes |
| cloudflared metrics | auto-picked, `127.0.0.1:20241` today | `--metrics 127.0.0.1:20241` pinned (`metrics_port`) | yes, now fixed |
| Hostname, tunnel | `DC_MCP_HOSTNAME=dc-mcp.mextner.com`, `DC_MCP_TUNNEL=dc-local` | `hostname`, `tunnel_name` | yes; `~/.cloudflared` is never read or written by `init`, `start`, `stop`, `end`, `uninstall` |
| OAuth state | `~/.local/share/mcp-auth-proxy` (keys, BoltDB) | `data_dir` set to the same path | yes, untouched |
| Password | `~/.config/dc-mcp-auth.env` (`PASSWORD=...`, mode 600) | `password_file` set to the same path; `init` keeps the value and re-asserts mode 600 | yes, no new password |
| Access log, client table | `~/.local/state/dc-mcp/access.log`, rotated `.1 .2 .3`, 2048 KiB | `state_dir` set to `~/.local/state/dc-mcp`; same file name, same line format, same cap (2048 KiB, 3 files; not configurable here) | yes, history carries over |
| Client labels | the live Node shim labels by User-Agent only | `unverified` until a client completes a token exchange after the switch (up to 24 h): the table starts empty | changes, on purpose |
| Binaries | `~/.local/bin/{mcp-auth-proxy,cloudflared}` | `~/.local/share/computer/chatgpt/bin`, downloaded again and sha256-verified against the pin table (`mcp-auth-proxy v2.10.2`, `cloudflared 2026.10.7`) | old copies stay until `.files` drops them |
| Desktop Commander | `npx -y @wonderwhy-er/desktop-commander@latest` on every start | 0.3.1 from the bundled lock, run directly, no `npx`, no registry access at start | changes: it no longer follows releases |
| `dc-mcp-quiet`, `dc-mcp-log` | shell scripts | `computer chatgpt quiet` (the bridge's ExecStart), `computer chatgpt logs` | replaced |
| Node shim | `~/.local/share/dc-mcp-shim/shim.mjs` | `computer chatgpt shim` | replaced |
| `~/.config/dc-mcp.env` | read by the three units | read by nothing of this CLI; `dc-mcp-tool-log-prune.service` still reads it | keep the file |
| Tool-log pruning | `dc-mcp-tool-log-prune.{service,timer}`, daily | not part of this CLI | keep as is until a pruner lib lands in agent-tools |
| Lingering, `WantedBy=default.target` | on (`units.toml`) | `start` keeps it on | yes |

## Steps

Run them from a normal login shell on the machine. Do NOT run `ubuntu-tweak apply --commit` between step 3 and step 7: the engine
links the old unit leaves and would fight the regular files `init` writes (what it does on that conflict was not tested).

1. **Preconditions and a way back.**
   - `systemctl --user is-active dc-mcp-bridge dc-mcp-shim dc-mcp-tunnel dc-mcp-tool-log-prune.timer` prints four `active`.
   - `curl -si -X POST https://dc-mcp.mextner.com/mcp -d '{}'` is `401` with `www-authenticate: Bearer resource_metadata=...`.
   - `command -v node` prints `~/.local/opt/node/bin/node` (the units get the PATH of the shell that ran `init`; with another node on
     the path the unit would start Desktop Commander with that one).
   - Keep the old unit files: `mkdir -p ~/dc-mcp-cutover-backup && for u in bridge shim tunnel; do cp -L ~/.config/systemd/user/dc-mcp-$u.service ~/dc-mcp-cutover-backup/; done && cp ~/.config/dc-mcp.env ~/.config/dc-mcp-auth.env ~/dc-mcp-cutover-backup/ && chmod -R go-rwx ~/dc-mcp-cutover-backup`
     (the OAuth data directory is never written by the switch, so it is not copied: its BoltDB is live and a copy of it is not a consistent backup).
2. **Install the release** (does not touch the running stack):
   `uv tool install "hyper-computer @ git+https://github.com/alex-mextner/chatgpt-computer-use-plugin.git@v0.1.0"` and `computer --version`.
3. **Adopt the live layout**: write `~/.config/computer/chatgpt/config.toml` BEFORE `init`, so `init` reads the live paths instead of
   choosing its own:

   ```toml
   mode = "public"
   scheme = "https"
   hostname = "dc-mcp.mextner.com"
   tunnel_name = "dc-local"
   proxy_port = 8766
   shim_port = 8767
   metrics_port = 20241
   unit_prefix = "dc-mcp"
   state_dir = "~/.local/state/dc-mcp"
   data_dir = "~/.local/share/mcp-auth-proxy"
   password_file = "~/.config/dc-mcp-auth.env"
   ```

   Then `computer chatgpt init --lang en`. It prints the mode comparison, installs and verifies the pins, keeps the password
   (`password: kept in <file> (mode 600, never printed)`), replaces the three unit symlinks with regular files, reloads systemd and starts
   nothing. Expect `units: dc-mcp-bridge.service, dc-mcp-shim.service, dc-mcp-tunnel.service (written)`. Check:
   - `readlink -f ~/.config/systemd/user/dc-mcp-bridge.service` is the unit file itself (no longer a link into `.files`);
   - `computer chatgpt doctor --local` should be all `[ok]` (the old processes keep serving; only the text on disk changed). Stop on
     any `[FAIL]` and fix it before switching a unit.
4. **Switch one unit at a time, same ports, tunnel last.** After each, wait for the check, then go on:
   1. `systemctl --user restart dc-mcp-bridge`, then `computer chatgpt status` shows the proxy answering (up to 45 s: it listens only
      once Desktop Commander speaks MCP). Never start a second proxy on the data directory: BoltDB takes an exclusive file lock.
   2. `systemctl --user restart dc-mcp-shim`, then `curl -si -X POST http://127.0.0.1:8767/mcp -d '{}'` is `401` with `www-authenticate`.
   3. `systemctl --user restart dc-mcp-tunnel`, then `curl -s http://127.0.0.1:20241/ready` reports `readyConnections` above 0.
5. **Verify, all of it, from this machine:**
   - `systemctl --user is-active dc-mcp-bridge dc-mcp-shim dc-mcp-tunnel dc-mcp-tool-log-prune.timer` prints four `active`.
   - `curl -si -X POST https://dc-mcp.mextner.com/mcp -d '{}'` is `401` with `www-authenticate: Bearer resource_metadata=...`.
   - `computer chatgpt doctor` is all `[ok]`, including the public URL and the cloudflared readiness check.
   - ChatGPT runs a tool on the existing connector WITHOUT asking to log in again; then
     `computer chatgpt logs --client openai-mcp --rpc tools/call` shows it (a ChatGPT line reads `client=unverified` until its next
     token exchange, up to a day: that is the empty client table, not a failure).
   - recovery: `kill <MainPID of dc-mcp-shim>` and `kill <MainPID of dc-mcp-tunnel>` (`systemctl --user show -p MainPID ...`), each comes
     back within its `RestartSec`; `computer chatgpt status` is healthy again. A forged `User-Agent: openai-mcp/1` request from `curl`
     with a bearer token shows `client=unverified`.
   - the access log keeps being written: `ls -l ~/.local/state/dc-mcp/` shows `access.log` as `-rw-------` with a fresh mtime. Rotation
     at 2048 KiB is proven by the tests of the writer, not by filling the live log.
   - after a reboot (or the Docker boot test from agent-tools once it exists): the three units are active without a login.
6. **Roll back** at any point before step 7: `cp ~/dc-mcp-cutover-backup/dc-mcp-*.service ~/.config/systemd/user/` (this writes regular
   files with the old text; step 7's engine run re-links them), `systemctl --user daemon-reload`, then restart bridge, shim, tunnel in
   that order. The OAuth data directory and the password were never touched, so nothing needs re-authorising.
7. **In `.files`, in ONE PR, after step 5 passed:** replace the module with a thin installer (`packages.toml` `uv` entry pinned to the
   tag with a `# reason` comment, `units.toml` keeps `dc-mcp-tool-log-prune.timer`, desktop launcher and icon stay), delete the Node
   shim, the three hand-written units, `dc-mcp-quiet`, `dc-mcp-log`, the module's installer scripts and tests, the `[[coverage]]`
   rules for them, and `~/.config/dc-mcp.env` handling only if the prune timer no longer needs it. No compatibility shims. Before
   merging, `ubuntu-tweak apply --dry-run` must plan nothing for the three unit names; run `apply --commit` only after that.

## Not covered by this release

Cloudflare login / tunnel creation (`computer chatgpt login`), the bounded watchdog (`doctor --heal`), log pruning and the `tunnel`
mode arrive later; an existing tunnel and its credentials are used as they are. The finish step of the old module
(`finish-setup --step dc-mcp-cloudflare`) stays until `login` ships.
