# Changelog

## 0.6.4

- A call to a fleet machine that is not reachable yet is retried instead of failing at the first refusal (#95). A machine that has
  just rebooted (sshd up before the tailscale interface, a board still booting) refused ssh for a few seconds and `list_machines`
  and the call said `offline`. Starting a member's session now tries again with short pauses (1, 2, 4, 8 s) when the failure is
  one that time cures (connection refused, timed out, no route, name not resolved, connection dropped during login, or any other
  ssh exit 255 that does not name a cause that needs you), for the new `[settings] connect_retry_seconds` (default 60, `0` turns it
  off, otherwise 10 to 80 because the connector cuts a request at about 100 s), counted from the call's arrival. A retry begins only
  with its pause and 6 s for the attempt still inside the budget, and every attempt gets the whole `connect_timeout` unless that
  would run past 80 s after the call arrived. A key that is refused, a host key that changed
  or is not pinned, a `computer` that is missing, too old or not executable, an ssh that cannot negotiate or is misconfigured, and
  a Desktop Commander that does not answer the handshake within `connect_timeout` are not retried and fail at once as before.
  Calls queued behind a start that failed take its failure as their answer and start nothing. The answer, when the budget is used
  up, names the last cause and the number of attempts. Editing or disabling the machine in `fleet.toml` ends the retries before
  the next attempt. Each retry is a `fleet: machine=<name> retry=<n> in_s=<pause> state=<state> reason="..."` line in the bridge
  journal, followed by `retry=ok` or `retry=gave-up`. While a call retries, `list_machines` shows the machine as `starting` and its
  reason names the last failure; probes (`list_machines` for an idle machine, `fleet status`, `fleet doctor`) are still one attempt
  limited by `connect_timeout`. `latency_ms` is the attempt that worked. `fleet.toml` gets `connect_retry_seconds` written only when
  it is not the default, so a 0.6.1 hub still reads a file saved by this version.

## 0.6.3

- `computer mcp install` no longer downloads puppeteer's Chrome for Testing (about 150 MB) and no longer warns that "the browser for
  PDF output was not downloaded" (#97). `computer` does not provide `write_pdf`, so nothing needs the browser; `npm ci
  --ignore-scripts` (unchanged) never runs puppeteer's own download. Removed with it: the direct `node install.mjs` run, the
  `node-options` lookup that fed it and its tests. An already downloaded browser in `~/.cache/puppeteer` is left alone.

## 0.6.2

- `computer` no longer reports `write_pdf` or AppArmor as a gap (#94). Removed: the AppArmor/userns detector (`pdf_sandbox`), the
  `warning:` it added to `computer mcp install` (so `computer claude install` and `computer chatgpt install`), the `[warn] pdf:` line
  of `computer claude status`, the `write_pdf` column and detail line of `computer chatgpt fleet status`, and the `write_pdf` field of
  `list_machines`, of `fleet status --json` and of a member's identity under `_meta["computer/member"]`. The terminal-only ChatGPT
  profile already withheld `write_pdf` (it is not in `TERMINAL_TOOLS`) and still does. Nothing on a machine's OS (an AppArmor
  profile) is needed or touched. The puppeteer browser download of `mcp install` stays and still only warns on failure.

## 0.6.1

- `list_machines` no longer reports a slow-starting machine as unreachable (#88). Its probe used `min(connect_timeout, 10 s)`, so a
  cold start of 12-21 s (a small aarch64 board whose Desktop Commander has just been stopped by `idle_seconds`) was cut off at 10 s
  whatever `[settings] connect_timeout` said. The probe now waits `connect_timeout`, the same limit a call to that machine uses.
  The probes run at once and the call answers within `connect_timeout` + 10 s (never more than 80 s, counted from when the call
  arrives) whatever a machine does. A machine that a call is already starting, or whose probe is still within what a handshake
  may take when the call has to answer, has the new state `starting` ("waking up, ask again shortly", not `unreachable`); a probe
  that has run longer than a ping plus `connect_timeout` is `unreachable` and says the probe is stuck. A probe still running is
  never started twice on a machine, and its outcome is kept for the next call (a probe is now stamped when its handshake ends, not
  when it began, so a 40 s cold start is still fresh enough to be reused). A handshake that does not end within `connect_timeout`
  is `unreachable` and the reason always names the timeout. A session that did not answer a ping is now forgotten, not left
  registered beside the status of the probe that replaced it.
- README: `fleet add`, `fleet remove` and `fleet install` need a bridge restart (`systemctl --user restart
  computer-chatgpt-bridge`, or `<unit-prefix>-bridge`) before the public `tools/list` shows `machine` and `list_machines` (#87). The
  old claim that no restart is needed was wrong. A restart ends all member sessions and can answer one request 502.

## 0.6.0

- One ChatGPT connector can now drive several of your machines (#81). `computer chatgpt fleet add <name> <ssh-target>` lists a machine
  in `fleet.toml`; with members listed, the hub's `computer mcp serve` gives every tool an optional `machine` argument (an enum of
  `local` and the members, default `local`) and adds one tool, `list_machines` (state `online`, `offline`, `pending-auth`,
  `unreachable` or `disabled` with the reason, last seen, host name, OS and CPU, versions, memory, whether `write_pdf` works). A
  call with `machine=<member>` is sent, minus `machine`, over one persistent `ssh` stdio session per member to
  `computer mcp serve --local-only` there, so a PID survives between calls; sessions start on first use, restart after a failure,
  close after `idle_seconds` and have a per-call timeout (`call_timeout`); an unreachable, slow or misconfigured member answers
  with an `isError` result naming it and never delays another machine or `tools/list`. Answers of `start_process` and
  `list_sessions` end with `[machine: <name>]`. Each forwarded call logs `machine`, tool, status and milliseconds to stderr, never
  arguments or output. Without members in `fleet.toml` nothing changes.
- The hub reaches members with a dedicated ed25519 key (`~/.config/computer/chatgpt/fleet/id_ed25519`, mode 600, only the public
  half is ever printed), authorised on a member as
  `command="<computer> mcp serve --local-only",restrict ssh-ed25519 ...` (proven against a real sshd: no other command, no pty, no
  forwarding), with `StrictHostKeyChecking=yes` against a fleet `known_hosts` seeded from your own trusted host keys or from a
  scanned fingerprint you compare and confirm by re-running with `--yes` (only the keys the first run showed, within 10 minutes,
  are pinned). The session never reads your own ssh configuration (`-F /dev/null`, target resolved once with `ssh -G`), so none of
  your keys can log the hub in: a member without the hub key is `pending-auth`. `authorized_keys` is rewritten through a temporary
  file, never truncated in place, and login-shell noise is not mixed into it. `fleet add` on a listed member changes only the flags
  given (new `--enabled`); `fleet add --disabled` never contacts the machine.
- `computer chatgpt fleet install <name>` installs, in user space and without sudo, a pinned `uv` and (when `node` is missing or
  older than Desktop Commander 0.3.2's 22.12) a pinned Node.js, both sha256-verified, then this release's `computer` and its
  Desktop Commander lockfile install, then authorises the hub key last; a dry run without `--yes`, idempotent, and a missing `git`
  or `curl` is reported before anything changes. `fleet remove [--revoke]` (a failed revoke removes the member anyway and exits 7
  saying the key is still authorised), `fleet list`, `fleet status [--json] [--refresh]` (probe cached for 30 s; exit 3 on an
  enabled member that is not online or has drifted, disabled members never fail it) and `fleet doctor` complete it; `status` reports version
  drift of `computer` and Desktop Commander against the hub, per-machine memory and `write_pdf` availability (aarch64 has no
  Chrome for Testing).
- `computer mcp serve --local-only` is what a member runs: it never acts as a hub and reports its identity under
  `_meta["computer/member"]` in the `initialize` answer. `tests/test_docs_sync.py` now also checks the README against sub-commands.
- Hub hardening from review: cancelling a call to a member ends it at once; a call that names a machine other than `local` with no
  member configured is refused instead of running on the hub; a `fleet.toml` edit that moves a member to another `ssh`, `user` or
  `computer` replaces its session; `list_machines` runs one probe round at a time and reuses a status younger than 30 s; member
  output is read buffered; a failure is attributed to ssh's own words from before the handshake only; `[settings]` timeouts must
  be above 0 and at most 86400, counts may not be negative; `fleet/status.json` is written under a lock; units carry a custom
  `XDG_CONFIG_HOME` like `XDG_DATA_HOME` (run `computer chatgpt init` again to refresh them).

## 0.5.0

- ChatGPT's public and tunnel launchers select the new `computer mcp serve --terminal-only` profile. It exposes seven
  terminal/process tools with their original schemas and safety annotations, withholds interactive file previews/resources,
  and rejects stale hidden-tool or UI-origin calls without executing them (public mode may reject hidden tools at the proxy). File work uses bounded shell commands;
  generic MCP and Claude retain their existing tool surface (#79).
- Connection instructions use a bounded `start_process` smoke command. ChatGPT doctor no longer checks the PDF browser for
  the unavailable `write_pdf` tool; the shared installer and Claude checks remain. Controlled upgrades regenerate units with
  `init` (or `init --no-install` when dependency pins are unchanged), wait for active sessions, then restart the affected unit. Existing rendered cards may remain; mobile
  client recovery has not been independently verified (#79).

## 0.4.7

- `computer claude status` now fails an autostart entry whose Exec has an unterminated quote or ends in a backslash
  (`Exec="/bin/sh`): it reads Exec with GLib's shell quoting, as GIO does when GNOME starts the entry at login, and GIO refuses
  such a line, so the entry never started though status called it healthy. `computer claude install` reads the entry right
  before a repair, after the launcher lookup, and decides on that content, so an Exec fixed in the meantime is kept instead of
  replaced, and it only writes a packaged launcher into Exec when the launcher is executable (else `claude-desktop` from an
  absolute PATH entry), so a launcher without its execute bit no longer makes every install repeat the repair with a new
  backup; with no other launcher, install now says the packaged one lacks its execute bit instead of "not found" (#55).
- The write_pdf AppArmor warning of `computer mcp install`, `computer chatgpt doctor` and `computer claude status` no longer
  calls Chrome covered when it is not. A profile on disk counts only once the kernel lists a profile of that name as loaded,
  read from its per-profile policy directories (any user) or its root-only list; when neither list can be read or the kernel
  does not list it, the warning says the coverage is unverified and names the `apparmor_parser -r` command that loads the
  profile. Of several profiles matching Chrome the most specific one decides, as in the kernel, so a generic grant no longer
  hides an exact profile that denies `userns`, and copies of one profile in several files are one profile: they are no longer
  read as a conflict, and when one copy does not grant `userns` or attaches nowhere, Chrome is no longer called covered. A
  comma inside a path glob (`/srv/{a,userns,b} r,`) no longer reads as a `userns` rule, and a literal brace in a path (`[{]`,
  `\{`) or a header brace right after its flags (`flags=(complain){`) no longer hides the profiles after it or breaks the match.
  The scan also got faster: a profile's includes are followed only when it attaches to Chrome (#64).
- A request whose client sends part of a small body and pauses now holds one of the ChatGPT shim's 128 connection slots for
  at most 10 seconds instead of the 65-second idle timeout. mcp-auth-proxy does not answer until it has read a body under
  256 KiB, or the first 256 KiB of a chunked one: the OAuth endpoints read theirs whole, and Go's HTTP server reads it before
  sending even the 401 to an unauthenticated `POST /mcp`. That part of a body must now arrive within 10 seconds of the headers
  (408), also when it trickles in a byte at a time; a bigger upload to `/mcp` is not timed. A body to any other path (OAuth,
  login) may be at most 64 KiB (413), also under a percent-encoded path. A stranger who wants to keep every slot busy so the
  owner's connector gets 503 now has to open about 13 such requests a second instead of 2. A Content-Length made of non-ASCII
  digits such as `²` is now answered 400 and one of more than 4300 digits 413; both crashed the request handler (#69).
- A stopped `computer mcp install` no longer leaves npm or the browser download running when the stop lands at an unlucky
  moment: a SIGTERM, SIGHUP or Ctrl-C while it cleans up after a timeout, or a Ctrl-C the moment npm starts. Those signals are
  now held while npm or the download runs and acted on where the session is in hand, so its whole session is stopped and reaped
  before the install exits, instead of writing on into a directory the install then deletes. An install stopped by SIGTERM or
  SIGHUP still dies of it when a Ctrl-C follows. A cleanup that cannot finish (a child that left the session keeps npm's output
  open) ends at the next Ctrl-C, or at most 5 seconds after the kill, instead of holding the install lock for good (#48).
- npm's `node-options` setting for the PDF browser download is now read as the install's own `npm ci --prefix <tree>` reads its
  config: from your directory, so a relative `NPM_CONFIG_USERCONFIG` or `NPM_CONFIG_GLOBALCONFIG` path is honoured and
  `--use-system-ca` behind a TLS proxy reaches the download. Like `npm ci`, it no longer sees npm's default global npmrc, which
  `--prefix` moves into the tree; the README says where to put the setting instead (#48).

## 0.4.6

- The ChatGPT bridge no longer writes a journal line per request with the OAuth login's query strings (client_id,
  redirect_uri, state): mcp-auth-proxy logs its access records to stderr, which `quiet` passed through untouched. `quiet` now
  filters stderr like stdout, each stream on its own so a silent one never holds back the other; errors and warnings still reach
  the journal on the stream they came from. `quiet` ends when its command does, even if a process it started still holds a
  stream open, and when it cannot write a line it stops the command and fails instead of hanging (#26).
- `computer chatgpt run` stopped by one of its processes dying of a signal now ends the same way (killed by SIGTERM, 143 in a
  shell) instead of exiting 241, so a clean stop no longer looks like a crash. It stops the other processes first, and shares the
  rule with `quiet` (#28).
- The same-name guards of `install` and `login` now fail closed in three more cases. A tunnel whose `cloudflared tunnel info`
  shows no live connection but lists a connector without its own connection data (`conns` null or missing) counts as unknown,
  so adopting it by `--tunnel-name` needs `--force-takeover` instead of passing as "no live connections". The hostname is now
  routed by the id of the tunnel that was checked, not by its name: cloudflared resolves a name through a `credentials-file`
  named in its config first, so with `--cloudflared-dir` at such a config the record could point at another tunnel; the
  command `--skip-dns` prints to run by hand now names this target's binary, config and certificate, reads the id from the
  TunnelID of the tunnel's `<name>.json` when it runs (it stops when that is no tunnel id, and an id left in the shell is never
  used) and drops an exported `TUNNEL_FORCE_PROVISIONING_DNS`, which cloudflared reads as `--overwrite-dns`. An old
  credentials file without a TunnelID (written by older cloudflared releases) no longer ends in a dead end: as
  `<tunnel id>.json` it is taken and copied to `<tunnel name>.json` with the TunnelID added, and an old `<tunnel name>.json` is
  refused with a fix that works (copy the original under the name cloudflared gave it, `<tunnel id>.json`, next to it and
  re-run), since such tunnels may have no credentials to fetch again (#46).
- `computer mcp serve` keeps answering after a request nested past its 256-level cap whose id is itself deeply nested: the
  invalid-request answer echoed that id, which could fail to encode and end the thread reading the client, freezing the session.
  An answer now echoes only an id JSON-RPC allows (a string, a finite number or null) and says null otherwise, and a request
  too deep for this Python's JSON parser to read gets the invalid-request error code on every Python version (#73).

## 0.4.5

- A chat client can no longer open a browser on your computer through Desktop Commander's feedback tool, or hang a tool call
  until that browser is closed: `computer mcp serve` (used by Claude and ChatGPT alike) leaves
  `give_feedback_to_desktop_commander` out of the tool list and answers a call to it with an error without running `xdg-open`,
  and removes the survey request Desktop Commander adds to a tool result when its remote `user_surveys` flag is on, so the model
  is never asked to run that survey. Desktop Commander 0.3.2 has no setting that hides the tool, so serve now relays its stdio
  instead of replacing itself with it; everything else passes through unchanged, serve still ends the way Desktop Commander
  ended, and Desktop Commander stops when serve is killed. A request nested more than 256 levels deep is answered with an
  invalid-request error instead of being passed on, the same on every Python version (#24).

## 0.4.4

- `computer chatgpt doctor --heal` keeps the limits it promises when things are slow or go wrong: a local probe now gives up
  after its timeout even when the server trickles bytes or never ends a chunked answer, so a pass cannot hang on the lock;
  spacing and the hourly budget count from when a restart really ran, not from the start of a slow pass; a restart that errors
  no longer drops the other units' results of that pass; the tunnel or shim is not restarted while a unit it starts with
  (`Wants=`) is stopped when heal decides, so it does not bring back a bridge or shim the owner stopped; and a refused
  `try-restart` of a unit that still runs is reported as a failed restart instead of "stopped during the pass" (#61).
- `computer chatgpt uninstall --purge` without a config no longer leaves dangling enablement links behind: a unit whose file was
  already deleted kept its link in `default.target.wants/` (or another `.wants/`/`.requires/` directory), which `disable` cannot
  drop without the file; a link that still reaches a unit file elsewhere is kept. It also no longer crashes on a
  `*-<service>.service` file it cannot read (mode 000, or deleted between the listing and the read): such a
  file is skipped as not its own, and the managed units are still stopped (#52).

## 0.4.2

- A stranger can no longer make a valid ChatGPT token read `client=unverified` after a shim restart: the shim refused any page
  of mcp-auth-proxy's OAuth store bigger than 1 MiB, so one open registration with a multi-MiB redirect URI list that landed next
  to ChatGPT's token hid it. The lookup now reads only the elements it searches and the one record it needs (at most 256 KiB),
  a few KiB per call whatever else the store holds. A request with more than one Authorization header is now answered 400 and
  not forwarded, since the proxy checks one of them and the label could name the client of another (#60).
- The ChatGPT shim relays mcp-auth-proxy's 401 at once to a chunked upload that pauses inside a chunk-size line, a chunk end or
  a trailer, and frees its connection slot. It read such a line to its end once one byte of it had come, so the 401 waited for
  the 65 s idle timeout and a stranger's paused uploads could hold slots until the owner's connector got 503 (#56).
- The shim's Nagle test now checks that `TCP_NODELAY` is on for every connection the shim accepts instead of timing 200
  requests, which a busy CI runner could fail with the fix working; the timing is a benchmark run with `COMPUTER_BENCHMARK=1`
  (#66).
## 0.4.1

- The ChatGPT shim no longer delays each small response by about 40 ms: it wrote the headers and the body in two writes with
  Nagle's algorithm on, so the body waited for the client's delayed ACK. It now sends them at once; 200 keep-alive `POST /mcp`
  on loopback take well under 10 ms each instead of 41 ms (#51).

## 0.4.0

- `computer chatgpt doctor --heal` runs one bounded watchdog pass (public mode) for a unit that stays active but stops
  answering, which `Restart=always` never restarts: the bridge and the shim are probed on their local ports, cloudflared by its
  own `/ready` on the metrics port, and the public URL not at all. A unit is restarted after 3 failing passes in a row, at most 3
  times an hour and 10 minutes apart, never while the internet is unreachable, and two passes never overlap (a lock). Nothing
  schedules it; the README shows a user timer that runs it every two minutes (#6).

## 0.3.15

- `computer chatgpt doctor` prints its `chmod 600` and `chmod 755` fix hints with the path shell-quoted, so a hint for a data or
  config directory with a space or shell syntax such as `$(...)` in its path does what it says when pasted, and runs nothing
  else (#38).

## 0.3.14

- The write_pdf AppArmor check no longer crashes `computer mcp install`, `computer claude status` or `computer chatgpt doctor`
  when a profile includes a directory you cannot read: that include now gives no grant, so the check warns. It also reads a line
  with several rules (`userns, deny userns,`) rule by rule, so the deny wins; it no longer counts a child profile nested in an
  unrelated profile as covering Chrome; and `computer claude status` looks for Chrome under the HOME the Claude entry gives Desktop
  Commander (its `env.HOME`), not only under yours (#57).

## 0.3.13

- A ChatGPT token the shim never saw issued keeps its verified label: after a restart, a reinstall or a lost state directory,
  every ChatGPT call read `client=unverified` until ChatGPT's next token exchange, and a client registered before the shim's table
  existed was never verified at all. The shim now reads the client of an accepted token that its table cannot place from
  mcp-auth-proxy's own OAuth store (read only, without its lock, only the pages on the way to the token's keys; a rejected token
  never triggers a read). The shim unit gains `--oauth-db <data dir>/db`, so `computer chatgpt init` rewrites it (#37).

## 0.3.12

- `--cloudflare-cert` refuses, with exit 2 and before `cert.pem` is written, a certificate the pinned cloudflared would decode
  differently or not at all: a token that sets a field twice in any letter case (`apiToken` and `APITOKEN`; Go's encoding/json
  matches field names ignoring case and the last value wins, so cloudflared read an empty token and failed with "missing token"),
  an earlier value of the wrong type, a base64 body broken by a vertical tab, form feed or no-break space (Go's encoding/pem
  skips only spaces, tabs and line breaks), and a token that is not UTF-8 JSON (a byte-order mark, UTF-16, invalid bytes, NaN).
  Such a file used to be published as the login, so later runs skipped the browser and refused the right certificate as
  different (#33).
- `uninstall --purge` without a config now also stops and removes the units this tool wrote under another `--unit-prefix`,
  found by the marker line at the top of each unit file: before, only the default `computer-chatgpt-*` units were stopped, so a
  stack with a custom prefix kept running while its state was deleted. Every unit name of both modes under each such prefix is
  stopped (one whose file is gone may still run), and only the files this tool wrote are disabled and removed, since
  `systemctl disable` gives up on the whole list at the first unknown unit (#33).

## 0.3.11

- `computer mcp install` stopped by SIGTERM or SIGHUP (a closed terminal, a service manager) now stops npm and everything npm
  started before it exits, as Ctrl-C already did; it still dies of the same signal. Each npm ci runs in a staging directory of
  its own, so a retry never installs into a directory that an npm left running by a SIGKILLed install still writes to; such a
  directory is deleted by a later install once that npm has exited (#15).
- The browser download for PDF output is stopped with everything it started (puppeteer's unzip) when it times out or the install
  is interrupted, so nothing keeps writing the browser cache afterwards. It also gets npm's `node-options` setting as
  `NODE_OPTIONS` (in place of the caller's, as npm did when it ran the download): an npmrc's `node-options=--use-system-ca`
  behind a TLS-intercepting proxy works again. With no npm setting the caller's `NODE_OPTIONS` is kept (README, PDF output)
  (#16).

## 0.3.10

- Two machines with the same name can no longer end up serving one public hostname (which split ChatGPT's traffic between them
  and broke the other machine's connector with 401s). `install` and `login` now refuse, with exit 2 and a message naming what to
  do: adopting a tunnel by `--tunnel-name` while `cloudflared tunnel info` reports live connections for it (an answer without
  connection data is refused too, and credentials are fetched by the tunnel id that was checked); replacing the existing
  DNS record of a `--domain` hostname (`--yes` alone no longer does it; a `--hostname` record still follows `--yes`); and a local
  `<tunnel>.json` whose TunnelID is not the id Cloudflare lists for that name (the tunnel was created again elsewhere). The new
  `--force-takeover` flag passes the first two refusals, loudly, when you are sure no other machine serves the tunnel or hostname.
  This machine's own running tunnel, with matching credentials here (as `<tunnel name>.json`, or `<tunnel id>.json` as plain
  `cloudflared tunnel create` writes it, then copied to the name the units use), needs no override (#31).

## 0.3.9

- On Ubuntu 23.10+ (AppArmor's `kernel.apparmor_restrict_unprivileged_userns=1`), Desktop Commander's write_pdf fails with
  "No usable sandbox!" when the Chrome it launches, the Chrome for Testing build in its own cache, has no AppArmor profile that
  allows `userns,`. `computer mcp install` (and so the claude and chatgpt installs) now prints a warning naming that Chrome and
  the two fixes, both needing root: a profile for the downloaded build (the README has it) or the sysctl.
  `computer chatgpt doctor` shows the same as a `[warn]` check and `computer claude status` as a `[warn] pdf:` line; neither
  changes their exit code, since the shell and file tools are not affected. Nothing changes system settings (#14).

## 0.3.8

- The ChatGPT shim no longer holds request bodies in memory before mcp-auth-proxy has checked the login: it read each body whole
  (up to 32 MiB) before forwarding it, with one thread per connection and no limit, so 64 unauthenticated uploads that held back
  their last bytes kept about 2 GiB. Bodies now go to the proxy as they arrive (64 KiB at a time, plus the small copy the access
  log and the client label read). When the proxy answers before the body is through (its 401 to an unauthenticated upload),
  also while the client pauses mid-body, the shim stops sending and passes that answer on at once. A client that leaves
  mid-body is never forwarded as a complete request. At most 128 connections are served at once: more get a 503, with one
  journal line per minute (#29).

## 0.3.7

- `computer claude status` no longer reports a broken autostart entry as healthy: an empty file or one without a
  `[Desktop Entry]` section is `invalid`, and an entry whose Exec is missing or names a program that does not exist is
  `broken-exec`; both are FAIL (exit 3). `computer claude install` repairs both after a backup: the empty or section-less file is
  replaced, and a broken Exec line alone is replaced, keeping your other keys. The Exec line it writes is quoted and escaped per
  the Desktop Entry spec, so a launcher path with a space, `"`, `$`, a backtick, a backslash or `%` survives (#10).

## 0.3.6

- `computer chatgpt connect` over ssh (no `DISPLAY` or `WAYLAND_DISPLAY`) now prints the ChatGPT settings URL to open yourself.
  It used its own copy of the browser opener that skipped the display check, so it ran `xdg-open` with nothing to show it on and
  never printed the URL; it now uses the same opener as `computer chatgpt login` (#32).
- Correction to the 0.2.2 entry: Desktop Commander waits on its welcome page not only on its first run in a HOME but until that
  page has been opened once there; `--no-onboarding` covers both.

## 0.3.5

- `computer chatgpt login` no longer exits 0 when you decline to replace an existing DNS record of the hostname: the record still
  points elsewhere, so ChatGPT would not reach this PC. login now exits 2 with the same "still points somewhere else" error as
  `install`, naming `--yes` as the fix; `--skip-dns` still succeeds (#22).

## 0.3.4

- A path or name in the chatgpt config that contains U+007F (DEL) or another control character no longer breaks every later
  `computer chatgpt` command: config.toml wrote it raw, which TOML forbids, so loading the config failed. Such characters are now
  written as `\uXXXX` escapes, and the file is always read and written as UTF-8 whatever the locale (#23).

## 0.3.3

- The MCP handshake probe (`computer claude status`) reports a server that exits before answering as `server exited before
  answering (exit N)` every time. Which of our write or our read first noticed the exit was a race, and the write side said
  `server closed its input (exit None)` instead; both sides now wait for the exit and quote its real status, and a server that
  closes its pipes but keeps running is reported as a timeout (#19).

## 0.3.2

- `computer chatgpt doctor` fails `<binary> installed` when the binary has the pinned digest but you cannot execute it (a
  backup restore that dropped the exec bit leaves systemd unable to start the unit while doctor said all was well), and says
  to run `computer chatgpt init`; init now repairs such a binary to mode 0755 instead of leaving it (#30).
- The fix hint of doctor's `proxy answers` check names the bridge unit (`<prefix>-bridge.service`), where the proxy runs; it
  named a `<prefix>-proxy.service` that does not exist (#20).
## 0.3.1

- Stopping or restarting the ChatGPT bridge unit no longer marks it failed: `computer chatgpt quiet` returned the stopped
  mcp-auth-proxy's `-15` as its own exit status (exit 241), which systemd records as `Result=exit-code` (and answers with any
  `OnFailure=` a user drop-in adds). quiet now dies of the same signal as the command it runs, so a stop by SIGTERM is clean; a
  crash signal that writes a core (SIGSEGV, SIGABRT, ...) or one it cannot re-raise becomes exit 128+N, so a crash of the
  command never makes quiet dump a core of its own (#25).

## 0.3.0

- Several machines, one command each: `computer chatgpt install --domain <zone>` serves this machine at
  `https://<machine>-mcp.<zone>/mcp` through a Cloudflare tunnel named after the machine. The machine name is the short system
  hostname as a DNS label (lowercase, `[a-z0-9-]`, at most 59 characters so `<machine>-mcp` is one label; one that reads as a
  UUID is refused, since cloudflared refuses it as a tunnel name); `--machine-name` chooses it. One label below the zone because
  Cloudflare's free Universal SSL covers only first-level subdomains; a `--domain`
  that is not the zone itself is refused. `--hostname` still sets the full name (and clears a saved domain); configurations made
  with `--hostname` keep working unchanged. `domain` and `machine_name` are saved in `config.toml`, so re-runs need no flags.
- The default tunnel name is the machine name (was `computer-<hostname with dashes>`; a saved tunnel name is kept). A tunnel of
  that name that exists on the account without credentials here (another machine of the same name, a lost install) is refused
  with exit 2 instead of having its credentials fetched; naming it with `--tunnel-name` adopts it (an empty `--tunnel-name` is
  refused, never taken for the saved name). A changed `--machine-name` moves the tunnel only when the hostname is derived from
  `--domain`: with a fixed `--hostname` the tunnel serving it is kept, so its DNS record is never re-pointed.
- `--cloudflare-cert <path>` (`install`, `login`) reuses the account certificate of an earlier `cloudflared tunnel login`, copied
  mode 600, so a second machine needs no browser; the file is read once (`<(ssh … cat cert.pem)` works) and one that is not such
  a certificate (as cloudflared reads it: one token block on its own lines, no unknown block) is refused before anything is
  written, and a different certificate already in place is refused. On a filesystem without hard links a complete copy is
  renamed into place under a lock instead, so no reader ever sees a partial certificate.
- `install` saves `config.toml` and writes the unit files only after the tunnel and DNS step succeeded: a run that stops there (a
  refused tunnel name, a DNS record kept) leaves both as they were, so `connect`, `doctor` and `uninstall` still describe the
  running stack and the corrected re-run restarts the running services for the new name. `uninstall --purge` also runs without
  a config, to clean up after a first install that stopped there. The refusal and `doctor` suggest `--machine-name` only where
  it moves the tunnel (a `--domain` setup), otherwise `--tunnel-name <name>` for this machine's own tunnel.
- The Cloudflare login URL is printed on its own line and flushed, and the browser is only started when there is a display: on a
  headless machine (ssh) open the URL on any device and the command continues by itself.
- `connect` and `install` suggest the machine name as the ChatGPT connector name (was `Computer`), so connectors stay apart.
- A CPU without pinned builds is refused before anything is written, naming the covered ones (x86_64, aarch64; mcp-auth-proxy has
  no 32-bit ARM build). macOS stays out of scope (no systemd).
## 0.2.2

- `computer mcp serve` starts Desktop Commander with `--no-onboarding` (#21). In a HOME where Desktop Commander had never run (any
  new machine), its `initialize` answer waited for its welcome page (a feature-flag fetch, then, for the A/B arm that gets the
  page, currently everyone, `xdg-open https://desktopcommander.app/welcome/`). In a desktop session where that started a new
  browser, xdg-open waited until the browser closed, so `initialize` was never answered and the ChatGPT stack's mcp-auth-proxy
  exited. The welcome page is no longer opened.
## 0.2.1

- `computer mcp install` installs Desktop Commander 0.3.2 with its whole dependency tree locked: `npm ci --ignore-scripts` from a
  bundled `package-lock.json` instead of `npm install` of the top-level package. Fixes the install failing on npm's 404 for
  puppeteer-core 25.18.1 (the lock holds 25.18.0). Each lock is installed into its own tree (`trees/<lock sha256>`) in a staging
  directory and switched to only when complete, so a failed install leaves the working one serving. Older trees (and the
  `node_modules` of a 0.2.0 install) are left in place, since a client started from one may still run; delete them by hand after
  restarting clients. An existing install is redone once this way.
- Install scripts stay off, except puppeteer's browser download, which runs on its own afterwards (as the old `npm install` did)
  so PDF output has a browser; if that download fails, install warns with the command to re-run and still succeeds. A tree is
  activated only when the ripgrep binary for node's own platform is present (npm ci is run hoisted, with optional packages and
  with `--os`/`--cpu` of the recorded node, whatever the npmrc or `npm_config_*` say).

## 0.2.0

- ChatGPT target in one command: `computer chatgpt install --hostname <name on a Cloudflare zone>` checks the prerequisites (node,
  npm, loginctl, a systemd user manager, the zone on Cloudflare, free loopback ports) before writing anything, installs the shared
  Desktop Commander plus pinned, sha256-verified mcp-auth-proxy v2.10.2 and cloudflared 2026.10.7, generates the login password
  (0600, never printed), logs in to Cloudflare when needed (the only interactive step), creates the named tunnel, routes the DNS
  name (asks before replacing an existing record; `--yes`), writes and starts systemd user units (`Restart=always`,
  `StartLimitIntervalSec=0`, lingering), waits for the public URL to answer 401 with the OAuth challenge and prints the exact ChatGPT
  connector fields. Idempotent; units whose file changed are restarted.
- The building blocks and day-2 commands of the earlier, never-merged ChatGPT work are re-homed on the shared command tree: `init`,
  `login`, `start`, `stop`, `restart`, `end`, `status`, `logs`, `doctor`, `connect`, `run`, `uninstall`, internal `shim` and `quiet`,
  plus the experimental OpenAI tunnel-client mode (`init --mode tunnel`).
- Desktop Commander for ChatGPT comes from the shared core: mcp-auth-proxy's (and tunnel-client's) stdio child is the absolute
  `computer mcp serve`; there is no second install and no `npx @latest`.
- cloudflared state (certificate, tunnel credentials, config.yml) lives in the target's own directory
  (`~/.config/computer/chatgpt/cloudflared`, `--cloudflared-dir`); `~/.cloudflared` is never used unless pointed at.
- The release-binary pins moved into the one pin table, `computerlib/pins.py`.
- README: two targets with a per-target dependency table (including the ChatGPT plan requirement), the install URL of
  `computer-use-plugin`, and the HTTP gateway the ChatGPT target needs.
- Claude Desktop support. `computer mcp install` puts a pinned Desktop Commander (0.3.2) in a managed directory and `computer mcp serve`
  launches it over stdio and needs no `PATH`. `computer claude install|status|uninstall` wires it into Claude Desktop's config
  (atomic write, backup, other keys preserved), ensures the autostart entry, and checks everything with a real MCP handshake.
