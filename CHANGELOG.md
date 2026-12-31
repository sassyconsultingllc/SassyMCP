<!--
   Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
   SPDX-License-Identifier: Apache-2.0
-->
# Changelog

All notable changes to SassyMCP. Newest first. Versions follow semver:
`MAJOR.MINOR.PATCH` — MAJOR for breaking config / API changes, MINOR
for new user-visible features, PATCH for fixes that don't move buyer-
facing surfaces.

## [Unreleased]

### Added: work without taking over the mouse

- **Separate desktop (Linux):** `sassymcp desktop enable` gives GUI tools a
  virtual screen with its own pointer, keyboard, clipboard and D-Bus session.
  Watch it with `sassymcp desktop view`. No network port is opened. If it
  cannot start, GUI tools refuse; they never fall back to the real desktop.
- **Separate browser (Windows, macOS, Linux):** ten `sassy_browser_*` tools
  drive Chrome, Chromium, Brave or Edge over a private pipe, with their own
  profile. Private addresses are blocked on every navigation, redirects and
  links included. File tools cannot read the profile.
- `sassy_desktop_status` says which desktop the GUI tools act on.

- Five more browser tools: `sassy_browser_nav` (back, forward, reload),
  `sassy_browser_scroll`, `sassy_browser_hover`, `sassy_browser_wait` and
  `sassy_browser_downloads`. Click and press can answer a page's prompt.
- Desktop input: `sassy_mouse_move`, `sassy_scroll` and `sassy_drag`.
- **Sassy Browser link:** thirteen `sassy_sbrowser_*` tools drive the Sassy
  Browser the user already has open, with its tabs and signed-in session, over
  the browser's own MCP socket on `127.0.0.1:9998`: open, snapshot, text,
  find, click, type, press, scroll, screenshot, tabs, info, foreman_status
  and stop. Standard library only (`sassymcp/_sbwire.py`: a WebSocket client
  and a bincode codec checked against bytes from the browser's Rust encoder).
  The browser's token is read from its own file and never returned or logged.
  Privileged browser commands (script, local files, cookies, vault, history,
  extensions) are not exposed. New settings `sbrowser.host`, `sbrowser.port`,
  `sbrowser.tokenFile` and `sbrowser.allowRemote` cannot be changed through
  `sassy_set_config`. Run against a live
  Sassy Browser window on Linux.
- **Safer handshake with Sassy Browser:** with a browser that writes
  `mcp_endpoint.json`, SassyMCP makes it prove that it holds the token before
  anything else, and never sends the token. Once a browser has done so,
  SassyMCP does not fall back to sending it. The browser's port is read from
  that file while `sbrowser.port` is at its default. SassyMCP keeps its own
  key for this in `sbrowser_client.key`, which file tools cannot open.
  An address that is not this computer needs this handshake.

### Security

- **Shell checks:** delete commands are seen behind `sudo`, `env`, a path,
  parentheses, `find -delete` and inside `bash -c`; `allow_pattern` can no
  longer waive them. The block list matches at command position, so
  `git log --pretty=format:` and `ruff format` work, while `rm -fr /`,
  `wipefs` and `poweroff` are now caught. Piping into a shell is refused.
- **ssh option guard:** quoted or `=`-prefixed keywords, options hidden in
  variables, `scp -S`, `sftp -D`, `rsync -e`, `core.sshCommand`, `GIT_SSH`
  and `ext::` are refused.
- **A session cannot loosen its own limits:** `sassy_set_config` refuses
  `permission.*`, `interceptor.*`, `http.*`, `panel.*` and `auth.*`, and
  `sassy_panel` no longer returns the panel token.
- **Refusals from the offline gate and the rate limiter were ignored** and
  the tool ran anyway. They now stop the call.
- **File tools:** archive tools get the same path checks as the file tools,
  and copy, move, zip, tar and safe-delete refuse a folder that holds
  credentials. The OAuth store, TLS key, config and audit files in the
  SassyMCP home cannot be read by file tools.
- **Browser:** the private-address block now covers every request type and
  cross-site frames; upload resolves `~` before its checks; downloads never
  overwrite; page text is returned apart from the server's own notes.
- **Phone tools:** text, key and package arguments can no longer run device
  shell commands; an unreadable screen blocks instead of passing.
- **Secrets in the audit log** are masked by value shape and header name,
  not only by argument name.
- **No token, no open port:** the server exits if it cannot create its
  token while bound to a non-loopback address.
- **Control panel:** content security policy, Host and cross-site checks;
  the token leaves the address bar after the first load.

### Changed

**Upgrading: read these four before you update.**

- **Token scopes are now enforced (HTTP only).** A token needs `write` for
  tools that change things and `admin` for `sassy_shell`, sessions,
  `sassy_linux_exec`, `sassy_launch_exe`, process kill, registry and
  environment writes, updates and SassyMCP's own settings and tokens.
  *A token created with `read,write` (the default of
  `sassy_setup_generate_token`) can no longer run shell commands.* The
  refusal names the missing scope, and the server logs the affected tokens
  at startup. To restore access: `sassymcp generate-token --client-id <name>
  --scopes read,write,admin` (replaces that client's token), or set
  `"auth.enforceScopes": false` in `config.json`. Not affected: stdio, the
  `SASSYMCP_AUTH_TOKEN` env token, the bootstrap `default` token, and
  `tokens.json` entries with no `scopes` field. OAuth clients get
  `read write` unless they register for `admin`; the consent page says what
  each permission allows and has a "Give full access" box, off by default,
  for your own clients. *An OAuth client that needs shell must sign in again
  after the upgrade, with that box ticked.* See SECURITY.md, "Token scopes".
- **`sassy_permission` asks for `confirm='YES'` on every loosening change:**
  any mode change away from strict (strict, confirm, sandbox, bypass is
  least to most permissive), allow and ask rules, and removing the last
  sandbox root. Deny rules and moves toward strict need none.
- **`sassy_set_config("allowedDirectories", ...)` can only narrow the
  list.** Emptying it or adding a directory outside it is refused; do that
  in the Control Panel or `config.json`.
- **`sftp -b` is refused** by the ssh option guard (a batch file can run
  local commands with `!`). `sudo -u x GIT_SSH=... git` and the same after
  `doas` or `env` options are now caught.

Also changed:

- **Releases are signed.** `SHA256SUMS` now covers every release file
  (the wheel and sdist included) and is signed with Sigstore by the release
  workflow; each file also has a GitHub build provenance attestation.
  `sassy_update_apply` checks the signature when the optional `sigstore`
  package is installed and otherwise reports `signature: not verified
  (reason)`. PyPI uploads the same files that were signed, and only after
  the tests and every build pass. Commands: docs/RELEASE-PROVENANCE.md.
- **OAuth proxy Worker (`sassymcp-oauth`):** `PRE_AUTH_SECRET` must be at
  least 24 characters or every route answers 500. Wrong-secret attempts back
  off per address and lock out; registrations are capped per address;
  unapproved clients expire in a day; refresh tokens end 90 days after the
  first sign-in; `/revoke` is available; changing the secret revokes every
  token. *Deploying this version signs every connected client out once.*
- **Billing Worker (`sassymcp-billing`):** a repeated or replayed webhook
  can no longer undo a later revocation; `inactive` keys are no longer
  treated as revoked; a full refund revokes the keys of that order
  (subscribe the webhook to `license_key_created`); partial refunds do not.
- One version everywhere: `scripts/stamp_version.py` copies the version from
  `sassymcp/__init__.py` into `server.json`, the MCPB manifest, the VS Code
  extension, `installer.wxs` and the README, and a test fails when they
  differ.
- `sassy_zip` and `sassy_tar` refuse credential folders (they used to warn).
- `sassy_env_set` refuses `SSH_*`, `PATH`, `LD_*`, `PYTHON*` and
  `SASSYMCP_*`.
- `sassy_processes` and `sassy_state_get` return objects; both failed output
  validation before.
- A licence is kept when the licence service is down; only a clear
  inactive, expired or disabled answer removes it.
- Updates download to a `.part` file, refuse downgrades and skip
  prereleases unless asked.
- Installer keeps timestamped backups, edits JSONC configs without losing
  comments, and `--uninstall` removes the skill files it added.
- stdio: child processes no longer inherit the protocol pipe (POSIX).

### Fixed

- **Linux: one GUI tool call could end the server** when Python has no
  `tkinter`, because `mouseinfo` calls `sys.exit()` on import.
- **Linux: `window_title` never found a window** in the capture, OCR, watch
  and diff tools; it was only implemented for Windows.

## [1.21.2] — 2026-12-22 — Security hardening, Apache-2.0, fixes for shipped binaries

### Fixed: prebuilt binaries and concurrency

- **10 tools missing on Python 3.11** (the Windows exe and macOS
  binaries build on 3.11): `memory` and `batch` failed to register
  because pydantic rejects `typing.TypedDict` below 3.12. Now
  `typing_extensions.TypedDict`.
- **Windows audit log dropped entries** under multi-process contention
  (5 s `msvcrt` poll, then give up). Now a blocking `LockFileEx`.
- **License signing secret race:** a process losing the first-run
  create race could read an empty `.license_secret` and sign with an
  empty HMAC key. Now temp file + fsync + atomic `link()`; an empty
  value is never used.
- **SQLite WAL switch** on a new DB could fail with "database is
  locked" under concurrent first opens. Retried with backoff (5 s).
- Docker image runs as non-root uid 10001; PR CI runs on Linux,
  Windows and macOS with Python 3.11 and 3.13.

### Security, auth and tokens

- **Security: ssh local-exec guard now judges the argv ssh receives,
  not the raw text.** Shell spellings that split the option name
  (`Proxy""Command`, `'Proxy'Command`, `Proxy\Command`, PowerShell
  backtick, cmd.exe caret, `$X` / `${IFS}` in the name position),
  bundled short flags (`-vo`, `-vF`), options after the destination,
  quoted or variable config paths (`-F "/tmp/x"`, `-F ~/.ssh/$X`),
  hidden or path-qualified client binaries, and nested command lines
  (`bash -c`, `rsync -e`, `GIT_SSH_COMMAND`) all reached ssh with a
  working ProxyCommand while the interceptor passed them as clean.
  Also refused: `XAuthLocation`, `PKCS11Provider` / `-I`,
  `SecurityKeyProvider`, and `SSH_ASKPASS` / `SSH_SK_PROVIDER`, which
  run or load a local program. Same RCE class as the 2026-09-19 report.
- **Security: quote/escape splicing no longer hides blocked or delete
  commands.** `r""m -rf /`, `'r'm`, `r\m`, `r^m` (cmd) and `` r`m ``
  (PowerShell) all ran `rm -rf /` while the block list and the delete
  detector saw nothing. Both now also scan a de-spliced view; honest
  commands and string literals are unaffected.

- **`show-token` / `generate-token` now detect a systemd-run
  service** (`systemctl show sassymcp`) whose `SASSYMCP_HOME` or
  `SASSYMCP_AUTH_TOKEN` differs from the invoking shell's, and warn
  loudly instead of silently printing/writing a tokens.json the
  running server never reads (the classic "token from show-token
  gets 401" trap when the unit sets
  `SASSYMCP_HOME=/var/lib/sassymcp-data`). `show-token` prefers the
  service's tokens file when readable. Service token values are
  never printed.
- **tokens.json is hot-reloaded** (mtime/size-checked per request,
  fail-safe on corrupt rewrites), so `generate-token` rotation
  takes effect on the next request with no restart — same pattern
  as the 1.21.0 allowed-hosts hot-swap. The
  `SASSYMCP_AUTH_TOKEN` env token still wins, is checked first,
  and remains fixed at process start.

### Security: December 2026 red-team fixes

* **SSRF (high):** `validate_url` accepted `0.0.0.0` (reaches localhost on
  Linux/macOS), IPv4-mapped (`::ffff:127.0.0.1`), NAT64 (`64:ff9b::/96`),
  6to4 and Teredo IPv6 forms, CGNAT `100.64.0.0/10` (Tailscale), multicast
  and reserved space. Classification now uses `ipaddress` globality plus
  embedded-IPv4 extraction.
* **SSRF via redirects (high):** `sassy_http`, `sassy_http_ping` and the
  `sassy_url_*` tools validated only the first URL and then followed
  redirects (httpx `follow_redirects=True`; urllib follows http/https/ftp).
  New `safe_async_client()` / `safe_urlopen()` re-validate every hop.
* **GitHub confused deputy (critical with a `delete_repo` token):** tool
  arguments were interpolated into API paths and httpx normalizes dot
  segments, so e.g. `sassy_gh_delete_file path=".." sha=<any>` became
  `DELETE /repos/{owner}/{repo}`. Every path segment is now percent-encoded
  and `.` / `..` (including `%2e%2e`) are refused centrally.
* **GitHub status checks:** star/unstar, mark-read, mark-all-read and
  remove-branch-protection reported success on 4xx; `get_job_logs` returned
  error bodies as logs (and now keeps the end of long logs, where failures are).
* **Crosslink:** unauthenticated mode now requires a loopback `Host` header
  (DNS-rebinding), refuses non-loopback binds without a token, requires
  tokens of 16+ characters, uses exact read receipts (session `a` no longer
  inherits `ab`'s reads), and bounds/parses `limit`.
* **Memory search:** `%` and `_` in queries are literal; tag filters match
  whole tags (`tls` no longer matches `mtls`).
* **Dependencies:** pip-audit 66 -> 0 (mcp 1.30.0, pillow 13.0.0, pyjwt
  2.15.1, anyio 4.16.0, certifi 2026.11.20); VS Code extension, policy
  worker, OAuth and billing workers `npm audit` -> 0 (wrangler 4, vitest 5,
  vsce 4, refreshed overrides).

### Licensing: SassyMCP is now Apache-2.0

* Relicensed from the SassyMCP License v2.0 (free for personal use,
  commercial use licensed) to the Apache License 2.0. Commercial use no
  longer requires a license. Added `NOTICE`; `LICENSING.md` rewritten.
* Source headers now carry `SPDX-License-Identifier: Apache-2.0`; the
  CodeMark watermark comments and CMI notices are removed.
* Supporter licenses stay available and remain label-only. Existing
  commercial seats carry over as business supporter seats.
* Packaging metadata updated: PyPI `license = "Apache-2.0"` (PEP 639,
  `hatchling>=1.27`), MCPB manifest, VS Code extension.

## [1.21.1] — 2026-12-11 — Security: PowerShell injection in three Windows tools

**Windows only (GHSA-47cj-57j4-wx76, high).** Three tools put
caller-supplied text into PowerShell script source, where a crafted
value could close the string and run commands. The tool caller is a
language model, so the realistic trigger is
prompt injection: content the agent reads steering it to send a toast, check
a file's permissions, or hand off to the offline node with an
attacker-chosen string. Doubling `'` was not escaping, because PowerShell
also ends single-quoted strings at `‘ ’ ‚ ‛` (U+2018–U+201B).

- `sassy_toast` (1.0.0–1.21.0): the .NET fallback, which runs whenever the
  BurntToast module is not installed, had no PowerShell escaping at all, so
  a plain `'` broke out. The BurntToast path was bypassable with `’`. The
  title and message now reach PowerShell only through environment
  variables.
- `sassy_file_permissions` (1.0.0–1.21.0): `’` in `path` broke out of
  `Get-Acl '…'`. The path now arrives through `$env:` and is read with
  `-LiteralPath`.
- `sassy_offline_handoff` with `start_node=true` (1.14.4–1.21.0): `channel`
  went into the PowerShell session's launch line. 1.14.4–1.15.2 used
  unescaped `"…"`, so `$(…)` ran; 1.16.0–1.21.0 doubled only `'`. The
  quoting helper now doubles every PowerShell quote character, and control
  characters in `channel` are refused.

macOS and Linux are unaffected: those branches pass arguments without a
shell.
## [1.21.0] — 2026-12-09 — Critical OAuth consent fix; hot-swappable Host allowlist

### Security: OAuth consent always requires operator proof

**Critical fix (GHSA-9cmx-8524-fw6h) — upgrade if you expose SassyMCP
through a tunnel or reverse proxy.** Affects 1.18.0 through 1.20.0 when
the built-in OAuth server is active (bearer auth on,
`SASSYMCP_OAUTH_ISSUER` *not* set) and the server
is bound to loopback but reachable through cloudflared, ngrok, Tailscale
Funnel, nginx or similar — the default `start-tunnel.bat` layout without
the `sassymcp-oauth` worker. The consent screen treated a loopback bind as
proof that the person approving was the local operator; through a tunnel
every visitor arrives from 127.0.0.1, so a remote party could approve its
own client and obtain a working bearer token without any credentials.
Setups with `SASSYMCP_OAUTH_ISSUER` pointing at the `sassymcp-oauth`
worker, or with the server unreachable from other machines, were not
exposed.

- Approve on `/oauth/consent` now always requires either the request's
  one-time **approval code** — printed to the server console / log when
  the sign-in starts, never sent to the browser — or an admin-scoped
  bearer token, on every bind address.
- Five wrong codes discard the request; the client must start over.
- Deny still needs no proof.
- If you ran an affected setup, review `~/.sassymcp/oauth.json` for
  clients you don't recognise, revoke unknown entries in `tokens.json`
  (entries carrying an `oauth_grant` tag were issued via OAuth), and
  rotate your static token.

### Hot-swappable Host allowlist (no-restart tunnel hostnames)

A Cloudflare *quick* tunnel mints a random `*.trycloudflare.com`
hostname that is only known *after* the tunnel starts — but
`SASSYMCP_ALLOWED_HOSTS` had to list it *before* the server started.
That catch-22 is gone: the allowlist is now file-backed and live.

- **`sassymcp allow-host <hostname>`** appends to
  `~/.sassymcp/allowed_hosts` and takes effect on the running server's
  very next request — no restart, no re-exec. `sassymcp list-hosts`
  shows the effective list; `sassymcp deny-host <hostname>` removes one
  (also live). Loopback (`localhost`, `127.0.0.1`) is always allowed and
  can't be removed.
- The file is the runtime source of truth; `SASSYMCP_ALLOWED_HOSTS`
  remains the initial seed (the first `allow-host` write carries the
  env-var hosts into the file, so nothing already allowed stops being
  allowed). The file also seeds the next boot.
- Enforcement is unchanged: the MCP SDK's per-request check still
  returns HTTP 421 for unknown Hosts (and 403 for bad Origins). Only the
  list contents are live — the check itself was not reimplemented. The
  sync is mtime-cached, so an unchanged file costs one `stat()` per
  request; a corrupt/unreadable file fails safe on the last-known list.
- **`sassymcp tunnel`** — one-command quick tunnel: starts
  `cloudflared tunnel --url http://127.0.0.1:21001`, reads the minted
  `*.trycloudflare.com` hostname from cloudflared's output, and
  allow-lists it automatically. Runs in the foreground until Ctrl-C.
  Warns if nothing is listening on the bridge port yet.
- **Opt-in suffix wildcards**: `sassymcp allow-host *.trycloudflare.com`
  admits any hostname under that suffix, provisioned live per request.
  Explicit opt-in only, never default-on; a bare `*` is rejected. With
  a wildcard the bearer token is the only gate for hosts under that
  suffix — DNS-rebinding protection is effectively off there, so never
  combine a wildcard with auth disabled (the server logs a loud warning
  if you do). Prefer the exact hostname when you can.
- See `docs/TUNNEL.md` ("Quick tunnels") for the new flow: start tunnel
  → `sassymcp allow-host <new-name>` → requests pass.

## [1.20.0] — 2026-11-09 — Update checker & setup wizard improvements

### Features

* **Multi-source update checking**: `sassy_update_check` and the CLI wizard
  now query both GitHub Releases and PyPI concurrently, reporting the
  newest version found across all sources along with the right upgrade
  command for the current installation method (`pipx`, `pip`, or binary).
* **CLI wizard Menu Option 6 ("Check for updates")**: added an explicit
  menu item in the interactive setup wizard (`sassymcp setup`) to check for
  available updates across GitHub and PyPI, displaying installed version,
  remote versions, and tailored upgrade instructions.

### Tests

* **Portable intercept test suite**: `tests/test_intercept.py` dynamically
  resolves paths against the running host's filesystem and repository root
  instead of hardcoded Windows drive paths (`V:\...`, `C:\...`), passing all
  152 checks identically on Linux, macOS, and Windows.

## [1.19.0] — 2026-11-09 — Linux/BSD/macOS compatibility pass

### Cross-platform

Commands now work across Linux distros (Debian/Kali/Ubuntu, Fedora/RHEL,
Arch, openSUSE, Alpine, Void, Gentoo), the BSDs and macOS.

* `sassy_setup_tools` detects the native package manager (apt, dnf, yum,
  pacman, zypper, apk, xbps, emerge, pkg, pkg_add, pkgin, brew) and uses
  that distro's package names. Non-root installs use `sudo -n`, so a
  password prompt fails fast with a hint instead of hanging.
* Linux window control (new `_linuxwm.py`, wmctrl/xdotool/xrandr): window
  list, focus, close, move/resize, maximize/minimize/restore, snap, and
  monitor layout. Resize no longer moves the window to 0,0 when x/y is -1.
* Fallbacks for minimal installs: `ss` / `ip neigh`, `dig` / `host` /
  `getent` for `nslookup`, `tracepath` / `mtr`, syslog files without
  journald, Wi-Fi scan without assuming `wlan0` (iwd supported).
* Firewall status checks ufw, firewalld, nftables/iptables, and pf/ipfw.
  Endpoint status reports ClamAV per distro plus SELinux/AppArmor.
* Wayland clipboard (wl-clipboard); BlueZ >= 5.65 paired-device syntax.
* `shell="powershell"` runs `pwsh` on Linux/macOS when installed; the
  default shell is host-appropriate and verified to exist.
* POSIX `/bin/sh` launchers matching the `.bat` scripts: `start-local.sh`,
  `start-lan.sh`, `start-supervised.sh`, `start-tunnel.sh`, `deploy.sh`,
  and `autostart-bridge.sh` (systemd user unit / LaunchAgent / crontab).

### License

* Free for personal and educational use; commercial use requires a
  license (see `LICENSE` and `LICENSING.md`).

### Post-1.16 work also shipping in this release

Written on 2026-09-23/24 as part of a v1.16.0 respin, but v1.16.0 was tagged
and published on 2026-09-22 without it, and v1.17.0/v1.18.0 shipped without it
too. References to "v1.16.0" below mean this work.

### Split architecture scaffold (remote policy worker)

Scaffold for the split architecture: the local agent keeps executing
tools (open, auditable), while vendor policy — license enforcement,
revocation, per-customer tier gating, usage metering — moves to a remote
Cloudflare Worker the vendor operates.

* New `sassymcp/remote_policy/` package (opt-in, default-off): async
  worker client (protocol v1), HMAC-signed decision cache, redacted
  argument summaries (full args never leave the machine), fail-closed by
  default with `fail_open` config escape hatch. Auth failures (key
  rejected) always fail closed. Every decision is audit-logged.
* `server._wrap_remote_policy()` wires the gate after the audit
  middleware; no-op unless `remote_policy.enabled` + endpoint + license
  key are all present, so default behavior is unchanged.
* New `workers/policy-worker/` (TypeScript): `POST /v1/policy/evaluate`
  and `GET /v1/policy/status`, LemonSqueezy key validation with KV
  caching, per-key rate limiting (429 + retry-after), per-day usage
  metering, owner-editable `TIER_GROUPS` / `VARIANT_TIER` tables.
  15 vitest tests pass; `tsc --noEmit` clean.
* New `docs/POLICY_SPLIT_ARCHITECTURE.md`: protocol, local behavior,
  threat model, deployment, and a privacy checklist — the legal pack was
  written for a local-first product and must be updated (with attorney
  review) before any customer build enables the gate.
* New `tests/test_remote_policy.py`: 27 tests (client, cache, redaction,
  enforcement, fail-open/closed, auth-always-denies).

Pre-tag MCP spec gap fixes (2026-09-23 review):
* Policy `deny`/`ask` and audit-wrapper refusals (offline gate, rate
  limit, exception path) now **raise** `ToolError` instead of returning
  the envelope as a string — the MCP layer serves them with
  `isError=true`. Previously a license denial arrived as a *successful*
  tool result.
* The server now advertises `tools.listChanged` and profile switches
  fire `notifications/tools/list_changed` on the best available channel
  (SDK 1.30.0 exposes no public broadcast API; dashboard-initiated
  switches outside any MCP request are logged).
* Tests: `tests/test_remote_policy.py` 28 (+1 regression asserting the
  raise through a real `ToolManager`), `tests/test_tool_profiles.py`
  26 (+2 for the notify contract).

Pre-tag MCP spec gap fixes, continued (full review work-through):

* Annotation accuracy: `sassy_untar`/`sassy_unzip`/`sassy_zip`/`sassy_tar`
  are now `destructiveHint=true` (`extractall()` has no overwrite guard;
  `ZipFile(output, "w")` truncates a pre-existing archive), and
  `sassy_scrcpy_record` is now `destructiveHint=false` (a caller-requested
  export file, like `sassy_iphone_screenshot`). `sassy_crosslink_status`,
  `sassy_coordination_board`, and `sassy_peer_list` are `readOnlyHint=true`
  (pure DB reads); `sassy_clipboard_to_android` and `sassy_screenshot` are
  `idempotentHint=true` (repeat set is a no-op; matches
  `sassy_screen_capture`). New curated totals: 157 read-only, 43
  destructive, 214 idempotent, 146 open-world.
* `sassy_tool_group_toggle`: removed the dead `server._session`
  `tools/list_changed` send path (can never fire under FastMCP 1.30) and
  rewrote the docstring + tool description to state the true semantics —
  the toggle sets `always_load` for the **next server start**; it cannot
  add or remove tools from a running session.
* Remote-policy `ask` now has a documented client contract
  (`docs/POLICY_SPLIT_ARCHITECTURE.md`): exact deny/ask JSON envelopes,
  `retryable: false` semantics, and the advisory nature of
  `confirm_required: true` (no confirm-token flow in v1.16.0).
* `--sse` is deprecated (warning at startup): legacy SSE is not part of
  MCP 2025-11-25; the flag will be removed in a future release.
* Hardening nits: fail-closed refusals log the raw worker exception
  server-side and return a generic reason to clients; `summarize_args`
  filters kwargs to the wrapped function's declared parameters; the
  single-wrap guard moved into public `wrap_fn`; `_apply_tool_metadata`
  logs warnings instead of silently swallowing failures and defaults
  missing `destructiveHint` to `true` (the spec's cautious default).

### MCP spec roadmap (post-v1.16.0)

Reviewed against MCP 2025-11-25 (the latest Final revision the installed
SDK, mcp 1.30.0, implements) with MCP 2026-07-28 as the forward-looking
delta. These are deliberately **not** in v1.16.0 — implementing them
today would mean hand-rolled JSON-RPC outside the SDK with no client
interop to test against:

* `server/discover` (2026-07-28) — no SDK support yet.
* Per-request capabilities / `logLevel` in `_meta` (2026-07-28) — no SDK
  support yet.
* Progress-token support — no SDK plumbing to hang it on yet.
* Required `resultType` (2026-07-28) — no SDK support yet.
* Optional tool `title` coverage (0/278) — spec-optional; clients fall
  back to the tool name. Enhancement candidate.
* Pagination of `tools/list` — spec-compliant as-is (`tools/list` MAY
  paginate); revisit only if tool count grows past client comfort.
* Protocol revision: stay on 2025-11-25 until the SDK ships a newer Final
  revision; 2026-07-28 deltas above are the adoption list when it does.

No new MCP tools; the tool count is unchanged. Not production: owner
TODOs (real variant IDs, KV namespace, attorney-reviewed legal pack,
CodeMarks) are listed in the architecture doc.

### Post-candidate hardening (2026-09-24 publish audit)

* SSH guard covers PuTTY `plink`/`pscp`/`psftp`/`putty` and refuses
  `-proxycmd` (local-exec sibling of OpenSSH ProxyCommand).
* Linux `sassy_launch_app` execs a PATH command as argv; no `/bin/sh -c`.
* `sassy_update_apply` fail-closed unless a SHA-256 sidecar verifies.
* `sassy_reg_write` requires `confirm='YES'`.
* `sassy_list_dir` honors the sensitive-read floor.
* Overlay "open VS Code" no longer uses `shell=True`.
* Version stamps: mcpb/vscode/server.json mcpb URL are 1.16.0; CI publishes
  `SHA256SUMS` next to release assets.

## [1.18.0] — 2026-10-01 — Built-in OAuth 2.1 authorization server

SassyMCP's HTTP server can now act as its own OAuth 2.1 authorization
server — no Cloudflare Worker required. On loopback-HTTP or any-HTTPS
binds it serves authorization-server metadata
(`/.well-known/oauth-authorization-server`), dynamic client
registration (`POST /register`), the authorization endpoint
(`GET|POST /authorize`, PKCE S256 required), token exchange and
refresh rotation (`POST /token`), and RFC 7009 revocation
(`POST /revoke`).

- `/authorize` never auto-approves: it stages the request and redirects
  to an operator consent page (`GET|POST /oauth/consent`), bound to a
  per-flow `HttpOnly`/`SameSite=Lax` CSRF cookie. On non-loopback binds
  the consent form additionally requires an `admin`-scoped bearer token.
- Authorization codes are single-use, 10-minute expiry; access tokens
  live 1 hour and plug into the existing `tokens.json` system;
  refresh tokens live 30 days, are stored only as hashes, and rotate
  on use (sweeping the old grant's access tokens).
- OAuth state persists in `~/.sassymcp/oauth.json`; the store fails
  closed on corruption or unsafe permissions.
- Disabled automatically when `SASSYMCP_OAUTH_ISSUER` is set (pure
  resource server behind an external issuer) or on wildcard plain-HTTP
  binds such as `0.0.0.0` (warning logged).
- SDK quirk to know: `/revoke` requires the `client_secret` form field
  even for public clients — send it empty.

## [1.17.0] — 2026-10-01 — Configurable HTTP port and live config reload

The HTTP server's bind is no longer hardcoded to `127.0.0.1:21001`.

- **Port (and host) resolution order**: `--port` / `--host` CLI flags >
  `SASSYMCP_PORT` / `SASSYMCP_HOST` env vars > `config.json`
  `http.port` / `http.host` > built-in defaults. New
  `sassymcp/_httpbind.py` is the single source of truth; the setup wizard,
  `supervise start`, and the Grok Desktop install entry all resolve through
  it instead of hardcoding 21001.
- **OAuth metadata fix**: the protected-resource metadata /
  `WWW-Authenticate` responses now advertise the *effective* bind URL
  (`http://<host>:<port>`) instead of a hardcoded
  `http://localhost:21001`. Fixes exact-match address-check failures in
  clients (e.g. Claude Code) when connecting via `127.0.0.1`.
- **Live config reload**: a watcher thread (HTTP mode only) reloads
  `config.json` on change — no manual restart. Ordinary settings apply on
  next read; changes to `http.host` / `http.port` / `http.ssl` trigger an
  automatic restart (graceful re-exec standalone, SIGTERM handoff under
  `sassymcp supervise`) so a port change takes effect immediately. Opt out
  with `SASSYMCP_NO_CONFIG_WATCH=1` or `http.liveReload: false`.
- New config keys: `http.host`, `http.port`, `http.ssl`, `http.liveReload`.
  New tests: `tests/test_httpbind.py` (20 tests).

## [1.16.0] — 2026-09-21 — Tool description and annotation overhaul

All 278 tool descriptions rewritten from per-tool implementation analysis:
explicit read-only/mutating/destructive disclosure, defined vague terms with
ordering and result caps, parameter semantics with defaults and interactions
(compensating for 0% schema parameter-description coverage), and named
sibling guidance ("use X instead of Y when Z"). MCP `ToolAnnotations`
(`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) now
set explicitly on every tool: 157 read-only, 43 destructive, 214 idempotent,
146 open-world. Metadata lives in generated `sassymcp/tool_descriptions.py`
and `sassymcp/tool_annotations.py`, applied at registration in
`server._apply_tool_metadata()`; per-tool source untouched.

### Tool profiles

Per-session gating of the MCP tool set, controlled from the Control Panel
(new **Profiles** tab; `GET`/`POST /api/profile`). Seven profiles — `full`
(default), `developer`, `forensics`, `devices`, `sysadmin`, `readonly`
(computed per-tool from the curated `readOnlyHint` annotations: 157
tools), and `custom` (an explicit group set ticked in the dashboard).
Activation swaps the FastMCP tool manager's registry to the allowed subset,
so a tool hidden from `tools/list` is also uncallable via `tools/call`
(including fan-out through `sassy_batch`, which dispatches through the
same manager). Privilege boundary: no MCP tool can switch profiles, so a
session can never widen its own tool set; `meta` stays on in every profile
(introspection); any switch that would expose a currently-hidden tool
requires `confirm='YES'` and is audit-logged old→new. State is
runtime-only and resets to `full` on restart. See README "Tool profiles".

### Pre-release security audit fixes

A source-code audit of the release candidate found and fixed, before tagging:

- **SSH guard bypass (residual from 1.15.2):** the exec-option regex missed
  `` `ssh -o ProxyCommand=...` `` inside backticks; the boundary class now
  covers command substitution. Guard test battery extended (29 cases).
- **Sensitive-read denylist enforced:** `is_sensitive_read_path()` (`~/.ssh`,
  tokens, SAM hives, `/etc/shadow`, …) is now called by every file-content
  read path (`sassy_read_file`, `sassy_read_multiple`, `sassy_search_files`,
  `sassy_file_info`, `sassy_diff`, `sassy_edit_block`, `sassy_edit_multi`);
  refusals are enforced in all permission modes and audit-logged.
- **Privilege-escalation gating:** `sassy_permission` switching to
  `mode=bypass` now requires `confirm='YES'`; control-panel settings/rules
  mutations now write audit events with actor and old→new values.
- **Annotation coherence:** adopted one `destructiveHint` policy (destructive
  only for data deletion, silent overwrites of non-designated output, or
  system/device/registry mutation — not for writing requested export files)
  and corrected 13 contradictions (`sassy_reg_write`, `sassy_reg_export`,
  `sassy_audit_clear`, `sassy_gh_protect_branch`, screenshot/archive tools…).
- **Zip-slip:** `sassy_unzip` now validates with `os.path.commonpath`.
- **Transport hardening:** crosslink no longer reflects
  `Access-Control-Allow-Origin: null`; `server.key` and the panel token get
  `0600` + Windows ACL lockdown; `SASSYMCP_AUTH_TOKEN` charset is validated
  at startup (fail closed).
- **Android failure contracts:** `phone_screen` tools now report explicit
  missing-adb/timeout errors instead of silent empty strings.

### Experimental iPhone support

New `iphone` tool group (6 tools) backed by
[libimobiledevice](https://libimobiledevice.org/): `sassy_iphone_list`,
`sassy_iphone_info`, `sassy_iphone_screenshot`, `sassy_iphone_syslog`
(bounded capture), `sassy_iphone_apps`, `sassy_iphone_install`
(`confirm='YES'`). Per-host-OS install hints, `udid` targeting for multiple
devices, and iOS 17+ pairing notes throughout; graceful degradation when the
binaries or a trusted device are absent. See README "iPhone support
(experimental)".

### Medium/low hardening (~60 fixes from the same audit)

- **SSH guard:** command substitution in the `-o` option-name position is now
  refused at high tier; `_WRAPPER_CMDS` extended (`dash`/`ksh`/`fish`/`ash`,
  `iex`/`Invoke-Expression`); env-var indirection documented as accepted
  residual risk; bypass-mode forfeiting safe-delete staging documented.
- **File safety:** `sassy_copy`/`sassy_move` now refuse sources on the
  sensitive-read denylist (read-equivalent exfiltration); `sassy_zip`/
  `sassy_tar` warn in the result and audit-log when archives include
  denylist members (operation proceeds so legitimate backups keep working).
- **Privilege/panel:** `add_rule`/`add_root`/`clear_rules` now require
  `confirm='YES'`; panel `POST /api/settings` requires `confirm:"YES"` to
  set `mode=bypass` (panel UI updated); `sassy_panel` `status` no longer
  reveals the bearer token (explicit `url` action only); new `rotate` action
  for panel token rotation; `?token=` query form deprecated but still
  accepted (header preferred); `sandboxRoots` must be absolute paths;
  `sassy_state_clear` requires `confirm='YES'`; wizard EOF/Ctrl+C exits
  cleanly; closed-stdin startup falls back to HTTP instead of crashing;
  `persona.md` gets a one-deep `.bak` backup; panel tokenized URLs no longer
  logged at startup.
- **Transports/auth:** opt-in `SASSYMCP_STRICT_RATE_LIMIT=1` fail-closed mode;
  offline-gate and rate-limit refusals are now audit-logged; self-signed cert
  SAN includes the bind host; token preview reduced to 4 chars;
  `SASSYMCP_NO_AUTH=1` + non-loopback logs a warning; token-file check also
  rejects group/world write bits; crosslink validates `Origin` against
  loopback when tokenless; PowerShell launch quoting in offline handoff;
  `start-tunnel.bat`/`autostart-bridge.bat` check process ownership before
  killing `:21001`; tunnel docs gained a token rotation cadence.
- **Tools:** `sassy_adb_install` annotation corrected to destructive;
  `SASSYMCP_ADB` honored via shared `_platform.resolve_adb()`;
  `sassy_android_logcat` validation unified with `sassy_adb_logcat`; GitHub
  `owner`/`repo` validated centrally; `sassy_screenshot` errors on malformed
  `region`; `sassy_update_apply` next-steps branch per OS; adb
  unauthorized/offline remediation hints; hook-registration failures now log
  warnings; `sassy_memory_handoff` reports `crosslink_posted`; audit
  error-text masking extended (Slack `xoxp-`/`xoxe-`, Google `AIza`).
- **Docs/packaging:** `docs/releases/v1.16.0.md` added; README VSIX filename,
  tier wording, and exe size staleness fixed; MSI documented as manual-only;
  Linux install documented as pip-only; new `docs/ERROR_ENVELOPES.md` and
  `docs/SUPPLY_CHAIN.md`; VSIX README bumped to 1.16.0.

Deferred (documented, non-blocking): offline signature trust anchor for
updates, macOS code signing/notarization (needs an Apple Developer
identity), moving 5 android-adjacent tools from `system` to `android`,
`github_quick`→`github_full` thin-wrapper refactor, full error-envelope
normalization at the wrapper layer.

### Pre-tag additions

Final additions before tagging v1.16.0 (verified against source, tests
passing):

- **`UPGRADING-1.16.md` (repo root):** version-upgrade guide documenting
  the ten behavior changes in this release (confirm gates, panel token
  hygiene, `?token=` deprecation, copy/move denylist refusals, zip/tar
  warnings, state-clear gating, screenshot region validation,
  tokens.json fail-closed permissions, strict rate-limit opt-in). Note:
  `MIGRATION.md` remains a competitor-switching guide (from v1.4.1), not
  a version-upgrade guide — the upgrade guide says so explicitly.
- **`tests/test_tool_metadata.py`:** regression tripwire asserting
  278/278 description and annotation coverage for every registered tool,
  all-four-boolean annotations, at-least-one-destructive policy check, a
  curated known-read-only list (`sassy_read_file`, `sassy_iphone_list`,
  …), and destructive-disclosure wording in descriptions. Adding a tool
  without curated metadata now fails the suite.
- **`scripts/generate_tools_doc.py` + `docs/TOOLS.md`:** generated
  per-group tool reference (278 tools, 18 groups, curated descriptions),
  re-runnable via the script (`--check` fails CI on a stale doc).
- **`SECURITY.md` (repo root):** disclosure policy, supported-versions
  table (1.16.x supported, earlier best-effort), scope notes stating
  plainly that authenticated command execution is the product and not a
  bug, response-time targets, and what-not-to-report. Contact address is a
  `security@[yourdomain]` placeholder pending owner assignment.

## [1.15.2] — 2026-09-20 — Security: SSH local-execution options bypassed the interceptor

Security release. Upgrade immediately. Affects every version that shipped
`sassy_shell`. Reported externally on 2026-09-19 by 23W-8H (GitHub), ref
issue #38.

### Security

- **`ssh -o ProxyCommand="<anything>" host` executed `<anything>` locally and
  passed the command interceptor as clean.** OpenSSH runs `ProxyCommand`,
  `LocalCommand` (armed by `PermitLocalCommand`) and `KnownHostsCommand` on the
  local machine through the local shell; the remote host never has to exist,
  because `ProxyCommand` runs before the connection does. Two gaps composed
  into it: `detect_delete_intent()` only recurses into the shells in
  `_WRAPPER_CMDS` and `ssh` is not one of them, so option values were never
  scanned; and `validate_command_tiered()` downgrades block-list hits inside
  quoted strings to tier `low`, which `sassy_shell` logs and then runs — and an
  ssh option value is always quoted. Net effect: `ssh -o ProxyCommand="rm -rf
  /" u@h` was the payload the gate was most confident about.

  Fixed by `detect_ssh_exec_option()` in `sassymcp/modules/_security.py`, called
  at the top of `validate_command_tiered()` — ahead of the block-list loops and
  ahead of the permission-policy engine, returning tier `high` so neither the
  string-literal downgrade nor `permission.mode=bypass` nor an `allow` rule can
  reach past it. It scans raw text rather than the quote-stripped view, and
  requires an ssh-family binary *as well as* the option so that commands merely
  mentioning the words still run. `-F` and `-o Include=` are refused only when
  the config file sits outside `~/.ssh`. Refusals point at ProxyJump
  (`ssh -J jumphost target`), which spawns no shell.

  The guard lives at the shared validator, so it covers all five command
  surfaces: `sassy_shell`, `sassy_linux_exec`, `sassy_session_start`,
  `sassy_session_send`, `sassy_adb_shell`. The report attributed the bypass to
  `harden_ssh()` in `hermes_node.py`, which is an ergonomics shim that forces
  `BatchMode=yes` and was never a sanitiser — its docstring now says so.

  Breaking only for commands that relied on the bypass. Known gap, tracked for
  follow-up: `git -c core.sshCommand=`, `GIT_SSH_COMMAND` and `rsync -e` reach
  the same channel and are not yet covered.

  Coverage: `tests/test_ssh_exec_guard.py`, 26 cases, including a
  false-positive set (`ssh -J`, `ssh -f`, `ssh -i`, `grep -o proxycommand`)
  that must keep running.

## [1.15.1] — 2026-09-14 — Release pipeline repair

No functional change to the server. 1.15.0 reached PyPI but its GitHub Release
and MCP Registry listing never happened, for the same reason 1.14.3 and 1.14.4
never did.

### Fixed

- **The release workflow could not complete.** `build-macos` requested the
  `macos-13` runner, which GitHub has retired — it is no longer in the hosted
  image list, so the job queued indefinitely and was never scheduled. Both
  `release` and `publish-registry` declare `needs:` on it, so every tagged
  release since 1.14.3 published to PyPI (ubuntu runners) and then stalled,
  producing no GitHub Release and no registry entry. The v1.14.3 and v1.14.4
  runs both ended `cancelled` for this reason, which is why `/releases/latest`
  reported v1.14.2. Now `macos-15-intel`.
- **`macos-14` moved to `macos-15`** — macos-14 is itself now marked deprecated
  in the same image list.
- **PyPI publish is now `skip-existing: true`.** Without it, re-running a
  release whose upload already succeeded fails on a duplicate file, and since
  `publish-registry` needs `publish-pypi`, that failure also blocks the registry
  listing — making a partially-published release unrecoverable without a version
  bump. That is exactly what happened to 1.15.0.

## [1.15.0] — 2026-09-14 — Batch fan-out, structured output, event-loop hygiene

Tool results stop arriving double-encoded, blocking work stops running on the
event loop, and a single call can now fan out across many tools. MINOR, not
PATCH: the output shape of 93 tools changed.

### Added

- **`sassy_batch`** — run many tools from one call. Takes a JSON array of
  `{tool, args}`, executes them concurrently under a semaphore, returns one
  typed result per operation with `ok` / `elapsed_ms` / `result` / `error`.
  Dispatches through the normal `ToolManager.call_tool` path, so every
  operation still passes argument validation, the audit wrapper, the security
  layer and the per-group rate limiter — it changes *when* calls happen, never
  whether they are allowed. Guards: 50-operation ceiling, concurrency capped at
  16, no nesting, per-operation timeout, optional `stop_on_error`.
  Measured: six 0.4s blocking operations at width 6 run in 0.41s vs 2.40s
  serially.

### Changed — BREAKING for anything parsing tool output

- **93 tools now emit real `structuredContent`** instead of a
  `{"result": "<json string>"}` envelope. A tool annotated `-> str` returning
  `json.dumps(...)` reaches the caller double-encoded; these now declare
  `dict[str, Any]` (83) or a `TypedDict` (10, with field-level `outputSchema`).
  Clients that parsed the `result` string must read the object directly.
- **`sassy_memory_recall`** nests the record under `memory` alongside `found`,
  instead of returning the record flat.
- **`sassy_memory_forget`** returns `forgotten` as a bool with the key in `key`,
  instead of `{"forgotten": "<key>"}`.
- Tools that legitimately return prose (17, e.g. `sassy_write_file`) keep
  `-> str` — their string really is a string.

### Fixed

- **`sassy_combo_pr_review` never worked.** `pr_data` was read inside the same
  `asyncio.gather` that binds it, raising `UnboundLocalError` on every call.
- **`sassy_update_apply` raised `NameError` on every successful download** —
  `via_gated_url` referenced a `license_key` deleted when the gated mirror was
  retired.
- **`sassy_setup_status` served a stale implementation.** A second, richer copy
  reporting GitHub/SSH integration status was registered after the first;
  FastMCP keeps the first and only logs "Tool already exists", so the
  integration fields were unreachable dead code.
- **70 event-loop blockers removed.** Functions declared `async` with no `await`
  ran blocking bodies directly on the loop, stalling every other session —
  the exact failure `_wrap_all_tools` exists to prevent for sync tools. 64 were
  converted to `def` (so the audit wrapper offloads them to a thread) and 6
  helpers kept blocking bodies behind `asyncio.to_thread` at the call site.
  Blocking HTTP, file and subprocess calls inside genuinely-async tools were
  moved to worker threads.
- **`vision.py` closure bug** — `_would_overflow` was redefined every frame and
  closed over a reassigned counter.
- **Background licence tasks were being garbage-collected mid-flight.** asyncio
  holds only a weak reference to a running task; they now keep a strong one.
- **`pytest tests` could not run at all.** `tests/test_intercept.py` is a script
  (assertions at import, ends in `sys.exit`) named `test_*.py`, so collection
  aborted with an INTERNALERROR before any test executed.

### Known issue

- **Licence revocation checks do not run.** `fast_revocation_check()` and
  `weekly_validation_check()` are scheduled from `_load_modules()`, which runs
  synchronously before any event loop exists — `mcp.run()` / `uvicorn.run()`
  start later and uvicorn builds its own loop. This is their only scheduling
  site, and nothing retries. A revoked or refunded licence is therefore not
  detected at runtime. Fixing it changes when enforcement fires, so it is
  deliberately deferred rather than patched inside this release. See the
  KNOWN GAP note at the scheduling site in `server.py`.

### Tooling

- **ruff was configured but never installed**, so it had never run. 695 findings
  triaged to zero: 239 auto-fixed, the rest fixed by hand, and three
  defensive-exception rules (`BLE001`, `S110`, `S112` — ~390 findings) ignored
  with rationale, because degrading a failing tool into a structured error
  rather than crashing the process is this server's deliberate architecture.

## [1.14.4] — 2026-08-14 — Offline fallback + dependency security

When the link drops, the server now probes honestly, refuses internet-only
tools with a local substitute, and can hand the session to a loopback model
(Hermes / Ollama) against the same gated tool surface.

### Added

- **Offline degradation** — `sassy_offline_status`, `sassy_offline_commands`,
  `sassy_offline_handoff`, plus a fail-open netstate gate in `audit_tool`.
- **Hermes native tool calls** against the offline-safe SassyMCP surface
  (`HERMES_TOOLS=1`).

### Fixed

- **Dependabot (30 alerts)** — `pillow` 12.3.0, `cryptography` 50.0.0,
  `mcp` 1.29.0; vscode transitives pinned (`brace-expansion` 5.0.9,
  `fast-uri` 3.1.5, `js-yaml` 4.3.1, `linkify-it` 5.0.2, `nanoid` 3.3.18,
  `postcss` 8.5.23, `undici` 7.29.0).

### Changed

- README header version/licensing line matches the all-or-nothing 1.13+ model.

## [1.14.3] — 2026-08-11 — Agent-guidance accuracy fixes

Every tool name the shipped guidance hands to an AI client now resolves to
a real tool. Previously six names did not exist, so a model following the
playbook would emit failing tool calls.

### Fixed

- **Six non-existent tool names corrected** across the shipped skill file,
  the setup-wizard-generated persona doc, and two runtime hook playbooks:
  `sassy_github_quick_pr` → `sassy_combo_pr_review`, `sassy_arp` →
  `sassy_arp_table`, `sassy_reg_autoruns` → `sassy_autorun_entries`,
  `sassy_wifi_scan` → `sassy_wifi_networks`, `sassy_security_audit_certs`
  → `sassy_cert_check`, `sassy_url_security_headers` → `sassy_url_headers`.
- **PR-review guidance pointed at a tool that creates PRs.** `sassy_ghq_pr`
  opens a pull request; it has no `action="show"` mode. The row now points
  at `sassy_combo_pr_review`, which is what the `pr-review` prompt uses.
- **Two false capability claims removed.** `sassy_linux_exec` has no
  `allow_destructive` parameter (deletes are a hard block with no
  override), and `sassy_autorun_entries` covers Run/RunOnce only — not
  Services, Scheduled Tasks, or IFEO as the forensics playbook claimed.
- **Phantom `madame_*` aliases** no longer advertised; no such tools are
  registered.

### Changed

- Personal/internal references scrubbed from user-facing surfaces: the
  `yomama` SSH example trigger phrase, and `MadameClaude` in the `resume`
  prompt description shown in client slash-command pickers.

## [1.14.2] — 2026-07-29 — Release-audit follow-ups

Closes remaining distribution-audit items after SelfMod removal and
proprietary relicensing.

### Changed

- **`sassy_update_apply` refused in frozen/packaged builds** so marketplace
  installs stay a fixed graded version (check/list/changelog still work).
- Stale "all 257/270 tools" copy scrubbed from setup wizard, skills, README.
- `MIGRATION.md` license footer matches Proprietary (no MIT).
- VS Code extension package version aligned to `1.14.2`.

## [1.14.1] — 2026-07-28 — SelfMod removed entirely (no gate)

Marketplace graders require a fixed version. Opt-in gating was not
enough — SelfMod is gone: no `selfmod` tool group, no `sassy_selfmod_*`
tools, no `SASSYMCP_ENABLE_SELFMOD` escape hatch. The module file remains
as an importable no-op so older packaging lists do not break.

### Removed

- `selfmod` entry from `TOOL_GROUPS`
- `is_selfmod_enabled` / `exclude_gated_modules`
- All `sassy_selfmod_*` tool registrations and the `self_modify` hook
- README / persona / setup / skills copy that marketed hot-reload SelfMod

### Changed

- Protected-path edit refusals point at checkout/PR workflow instead of
  `sassy_selfmod_edit`
- License metadata remains Proprietary (from the 1.14.0 packaging patch)

## [1.14.0] — 2026-07-28 — Marketplace compliance: SelfMod gated, token banner hardened

CuratedMCP / MCP directory review rejected the prior listing because
SelfMod let an installed binary rewrite/hot-reload after install
(incompatible with grading a fixed version), and the mercury core
audit still called out full bearer tokens on stdout plus packaging
concerns. This release closes those gates for public/packaged installs.

### Changed

- **SelfMod is opt-in and omitted from packaged builds.** Frozen /
  `.mcpb` / marketplace installs never register `sassy_selfmod_*`
  tools (no stubs). From a source checkout set
  `SASSYMCP_ENABLE_SELFMOD=1` to restore the developer workflow.
  `always_load` for the `selfmod` group is now `False`;
  `SASSYMCP_LOAD_ALL=1` still skips it unless the opt-in is set.
- **Startup banner never prints the raw bearer token.** Snippets use
  `<token-from-sassymcp-show-token>`; retrieve via `sassymcp show-token`.
- **Listing copy** prefers the SHA256-pinned `.mcpb` from GitHub
  Releases (and `pip install sassymcp`); drop unverified exe/curl
  install instructions from directory submissions.
- MSI `Version` bumped to `1.14.0` (already `perUser` + relative
  `ExtractRoot` from earlier hardening).

### Security

- Token file Windows ACL lockdown / permission checks retained from
  prior hardening; banner leak path closed.

### Tests

- `test_discovery.py` — frozen builds register zero selfmod tools;
  source requires opt-in.
- `test_tool_loader_boost.py` — selfmod absent from cold-start defaults.
- `test_intercept.py` — enables SelfMod only for the rollback unit test.

## [1.13.0] — 2026-07-15 — All or nothing: tier gating removed, everything unlocked

The pro/forensics gate locked 5 tool groups (`github_full`, `android`,
`v020`, `linux`, `system`) plus `forensics` behind a license that could
not actually be purchased (checkout unwired, entitlement map empty). That
subtracted value from every user and produced revenue from none. The gate
is gone: the release model is now all-or-nothing — every tool group ships
unlocked, for everyone, with no key.

### Changed

- **`get_allowed_groups()` returns every known group unconditionally.**
  License state (missing, expired, tampered, corrupt, revoked) affects
  only the displayed tier label, never which groups load. The function
  survives as the single reintroduction point should a real buy→own loop
  ever ship.
- **`_resolve_modules()` no longer consults the license.** `SASSYMCP_GROUPS`
  loads any known group; the "requires Pro license — skipped" path is gone.
- **Licenses are now supporter keys.** `sassy_setup_license` still
  activates/validates/deactivates against LemonSqueezy and the tier label
  still shows in the startup banner, control panel, CLI wizard, and VS Code
  cockpit — as supporter recognition. Refunds still revoke the label via
  the weekly LS check and the fast billing-oracle check.
- **`SASSYMCP_LICENSE_BYPASS` is accepted and ignored** — there is nothing
  left to bypass. Old dev/CI environments that set it keep working.

### Removed

- `FREE_GROUPS` / `PRO_ONLY_GROUPS` / `ADDON_GROUPS` / `TIER_GROUPS` /
  `ALWAYS_ALLOWED` from `sassymcp.license` (nothing outside the module
  imported them). Tier vocabulary lives on as informational
  `KNOWN_TIERS` / `KNOWN_ADDONS`.
- The "BYPASS" startup-banner label and the upsell block in
  `sassy_setup_license action=status` (replaced by a supporter note).

### Tests

- `test_license_gating.py` rewritten to pin the new contract: every
  license state → all groups, exactly; failure modes never crash; the
  supporter-label machinery (generate/parse/validate) still round-trips.
  LemonSqueezy activation tests unchanged and passing.

## [1.12.0] — 2026-07-15 — The board becomes truthful: server-side auto-record + every continuity plane visible

The cockpit's feasibility problem was that its data plane was voluntary: an
LLM had to *choose* to call `sassy_peer_announce`, so the board showed
memories of demos. This release moves the recording into the server itself
and widens the board from one plane (crosslink) to all of them.

### Added

- **Server-side client auto-record.** The audit wrapper reads the MCP
  `initialize` handshake's `clientInfo` from the request context and upserts
  the calling client as a peer on every tool call (throttled to one SQLite
  touch per 15s per client). Claude Desktop, Cursor, Windsurf — any client
  that does work appears on the board as `client-<name>`, alive, with zero
  LLM cooperation. Clean shutdown flips this process's auto-recorded peers
  offline immediately (atexit backdates their session rows).
- **Brain board carries every continuity plane.** `board_snapshot()` (and so
  `sassy_coordination_board`, `sassymcp mesh board`, and the cockpit poll)
  now returns, alongside peers/channels/handoffs/sessions:
  - `memory` — entry/milestone counts, recent keys, active `task_*_state` /
    `task-active` / `blocker_*` rows with value snippets, recent milestones
    (read directly from memory.db; works even when the memory tool group
    isn't loaded).
  - `recent_calls` — tail of audit.jsonl (last 128KB, newest first): the
    MCP's live pulse.
  - `hooks` — every registered playbook with triggers and active state,
    continuity playbooks (session_startup, session_handoff, coordination,
    crosslink) sorted first. Planes degrade to an error marker; the core
    board never breaks.
- **Continuity playbooks always active.** The server activates
  session_startup / session_handoff / coordination / crosslink hooks at
  boot, so `sassy_hooks_list` shows any connecting agent the startup and
  handoff protocol without the agent knowing to activate anything.
- **Cockpit webview**: Memory card (active task state + milestones),
  Continuity playbooks card (Coordination tab), and a Live activity feed
  (Dashboard tab) rendering the audit tail.
- **Control Panel "Brain" tab**: agents-on-the-mesh, memory stats,
  milestones, and live tool calls as generic-renderer views
  (`sassy_peer_list`, `sassy_memory_stats`, `sassy_memory_milestones` join
  the read-only cockpit allowlist).

### Changed

- **Announce heartbeats no longer flood the channel.** `sassy_peer_announce`
  refreshes the sessions row on every call, but posts a peer-announce
  MESSAGE only when the peer is new, its identity/capabilities changed, or
  the newest announce went stale. Liveness now reads the sessions row
  (which heartbeats and auto-record refresh) instead of message age, so
  channel counts mean something again.

## [1.11.0] — 2026-07-14 — Sassy Brain cockpit: the tabbed coordination UI

The `feat/sassy-brain-cockpit` branch (all four phases of the 2026-06-06
design spec) lands on main. One feature, three surfaces, one data plane.

### Added

- **Sassy Brain Cockpit (VS Code).** `SassyMCP: Open Sassy Brain Cockpit`
  (also a click on the status-bar item) opens a branded React webview with
  three tabs:
  - **Coordination** — the hero: live peer board (Claude / Cursor / Hermes /
    remote nodes), crosslink channels with message counts, handoff timeline,
    Start-Hermes button, Android tile.
  - **Dashboard** — brain status: license tier, memory/audit/persona
    counts, per-group tool availability, version.
  - **Actions** — card launcher with fuzzy filter (announce, observe/mirror
    phone, wizard, audit log, brain folder).
  Built from `sassymcp-vscode/webview/` (Vite + React, self-contained IIFE —
  no CDN, CSP-nonced; `media/cockpit/` is gitignored build output). The
  webview never touches the filesystem: it posts intents to the extension
  host, which talks to the already-running server.
- **Coordination module** (`sassy_peer_announce`, `sassy_peer_list`,
  `sassy_peer_delegate`, `sassy_coordination_board`) — multi-AI peer mesh
  riding the existing `crosslink.db`; joins the `v020` (Pro) group. 274
  tools across 36 modules.
- **Standalone desktop app** (`python -m sassymcp.desktop`) — the same
  cockpit outside VS Code (pywebview host + JS bridge).
- **Overlay quick-launcher** (`python -m sassymcp.overlay`) — tray icon +
  global hotkey for reach when no editor is open.
- **`sassymcp mesh` subcommand** — `board | brain | phone | peers |
  announce | delegate` as one JSON line, for external UIs shelling out to a
  bundled exe.

### Fixed

- `sassymcp install` skill deployment strips the repo's leading CodeMark/CMI
  HTML comment, so deployed SKILL.md / rules files start at the YAML
  frontmatter or H1 as each client requires.

## [1.10.2] — 2026-06-30 — Control Panel cockpit: read-only tool visualizers

### Added

- **Full-stack visibility in the server-served Control Panel.** Five new tabs
  turn the operational tools an LLM rarely calls into a live dashboard:
  - **Server** — health, live metrics, tool usage/stats, recent tool calls
    (visible on every tier, no license needed).
  - **Network** — `sassy_netstat`, `sassy_open_ports`, `sassy_arp_table`.
  - **Processes** — `sassy_system_info`, `sassy_processes`, `sassy_autorun_entries`.
  - **Security** — `sassy_defender_status`, `sassy_firewall_status`, `sassy_eventlog`.
  - **Screen** — `sassy_screen_glance` (image), `sassy_list_windows`, `sassy_screen_ocr`.
- **Generic result renderer.** One endpoint runs a view's tool and the backend
  auto-detects how to draw it — table (process list), image (screenshot),
  key/value card (system info), or text (netstat) — so new read-only tools are a
  one-line `_COCKPIT_VIEWS` entry with no bespoke UI.
- The catalog reports per-view availability, so tools gated behind the
  `system` / `v020` / `forensics` groups show "not in this tier" instead of
  failing when they aren't loaded.

### Security

- The cockpit can invoke only a hard allowlist of **read-only** tools
  (`_COCKPIT_TOOLS`). There is no code path from a panel request to `sassy_shell`,
  fileops writes, selfmod, or any mutating tool. Calls reuse the registered
  tools, so each one is still recorded in the audit trail.

## [1.10.1] — 2026-06-25 — Fix: concurrent clients no longer wedge each other

### Fixed

- **Two MCP clients calling tools at the same time no longer freeze each
  other.** Claude Desktop multiplexes every chat onto a *single* stdio server
  process (one asyncio event loop) — it does not spawn a process per chat. Yet
  nearly every tool body did synchronous blocking work (SQLite, file I/O,
  screenshots/OCR) directly on that loop. With one chat this was invisible
  (calls are sequential anyway); with two, any in-flight blocking call starved
  the loop and froze the other chat until it timed out.
  - The audit wrapper now runs synchronous tools via `asyncio.to_thread`, and
    `_wrap_all_tools` forces `tool.is_async = True` so FastMCP awaits the
    (always-async) wrapper even for `def`-declared tools. Net effect: **a
    blocking tool written as a plain `def` is automatically offloaded to a
    worker thread and can never block the event loop.**
  - Converted the confirmed loop-blockers to plain `def`: `state_manager`,
    `memory`, `fileops`, `vision` (single-shot capture/OCR), `crosslink`,
    `editor`, `audit`. SQLite-backed modules (`state_manager`, `memory`) now
    open a fresh per-call connection (`with closing(open_db(...))`) instead of
    sharing one connection, which is required once calls run on worker threads.
  - Registry / eventlog / web_inspector were already non-blocking (they offload
    via `create_subprocess_exec` / `httpx.AsyncClient`) and were left as-is.

## [1.10.0] — 2026-06-25 — Cross-platform (macOS / Linux) + Control Panel + tool discovery

### Added — Cross-platform support (one source, routed at the head)

- SassyMCP now runs natively on macOS and Linux as well as Windows, from the
  *same* source (no per-OS forks). A new routing head, `sassymcp._platform`,
  resolves the host OS once at import and hands every module the correct
  command for that host. The workhorse is
  `_platform.pick(windows=…, macos=…, linux=…)`, which keeps each command's
  platform variants together at the call site, plus named helpers
  (`default_shell`, `clipboard_get/set_argv`, `adb_candidates`,
  `open_path_argv`, …) for the routings that recur.
  - **Shell** (`sassy_shell`) — adds `bash`/`zsh`/`sh`; the default shell is
    now the host's native shell (PowerShell on Windows, the login shell on
    macOS/Linux). PowerShell `&&`→`;` normalization runs only for PowerShell;
    POSIX shells run verbatim.
  - **System info** — clipboard (`pbcopy`/`pbpaste`), event log
    (`log show` / `journalctl`), firewall (`socketfilterfw` / `ufw`),
    endpoint protection (Gatekeeper + SIP + XProtect in place of Defender),
    Wi-Fi scan (`airport`/`system_profiler` / `nmcli`), ACLs (`ls -le` /
    `getfacl`), Bluetooth (`blueutil`/`system_profiler` / `bluetoothctl`),
    and notifications (`osascript` / `notify-send`) all route per host.
  - **Window control** (`sassy_focus_window`, `sassy_resize_window`,
    `sassy_snap_window`, `sassy_close_window`, `sassy_list_windows`,
    `sassy_desktop_state`) — macOS uses AppleScript via System Events (needs
    Accessibility permission); Linux is best-effort via wmctrl/xdotool.
    Multi-monitor + DPI via AppKit (NSScreen) on macOS.
  - **Port scan** (`sassy_port_scan`) — the PowerShell fallback is replaced by
    a portable async TCP scanner that runs on every OS when nmap is absent.
  - **Remote SSH** (`sassy_linux_exec`) — native OpenSSH `ssh` on macOS/Linux
    (with `sshpass`/agent/key support) alongside PuTTY `plink` on Windows.
  - **Tooling** (`sassy_setup_tools`) — installs via the host package manager
    (winget / Homebrew / apt) and resolves adb/scrcpy/tesseract/nmap/ssh from
    host-appropriate locations.
  - **Hardening** — the sensitive-read denylist now covers macOS Keychain and
    browser-credential stores.
  - **Build/packaging** — `sassymcp.spec` is platform-aware (pyobjc on macOS,
    pywinauto excluded off-Windows); `pywinauto` is a Windows-only dependency
    and pyobjc macOS-only (environment markers); `build.sh` mirrors
    `build.bat` for macOS/Linux. PyInstaller can't cross-compile — build each
    artifact on its own OS.

### Added — Control Panel (loopback web UI)

- **SassyMCP Control Panel** (`sassymcp.control_panel`) — a localhost-only,
  token-gated web UI served from its own daemon-thread HTTP server,
  independent of the MCP transport (works under stdio and HTTP alike).
  Three panes:
  - **Event log** — tails `audit.jsonl` (tool calls, intercepts, policy
    decisions), with optional 5s auto-refresh.
  - **Settings** — permission mode, sandbox roots, legacy
    `interceptor.destructiveAction`, live tier display.
  - **Classifiers & rules** — read-only view of the built-in destructive
    classifiers (delete keywords, catastrophic always-blocks, tiered regex
    patterns) plus an editor for the allow/ask/deny rules layer.
- **`sassy_panel` tool** — `status` / `start` / `stop` / `url`. Opt-in:
  the panel starts at server boot only when `panel.enabled` is set (or
  `SASSYMCP_PANEL=1`), so stdio installs never open a port unasked. Binds
  `127.0.0.1` and requires the per-install token in
  `~/.sassymcp/control_panel.token`.

### Added — tool discovery (see docs/releases/v1.10.0.md)

- `sassy_self_check` (manifest vs live-registry reconciliation, BROKEN-module
  detection) and `sassy_tool_catalog` (live name/purpose/group map), plus
  frozen-safe selfmod stubs and the `/sassymcp:discover` prompt.

## [1.9.0] — 2026-06-23 — Permission engine (modes + sandbox jail + rules)

### Added

- **Permission policy engine (`sassymcp.policy`)** — one `evaluate()` is now
  the single decision point for "may this operation proceed?", folding the
  destructive-command classifier, the protected-path guard, and runtime
  config into four modes:
  - `strict` — block destructive patterns everywhere (the prior default)
  - `confirm` — destructive patterns return a confirm token
  - `sandbox` — relaxed gating *inside* the configured project roots; any
    path resolving *outside* the jail is refused (incl. `..`/symlink escapes).
    The "run an ungated LLM, but confined to the project folder" mode.
  - `bypass` — allow everything except protected paths (explicit, audited)
  - A Claude-style allow/ask/deny **rules layer** (tool-glob + path-glob +
    command-regex; first match wins) overrides the mode default.
  - The catastrophic block-list (format/mkfs/etc.) and the protected-path
    invariant (the SassyMCP source tree + `~/.sassymcp`) hold in **every**
    mode, including bypass.
- **`sassy_permission` tool** — view/set the mode, manage sandbox roots, and
  add/clear rules from chat (`status` / `set_mode` / `add_root` /
  `remove_root` / `add_rule` / `clear_rules`).
- Back-compat: with `permission.mode` unset, the mode is derived from the
  existing `interceptor.destructiveAction`, so installs are byte-for-byte
  unchanged until they opt in.

### Fixed

- **Shell interceptor treated piped/compound deletes' command names as files.**
  `_parse_delete_targets` ignored pipeline/statement boundaries, so
  `Get-ChildItem … | Remove-Item`, `dir | del`, and `cd x; rm y` scooped up
  the command name, operators (`|`, `&&`), and script-block fragments as
  "files to move to `_DELETE_`" — and sometimes moved the wrong files. Now
  only a bare leading delete invocation auto-stages (parsing targets from its
  own statement); embedded deletes route to the normal block/confirm path.

### Build

- `build-mcpb.ps1` now emits a `.dxt` copy alongside the `.mcpb` (identical
  format) so older Claude Desktop builds — and any client still keyed to the
  old extension — can install the same bundle. Attach both to releases.

## [1.8.1] — 2026-06-18 — Dependency maintenance

### Maintenance

- **Cleared all open Dependabot alerts** — bumps applied directly on `main`
  (the PR branches had diverged from the 1.8.0 tree), rebuilt, full suite
  green:
  - Python (`uv.lock`): `cryptography` 48.0.0 → 49.0.0, `starlette`
    1.0.1 → 1.3.1, `python-multipart` 0.0.29 → 0.0.32, `pyjwt`
    2.12.1 → 2.13.0.
  - VS Code extension (build/dev deps): `@vscode/vsce` 2.27 → 3.9.2,
    `markdown-it` 14.2.0, `undici` → 7.28.0, `form-data` → 4.0.6. Two
    high-severity advisories cleared; `npm audit` reports 0 vulnerabilities.
- Rebuilt `sassymcp.exe` / `.mcpb` against the updated dependency tree;
  frozen-exe smoke check (supervise + stdio init) passes.

## [1.8.0] — 2026-06-18 — Process supervisor (`sassymcp supervise`)

### Added

- **`sassymcp supervise` — an orphan-proof, self-healing process manager**
  for the runtime tree. It runs the HTTP bridge (and, optionally, the
  cloudflared tunnel) as managed children, health-checks them, and
  restarts crashed/hung children with exponential backoff. Subcommands:
  `start` / `stop` / `status` / `restart <role>`.
  - **Orphan-proof teardown** (`sassymcp/_jobctl.py`): on Windows a Job
    Object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` (via `ctypes`/
    `kernel32` — no `pywin32`, so it works in the frozen exe); on POSIX a
    new session per child plus `killpg`, and `PR_SET_PDEATHSIG` on Linux.
    A hard `kill -9` / `TerminateProcess` of the supervisor leaves **zero**
    surviving children — no orphaned bridge holding a wedged SQLite/WAL
    lock.
  - **Readiness health check** POSTs to the bridge's `/mcp` and recycles a
    *hung-but-alive* bridge — the failure Windows Task Scheduler can never
    catch.
  - **Crash-survivable control surface**: a single-instance pidfile, an
    on-disk child registry (`supervisor-children.json`), and a file
    command channel under `$SASSYMCP_HOME` — `status` works even when the
    bridge is dead, so an operator (or agent) can recover a wedged system.
- **`SASSYMCP_SUPERVISED=1`**: when the bridge runs under the supervisor,
  `sassy_selfmod_restart` now exits and lets the supervisor respawn it,
  instead of detaching its own successor (which would race for the port).
- **Test hygiene** (`tests/conftest.py`): an autouse fixture reaps any
  child process a test leaks (scoped to pytest's own descendants), so a
  failed test can't wedge a later one's DB lock.

### Notes

- `start-supervised.bat` is the recommended launcher; the legacy
  `taskkill /f` port-kill in `start-tunnel.bat` was the source of wedged
  locks. stdio mode is intentionally not supervised (the MCP client owns
  that pipe).

## [1.7.2] — 2026-06-17 — `.mcpb` bundle + first built release

### Changed

- **Desktop bundle migrated from `.dxt` to `.mcpb`** — Anthropic's MCP
  Bundle format. `manifest.json` now declares `manifest_version: "0.2"`
  (the deprecated `dxt_version` field is removed), and the bundle is
  packed and validated with the official `@anthropic-ai/mcpb` CLI. The
  staging dir was renamed `dxt/` → `mcpb/` and `scripts/build-dxt.ps1`
  → `scripts/build-mcpb.ps1`.
- **Rebuilt `sassymcp.exe` from current `main`**, so the distributed
  binary now contains the v1.7.1 `install --client auto`/`all` fix.
  (v1.7.1 was a source-only tag with no published artifact; v1.7.2 is
  the first built release of the 1.7.x line.)

### Verification

- Frozen-exe QC against the rebuilt binary: `sassymcp.exe install
  --client auto --dry-run` exits 0 and lists clients; `--client bogus`
  exits 2 with the valid-name hint; the stdio `initialize` handshake
  returns `serverInfo`; `--http` boot answers `/mcp` with 200. Full
  pytest suite green. `mcpb validate` + `mcpb info` pass on the bundle.

## [1.7.1] — 2026-06-15 — Fix: `install --client auto` crash

### Fixed

- **`sassymcp install --client auto` (and `--client all`) no longer exits 2
  with "Unknown client: 'auto'".** `auto`/`all` are now recognized as
  sentinels meaning "every detected client" — identical to omitting
  `--client`. The old code treated the entire `--client` value as a single
  short_name to filter on, so the advertised `install --client auto` and the
  bundled exe's TTY wizard quick-install (which passes `auto`) both crashed
  before writing any client config. `patch_client()` already skips
  undetected clients, so fanning out over all of them is safe.
- The DXT first-run hook was never affected — it uses `--auto-other` — so
  drag-drop installs into Claude Desktop kept working. The crash only hit
  users who ran the documented command or the exe's interactive menu.
- Unknown `--client` values now print the valid short_names plus the
  `auto`/`all` sentinels instead of a bare "Unknown client".

## [1.7.0] — 2026-06-15 — Perpetual licensing + core refocus

A focused core release. The product surface is the MCP server itself —
the frozen `sassymcp.exe`, the `.dxt` bundle, the Python modules, and the
launcher `.bat` files. Experimental "Sassy Brain" cockpit/desktop work
stays out of this repo's release line.

### Changed

- **Billing pivots from subscription to one-time perpetual license.**
  LemonSqueezy is now configured for a perpetual buy-once entitlement
  instead of a recurring subscription. Activation, validation, and the
  fast revocation oracle are unchanged; only the purchase model moved.
- **LS post-purchase automation** (`tools/ls-setup`) for variant +
  webhook provisioning after the dashboard is configured.

### Removed

- **Multi-AI coordination mesh.** `sassy_peer_announce`,
  `sassy_peer_list`, `sassy_peer_delegate`, and `sassy_coordination_board`
  (the `coordination` module), the `_brain_status` / `_phone_status`
  snapshot helpers, and the `sassymcp mesh` CLI subcommand are removed.
  These were scaffolding for the separate Sassy Brain cockpit and do not
  belong in the core server. The `v020` tool group keeps vision, app
  launcher, web inspector, and crosslink.

### Maintenance

- Dependency bumps closing Dependabot alerts: `starlette` 0.52.1 → 1.0.1,
  plus dev-dependency bumps (`qs`, `tmp`) in the VS Code extension.

## [1.6.0] — 2026-05-20 — Monetization-ready

The big one: SassyMCP is now sold through LemonSqueezy with real
tier-based gating, online revocation, and a buyer-side activation flow.
Free tier still runs out of the box with no key required — just gets
fewer groups.

### Added

- **Tier enforcement** (`sassymcp/license.py`). `get_allowed_groups()`
  now consults the active license and returns only what the buyer has
  paid for. Three sets:
  - `FREE_GROUPS` — core, meta, github_quick, persona, setup,
    infrastructure, utility, selfmod, memory, updater, prompts, combos.
  - `PRO_ONLY_GROUPS` — github_full, android, v020, linux, system.
  - `ADDON_GROUPS["forensics"]` — security_audit, registry (a new
    `forensics` group carved out of the old `system` group).
  - All failure modes (missing / corrupt / tampered / expired) silently
    downgrade to free. The product never bricks.
- **`SASSYMCP_LICENSE_BYPASS=1`** dev escape hatch. Logged at WARNING.
- **LemonSqueezy integration** (`sassymcp/_lemonsqueezy.py`):
  - `activate()`, `validate()`, `deactivate()` against LS's License API.
  - Variant-id → entitlement mapping with env override
    `SASSYMCP_LS_VARIANT_MAP` for staging.
  - `quick_revocation_check()` against SassyMCP's billing Worker.
- **`activate_via_lemonsqueezy()`** + **`deactivate_via_lemonsqueezy()`**
  in `license.py` — full activation flow, mints internal HMAC payload
  from LS response so offline use keeps working, defers deactivation
  on network errors so buyers don't burn seats.
- **Fast revocation oracle** (`sassymcp-billing/` Cloudflare Worker).
  Verifies LS `X-Signature` HMAC, classifies events, stores revocations
  in KV keyed by `sha256(license_key)` so raw keys never land in KV or
  logs. Public `/lemonsqueezy/check/:hash` is edge-cached 60s. Cuts
  refund-to-revocation latency from ~7 days to seconds.
- **Startup fast-check + weekly authoritative re-validate** scheduled
  non-blocking by `server.py`. Fast oracle short-circuits the LS round-
  trip when it already has a revocation entry.
- **`sassy_setup_license validate`** MCP action for on-demand re-check.
- **License `addons` field** for stacking add-ons additively on top of
  the base tier (`{tier: pro, addons: ["forensics"]}`).
- **Server startup log** now shows actual tier label and resolved
  allowed-groups set instead of `list(TOOL_GROUPS.keys())`.
- **Billing Worker** scaffold: `wrangler.toml.example`, `.gitignore`,
  `package.json`, `src/index.js`.
- **CLI**: new `sassymcp setup` subcommand opens the interactive wizard
  alongside `generate-token`, `show-token`, `install`.
- **TTY wizard**: double-clicking `sassymcp.exe` (or running it from a
  terminal with no other flags) now opens a menu instead of starting an
  HTTP server with no UI. Menu covers quick install, license activation,
  token management, and explicit run-as-server.
- **32 new tests** covering tier gating, LS activation, weekly check,
  and the fast revocation oracle.

### Changed

- `weekly_validation_check()` now routes LS-issued keys through LS, and
  consults the billing Worker first as a fast pre-check. Network errors
  at either layer leave the local license alone.
- `sassy_setup_license` rewired for LS — `activate` calls
  `activate_via_lemonsqueezy()`, `deactivate` calls
  `deactivate_via_lemonsqueezy()`. The legacy HMAC-only `save_license`
  path remains for self-signed dev keys.
- `_tool_loader.py`: `system` group split. Forensics modules
  (`security_audit`, `registry`) now live in their own `forensics`
  group so the add-on can gate them independently.
- DXT manifest bakes `SASSYMCP_BILLING_BASE=https://billing.sassyconsultingllc.com`
  into the spawned process env so the fast revocation oracle is
  reachable from a stock install.

### Buyer-visible behavior

| License state | What loads |
|---|---|
| No key | Free baseline only (~12 groups, ~30 tools) |
| Valid pro | Free + pro groups (~17 groups, ~140 tools) |
| Forensics add-on | + `security_audit`, `registry` modules |
| Expired / tampered / corrupt | Silently downgrades to free baseline |

### Commercial model

One-time perpetual license per machine, sold through LemonSqueezy. No
recurring subscription. The buyer pays once, receives a key, activates
on the machines they own (up to the per-license seat cap configured on
the LS variant). Refunds revoke via the `order_refunded` webhook;
license deactivation by the buyer (LS dashboard self-serve) revokes via
`license_key_updated`. The billing Worker subscribes to exactly four
events: `order_created`, `order_refunded`, `license_key_created`,
`license_key_updated`.

## [1.5.0] — 2026-05 — Frozen-exe completeness

- Frozen `sassymcp.exe` via PyInstaller, lean build, generalized for
  sale (Mercury-2 security audit pass).
- Multi-client auto-config (`sassymcp install --client auto`) detects
  Claude Desktop, Claude Code, Cursor, Cline, Continue, Windsurf, Zed,
  VS Code Copilot, Grok Desktop.
- DXT bundle ships as a drag-drop install for Claude Desktop.

## [1.4.2] — Earlier — sassy_shell timeout auto-promote

- `sassy_shell` MCP-safe timeout auto-promote: long-running commands
  automatically promoted to background sessions so the MCP client
  doesn't time-out the call.

## [1.4.1] — Earlier — Marketplace readiness

- CI: opt-in node24 build target.
- Marketplace-ready packaging touches.

## Older

Pre-1.4 history lives in `git log`. SassyMCP was developed iteratively
without a written changelog until v1.4.1; this file starts the record
going forward.
