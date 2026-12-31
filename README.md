<!--
   Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
   SPDX-License-Identifier: Apache-2.0
-->
<!-- mcp-name: io.github.sassyconsultingllc/sassymcp -->
# SassyMCP

**One MCP server to replace them all.**

**310 tools | 42 modules | 19 tool groups | Replaces 75+ MCP servers | ~35MB standalone exe**

*Current version: v1.21.2 | Apache-2.0, every tool included*

Compatible with Claude Desktop, Grok Desktop, Cursor, Windsurf, and any MCP client.

> **The official GitHub MCP server has [critical SHA-handling bugs](https://github.com/github/github-mcp-server/issues/2133).** SassyMCP's GitHub module uses correct blob SHA lookups, proper path encoding, atomic multi-file commits via Git Data API, retry logic with exponential backoff, and rate-limit awareness. It's a drop-in replacement that actually works.

## Why SassyMCP?

The MCP ecosystem is fragmented. Need file operations? Install Filesystem server. Need terminal? Desktop Commander. GitHub? Another server. Android? Another. Screenshots? Another. You end up with 6-10 separate MCP servers, each consuming context window, each with its own config, bugs, and update cycle.

SassyMCP replaces **75+ individual MCP servers** — including [Desktop Commander](https://github.com/wonderwhy-er/DesktopCommanderMCP) (5.9k stars), [Windows-MCP](https://github.com/CursorTouch/Windows-MCP) (5k stars), [GitHub MCP Server](https://github.com/github/github-mcp-server) (28.6k stars), Anthropic's official [Filesystem](https://github.com/modelcontextprotocol/servers/tree/main/src/filesystem) and [Memory](https://github.com/modelcontextprotocol/servers/tree/main/src/memory) servers, [mobile-mcp](https://github.com/mobile-next/mobile-mcp) (4.4k stars), and dozens more — with a single ~35MB exe.

**Key differentiators:**
- **Smart Tool Loading** — Only loads tool groups you use. Reduces context window overhead from ~25K tokens to ~5K tokens by default.
- **Dynamic Vision** — Real-time screen monitoring with change detection for both desktop and Android. No more screenshot-and-pray.
- **Android Interaction** — Full phone control via UI accessibility tree: tap, swipe, type, with automatic sensitive context detection (auth/payment screens auto-block).
- **Pause/Resume** — User takes over the phone for manual steps (login, 2FA, account selection), AI watches and learns, then resumes autonomously.
- **Usage Tracking** — ML-lite scoring of tool invocations with exponential decay. Your most-used tools load first.
- **Context Estimation** — Built-in tool to measure how much of your 200K context window tool definitions consume.
- **Response Minification** — GitHub API responses stripped of URL metadata bloat (40-70% smaller).
- **Safe Delete** — Delete commands (`rm`, `del`, `Remove-Item`, etc.) are intercepted across all shells. Instead of destroying files, targets are moved to a `_DELETE_/` staging folder in the same directory for human review — protecting against AI hallucinations.
- **Guided Setup** — Wizard walks through persona, GitHub token, SSH credentials, and optional tool discovery.

## What It Replaces

| Domain | SassyMCP Module | Replaces | Top Alternative |
|--------|----------------|----------|----------------|
| File operations | FileOps, Editor | 11 filesystem/editor MCP servers | [Filesystem](https://github.com/modelcontextprotocol/servers/tree/main/src/filesystem) (Anthropic official) |
| Shell / terminal | Shell, Session | 5 shell MCP servers | [Desktop Commander](https://github.com/wonderwhy-er/DesktopCommanderMCP) (5.9k stars) |
| Desktop automation | UIAutomation, Vision | 9 desktop MCP servers | [Windows-MCP](https://github.com/CursorTouch/Windows-MCP) (5k stars) |
| GitHub / Git | GitHub Quick, GitHub Full | 5 GitHub/Git MCP servers | [GitHub MCP Server](https://github.com/github/github-mcp-server) (28.6k stars) |
| Android / phone | ADB, PhoneScreen | 9 mobile MCP servers | [mobile-mcp](https://github.com/mobile-next/mobile-mcp) (4.4k stars) |
| Network scanning | NetworkAudit | 8 nmap/security MCP servers | [mcp-for-security](https://github.com/cyproxio/mcp-for-security) (601 stars) |
| Security auditing | SecurityAudit | 8 security MCP servers | [mcp-security-hub](https://github.com/FuzzingLabs/mcp-security-hub) (509 stars) |
| SSH / remote Linux | Linux | 7 SSH MCP servers | [ssh-mcp](https://github.com/tufantunc/ssh-mcp) (365 stars) |
| Memory / state | Memory, StateManager | 7 memory MCP servers | [mcp-memory-service](https://github.com/doobidoo/mcp-memory-service) (1.6k stars) |
| OCR / screen reading | Vision | 7 OCR/vision MCP servers | [PaddleOCR MCP](https://paddlepaddle.github.io/PaddleOCR/) |
| Web inspection | WebInspector, Utility | 7 web/fetch MCP servers | [Fetch](https://github.com/modelcontextprotocol/servers/tree/main/src/fetch) (Anthropic official) |
| Windows system | Registry, ProcessManager, Clipboard, EventLog, Bluetooth | 13 Windows MCP servers | [Windows-MCP](https://github.com/CursorTouch/Windows-MCP) (5k stars) |

**Plus features with no MCP server equivalent:** phone pause/resume with sensitive context detection (auto-blocks on login/payment screens), operational hooks (14 expert playbooks), safe delete interception, Windows autorun forensics, Android+Windows clipboard sync, usage-weighted smart loading.

## Licensing

**SassyMCP is open source under the [Apache License 2.0](LICENSE).** Use it at home, at work, on client projects, in a company, in your own products. Modify it, redistribute it, fork it. Everyone runs the same build with all 310 tools; there is no free/pro split and nothing is gated.

Apache-2.0 also gives you an explicit patent grant from the contributors, and asks that redistributions keep the [LICENSE](LICENSE) and [NOTICE](NOTICE) files. Plain-English details are in [LICENSING.md](LICENSING.md).

**Supporting development (optional):** if SassyMCP saves you or your team time, you can buy a one-time supporter or business supporter license through [LemonSqueezy](https://sassyconsultingllc.com/store). It records a supporter badge in the startup banner, control panel, and VS Code cockpit. It unlocks nothing and isn't required for any use. Refunds revoke the badge automatically.

**Activation flow (supporter keys):**
1. Purchase at `https://sassyconsultingllc.com/store` — LemonSqueezy emails you a key (`XXXXXXXX-XXXX-XXXX-XXXX-XXXXXXXXXXXX`).
2. Activate from your AI agent: `sassy_setup_license action=activate key=...`
3. Or from a terminal: `sassymcp.exe setup` opens the interactive menu.

**Offline operation:** Once activated, a local HMAC-signed payload lets the license tier validate fully offline. A weekly re-check against LS catches refunds and cancellations; a faster startup check against the SassyMCP billing oracle cuts refund-to-revocation latency to seconds. Missing, expired, tampered, or corrupt license files just show the free label — tool availability is never affected.

**Back-compat:** `SASSYMCP_LICENSE_BYPASS=1` (the old dev escape hatch that unlocked gated groups) is accepted and ignored — there is nothing left to bypass.

## Running supervised (`sassymcp supervise`)

For always-on / remote deployments, run SassyMCP under its built-in supervisor instead of bare launcher scripts:

```
sassymcp.exe supervise start              # bridge only (127.0.0.1:21001)
sassymcp.exe supervise start --tunnel-mode managed   # also run the cloudflared tunnel as a child
sassymcp.exe supervise status             # JSON status; exit code != 0 if unhealthy
sassymcp.exe supervise stop               # graceful stop
```

The supervisor owns the runtime tree and makes it self-healing and **orphan-proof**:

- **No orphans, ever.** A hard kill of the supervisor (crash, `kill -9`, `taskkill /f`) takes every child with it — on Windows via a Job Object (`KILL_ON_JOB_CLOSE`), on Linux via process groups + `PR_SET_PDEATHSIG`. No leftover bridge holding a wedged SQLite/WAL lock, which is what the old `taskkill`-based scripts caused.
- **Self-healing.** Crashed children restart with exponential backoff (and give up cleanly after a crash-loop, rather than spinning).
- **Catches hangs.** An HTTP readiness probe recycles a *hung-but-alive* bridge — the failure a Windows scheduled task can never detect.
- **Crash-survivable control.** A pidfile + on-disk registry under `$SASSYMCP_HOME` mean `supervise status`/`stop` work even when the bridge is down, so an operator or agent can recover a wedged system.

`start-supervised.bat` wraps this as the recommended Windows launcher. stdio mode (Claude Desktop pipe) is client-owned and intentionally not supervised.

## Modules

| Module | Tools | Group | Description |
|--------|-------|-------|-------------|
| **Meta** | 11 | meta | Context estimation, tool usage analytics, group management |
| **Batch** | 1 | meta | Multi-tool batch fan-out in a single call |
| **FileOps** | 10 | core | Read, write, search, move, copy, edit, mkdir, file info, safe delete |
| **Shell** | 2 | core | PowerShell, CMD, WSL execution with syntax normalization and delete interception |
| **UIAutomation** | 6 | core | Desktop state, click, type, hotkeys, screenshots, screen info |
| **Editor** | 2 | core | Surgical find/replace, multi-edit |
| **Audit** | 4 | core | Audit log read, search, clear, false-positive tracking |
| **Session** | 6 | core | Persistent terminal sessions (start, read, send, stop) |
| **GitHub Quick** | 6 | github_quick | Daily-driver: push_files, get_file, issue, PR, protect |
| **GitHub Full** | 80 | github_full | Complete GitHub API: repos, issues, PRs, actions, security, gists |
| **Persona** | 7 | persona | Expert-mode directives, decision framework, engineering standards |
| **Utility** | 11 | utility | Env vars, toast, zip/tar/unzip/untar, HTTP requests, file diff |
| **SetupWizard** | 7 | setup | Setup wizard, GitHub token guide, SSH setup, tool checker, license activation |
| **ToolsManager** | 1 | setup | External tool bootstrap and detection |
| **Observability** | 3 | infrastructure | Health, metrics, tool stats |
| **StateManager** | 3 | infrastructure | Persistent key-value state across sessions |
| **RuntimeConfig** | 5 | infrastructure | Permission modes, runtime config, recent tool calls |
| **Offline** | 3 | infrastructure | Offline fallback status and local-model handoff |
| **Memory** | 9 | memory | Persistent cross-session memory, milestones, task handoffs, pattern learning |
| **Updater** | 4 | updater | Version checks, changelog, self-update |
| **ADB** | 10 | android | Android shell, packages, file transfer, logcat, screencap |
| **PhoneScreen** | 14 | android | UI tree reader, phone glance/watch, tap/swipe/type/key, pause/resume, scrcpy |
| **iPhone** | 6 | iphone | iOS device info, screenshot, syslog, apps, IPA install — experimental, needs libimobiledevice |
| **NetworkAudit** | 7 | system | netstat, ARP, WiFi scan, port scan, DNS, traceroute |
| **ProcessManager** | 5 | system | Cross-platform process list/kill, system info |
| **Bluetooth** | 3 | system | Windows + Android BT enumeration |
| **EventLog** | 3 | system | Windows Event Log + Android logcat |
| **Clipboard** | 4 | system | Cross-platform clipboard sync |
| **SecurityAudit** | 7 | forensics | Hash, permissions, certs, APK, firewall, Defender |
| **Registry** | 4 | forensics | Read, write, export, autorun forensics (Windows) |
| **Vision** | 8 | v020 | Screen capture, OCR, dynamic glance/watch/diff |
| **AppLauncher** | 6 | v020 | Launch apps, focus/close/resize/snap windows |
| **WebInspector** | 5 | v020 | Security headers, URL screenshots, tech stack detection |
| **Browser** | 15 | browser | Drive a separate browser directly: read pages, click, type, upload, tabs |
| **SassyBrowser** | 13 | browser | Drive the Sassy Browser you have open, with your signed-in session |
| **Crosslink** | 7 | v020 | Cross-session messaging via HTTP API + SQLite |
| **Coordination** | 4 | v020 | Multi-agent coordination board and peer delegation |
| **Linux** | 1 | linux | Remote SSH execution via plink/OpenSSH |
| **Combos** | 3 | combos | Multi-step workflows in one call: PR review, phone observe, codebase grep |
| **Prompts** | 0 | prompts | MCP slash-menu shortcuts (no tools — prompts only) |
| **SelfMod** | 0 | — | Retired stub — self-modification removed (no tools) |

*Counts generated from the registered tool set (310 tools across 42 modules, 19 groups; the `prompts` group exposes MCP prompts rather than tools).*

*Full per-tool reference (generated): [docs/TOOLS.md](docs/TOOLS.md).*

### iPhone support (experimental)

SassyMCP can talk to iPhones over USB via [libimobiledevice](https://libimobiledevice.org/). This is new in v1.16.0 and experimental — Android-over-ADB remains the mature path.

**Prerequisites**

- Install libimobiledevice: `brew install libimobiledevice` (macOS) or `sudo apt install libimobiledevice-utils` (Linux). Windows hosts have limited support — use WSL2 or a macOS/Linux host.
- Pair the device once: run `idevicepair pair` and tap **Trust** on the iPhone. iOS 17+ requires this pairing step before any tool will see the device.
- If several iPhones are connected, pass the `udid` parameter (from `sassy_iphone_list`) to target one.

**Tools:** `sassy_iphone_list`, `sassy_iphone_info`, `sassy_iphone_screenshot`, `sassy_iphone_syslog` (bounded capture), `sassy_iphone_apps`, `sassy_iphone_install` (requires `confirm='YES'`). Every tool degrades gracefully when the binaries or a trusted device are missing — you'll get an install hint or a pairing reminder, never a traceback.

## Dynamic Vision

### Desktop (Vision module)

Traditional MCP screenshots are blind — you capture one frame and hope it's the right one. SassyMCP's dynamic vision changes this:

| Tool | Purpose |
|------|---------|
| `sassy_screen_glance` | Fast grayscale capture at ~3-6KB. Call repeatedly to "watch" the screen. |
| `sassy_screen_watch` | Monitor for N seconds, returns **only frames where content changed** (pixel diff threshold). |
| `sassy_screen_diff` | Before/after comparison — takes frame, waits, takes another, returns both + a diff image highlighting changes. |

All three use grayscale + heavy JPEG compression to keep context cost minimal. A glance is ~2KB vs ~14KB for a full-color capture.

### Android (PhoneScreen module)

The phone isn't just a camera target — SassyMCP reads its UI accessibility tree:

| Tool | Purpose |
|------|---------|
| `sassy_phone_ui` | Reads **every visible UI element** — text, description, coordinates, clickable/focused/checked state. Structured data, not pixels. |
| `sassy_phone_state` | Foreground app, screen on/off, battery, WiFi, notification count. |
| `sassy_phone_glance` | Low-res grayscale phone screenshot via direct pipe (~4-8KB). |
| `sassy_phone_watch` | Monitors UI tree changes over duration. Returns snapshots only when elements change. |

## Phone Interaction

Full touch input via ADB — the AI can operate the phone:

| Tool | Purpose |
|------|---------|
| `sassy_phone_tap` | Tap screen coordinates |
| `sassy_phone_swipe` | Swipe between two points |
| `sassy_phone_type` | Type text into focused field |
| `sassy_phone_key` | Send key events (HOME, BACK, ENTER, VOLUME, etc.) |
| `sassy_phone_open` | Launch an app by package name |

### Sensitive Context Detection

All interaction tools (tap, swipe, type) automatically scan the UI tree before executing. If they detect **login screens, payment forms, account selectors, 2FA prompts, or permission dialogs**, the tool **refuses to execute** and returns what it sees instead. The AI then describes the screen to you and asks what to do. Pass `confirmed=True` after explicit user approval.

## Safe Delete (Delete Interception)

AI agents can hallucinate destructive commands. SassyMCP intercepts **all** delete-family commands across every shell and every tool entry point, then moves targets to a `_DELETE_/` staging folder instead of destroying them. Every interception is written to the audit log with the raw command, parsed targets, and move results.

**Coverage — every destructive path is gated:**

| Tool | Guard |
|------|-------|
| `sassy_shell` | Intercepts delete commands, stages targets to `_DELETE_/` |
| `sassy_session_send` / `sassy_session_start` | Same interceptor — persistent terminals can't bypass |
| `sassy_linux_exec` | Refuses destructive commands on the remote host |
| `sassy_adb_shell` | Refuses destructive commands on Android device (override with `allow_destructive=True`) |
| `sassy_safe_delete` | Explicit staging tool — moves symlinks as symlinks (no `resolve()` in the move path) |
| `sassy_write_file` (rewrite mode) | Snapshots existing file into `_DELETE_/` before overwriting |
| `sassy_edit_block` / `sassy_edit_multi` | Refuses protected paths, snapshots existing content to `_DELETE_/<name>.pre-edit.<ts><ext>` before applying |
| `sassy_copy` | Refuses existing destination (no silent overwrite), refuses protected src/dst |
| `sassy_move` | Refuses silent destination overwrite, refuses protected src/dst |
| `sassy_audit_clear` | Rotates the audit log instead of deleting it; requires `confirm='YES'` |

**Intercepted command keywords:** `rm`, `rmdir`, `unlink` (Unix/WSL), `del`, `erase`, `rd` (CMD), `Remove-Item`, `ri`, `rni` (PowerShell aliases), `sdelete` / `sdelete64` (Sysinternals).

**Also caught (beyond bare keywords):**
- Shell wrappers — `powershell -c "del foo"`, `cmd /c del foo`, `bash -c "rm foo"`, `wsl -- rm foo` (payload is recursively scanned)
- Base64 payloads — `powershell -EncodedCommand <base64>` is decoded (UTF-16-LE) and recursively scanned
- `.NET` calls — `[System.IO.File]::Delete(...)`, `[System.IO.Directory]::Delete(...)`
- `Clear-Content`, `Set-Content -Value ''` (literal empty only — normal `-Value "foo"` is allowed)
- `Out-File -Force`, `New-Item -Force` (overwrite-style)
- `copy /y`, `xcopy /y` — CMD silent-overwrite flags
- **`robocopy /MIR` and `robocopy /PURGE`** — mirror/purge modes delete destination files
- Truncate-by-redirect — `> file.txt`, `type foo > bar.txt`, `cmd; > file.txt` (append `>>` and stream `2>` / `&>` correctly ignored)
- `Move-Item foo $null`
- Assignment prefixes — `$null = ri foo` is correctly unwrapped

**Protected roots** (refused by every guarded tool, not just the interceptor): the SassyMCP source tree itself, `~/.sassymcp/` (audit + config), and any `_DELETE_/` staging folder (no staging recursion). Protection uses `resolve()` so path traversal (`..\`), symlinks, and Windows 8.3 short names all normalize correctly before the check.

| Scenario | Result |
|----------|--------|
| `rm -rf /` | **Hard-blocked** by the always-on blocklist — no move attempted |
| `rm important.txt` | Blocked, file moved to `./_DELETE_/important.txt` |
| `del /q *.log` | Blocked, all `.log` files moved to `./_DELETE_/` |
| `Remove-Item -Path C:\data\old` | Blocked, `old` moved to `C:\data\_DELETE_\old` |
| `cmd /c del foo` (wrapper) | Blocked — payload is unwrapped and intercepted |
| `gci *.tmp \| ri` (PS alias) | Blocked — `ri` alias is matched |
| `sassy_write_file("doc.txt", ..., "rewrite")` on existing file | Prior content snapshotted to `_DELETE_/doc.overwrite.<ts>.txt` first |
| `ls -la` | Executes normally — not a delete command |

Name collisions in `_DELETE_/` are handled automatically with counter suffixes (`file.txt`, `file_1.txt`, `file_2.txt`). On Windows, paths with backslashes (`C:\Users\foo\bar`) are preserved correctly by the parser — no `shlex` mangling.

### Pause / Resume

For complex flows where the user needs to take over:

| Tool | Purpose |
|------|---------|
| `sassy_phone_pause` | Blocks all interaction tools. Observation tools (ui, glance, watch) still work. |
| `sassy_phone_resume` | Unblocks interaction. AI picks up where it left off, informed by everything it observed during pause. |

**Workflow:**
1. AI operates phone autonomously for routine tasks
2. AI hits a login screen → sensitive context auto-blocks → AI tells the user
3. User says "hold on" → AI calls `sassy_phone_pause`
4. User logs in manually. AI watches via `sassy_phone_ui` / `sassy_phone_glance`
5. User says "done" → AI calls `sassy_phone_resume`
6. AI continues, now aware the user logged into a specific account

## Permission Engine & Control Panel

SassyMCP gates the shell and file tools through one policy engine
(`sassymcp.policy`) with four modes, set via `sassy_permission set_mode` or
the Control Panel:

| Mode | Behavior |
|------|----------|
| `strict` | Block destructive patterns everywhere (default) |
| `confirm` | Destructive patterns return a confirm token |
| `sandbox` | Relaxed gating *inside* the project roots; anything resolving *outside* the jail is refused — run an ungated model, confined to a folder |
| `bypass` | Allow everything except protected paths (explicit, audited) |

A Claude-style **allow / ask / deny rules layer** (tool-glob + path-glob +
command-regex; first match wins) overrides the mode default. The
catastrophic block-list (`format`, `mkfs`, …) and the protected-path
invariant (the SassyMCP source tree + `~/.sassymcp`) hold in **every** mode,
including bypass.

The **Control Panel** is a localhost web UI for all of the above — a live
event log, the settings/mode editor, and a classifier + rules editor. It
binds `127.0.0.1` only and needs the per-install token in
`~/.sassymcp/control_panel.token`. Start it with `sassy_panel start` (or set
`panel.enabled` / `SASSYMCP_PANEL=1` to launch it at boot), then run
`sassy_panel url`: the server prints a sign-in link on its own console. The
link is for one sign-in: the page takes the token from it, keeps it for that
browser tab and removes it from the address bar. The token itself stays valid
until you run `sassy_panel rotate`, so treat the link like a password and do
not bookmark or share it.

## Keeping your mouse and keyboard

By default the GUI tools use the desktop you are sitting at, so they move your
mouse and take your focus. An extra workspace does not change that: all
workspaces share one pointer and one keyboard. Two features avoid it.

**A separate browser** (Windows, macOS, Linux). The `sassy_browser_*` tools
control Chrome, Chromium, Brave or Edge directly and off-screen. Nothing on
your desktop moves. It keeps its own profile in `~/.sassymcp/browser`, so it
reaches only the accounts you sign in to there. `sassy_browser_signin` opens a
normal window for you to do that by hand. Enable the group with
`SASSYMCP_GROUPS=...,browser` or `SASSYMCP_LOAD_ALL=1`.

### Sassy Browser

The `sassy_sbrowser_*` tools are the opposite choice: they drive the
Sassy Browser you already have open, the
window you are looking at, with the accounts you are signed in to there. Use
them when the work needs your session or you want to watch it happen. Use
`sassy_browser_*` when it should stay out of your way and out of your accounts.

They talk to the browser's own MCP socket on this computer
(`127.0.0.1:9998`), read pages as text and controls, click, type, press keys,
scroll, take screenshots of the page, and list, open, close and switch tabs.
They are in the same `browser` tool group.

One-time setup:

1. Start Sassy Browser and finish its first-run setup.
2. In its MCP Control Center, leave "Let MCP clients connect to this browser" on.
3. Nothing to copy: SassyMCP reads the browser's token file itself
   (`mcp_token.txt` in the browser's config folder: `~/.config/SassyBrowser`
   on Linux, `~/Library/Application Support/SassyBrowser` on macOS,
   `%APPDATA%\SassyBrowser` on Windows). Both programs must run as the same
   user. The token is never shown to the model or written to a log.

`sassy_sbrowser_info` checks the link and says what to do when it fails.

What is not exposed, and why: running script in a page, opening local files,
cookies, the password vault, history search, extension changes and Foreman
changes. The browser guards the first six with a switch that only you can
turn on and that turns itself off at every restart, and a tool that works
only some of the time is worse than none. Reading the Foreman's status is
exposed; changing settings through it is not.

Limits to know about:

- Every tool acts on the tab in front. Only `sassy_sbrowser_tabs
  action=activate` brings another tab forward, and you will see it happen.
- `sassy_sbrowser_open` refuses private and non-web addresses unless
  `browser.allowPrivate` is set, but only that first address is checked. What
  the page then loads is up to Sassy Browser's own protections.
- The browser first proves that it holds the token, and the token is never sent.
  Versions of Sassy Browser from before that handshake are sent the token,
  only on this computer, and only until a newer one has been seen.
- The connection is refused unless the address is this computer. What is said
  over it is not encrypted, which is safe there and nowhere else.
- The byte format is checked against the browser's own Rust encoder, and the
  connection against a stand-in built on the browser's WebSocket library (see
  `tests/golden/sbwire/`). The tools were also run against a live Sassy
  Browser window on Linux; Windows and macOS have not been tried.

**A separate desktop** (Linux). GUI tools, and every app and command SassyMCP
starts, get a virtual screen with its own pointer, keyboard and clipboard.

```bash
sassymcp desktop enable    # then restart SassyMCP
sassymcp desktop view      # watch it; add --control to take over
sassymcp desktop disable
```

It needs TigerVNC (`apt install tigervnc-standalone-server tigervnc-viewer`)
or, without the viewer, Xvfb. A window manager such as openbox or xfwm4 is
used when installed. No network port is opened: the viewer connects through a
socket only your user can open. If the desktop cannot start, GUI tools refuse
instead of falling back to your screen. Each SassyMCP process gets its own.

This prevents interference. It is not a sandbox: SassyMCP still runs as you
and can reach your files. An app that allows one instance per profile, such as
Firefox, needs a second profile there while it is open on your own desktop.

| Setting | Default | Meaning |
|---------|---------|---------|
| `desktop.mode` | `shared` | `shared` or `isolated` |
| `desktop.backend` | `auto` | `xvnc`, `xvfb`, or `xephyr` for a window on your desktop |
| `desktop.size` | `1600x900` | Screen size |
| `desktop.wm` | `auto` | Window manager, or `none` |
| `browser.path` | detect | Browser executable |
| `browser.profile` | `default` | Profile name; two processes cannot share one |
| `browser.allowPrivate` | `false` | Allow localhost and LAN pages |
| `browser.idleMinutes` | `15` | Close when unused; `0` never |
| `sbrowser.host` | `127.0.0.1` | Where Sassy Browser listens |
| `sbrowser.port` | `9998` | Its MCP port. At the default, the port the browser wrote down is used |
| `sbrowser.tokenFile` | detect | Path of the browser's `mcp_token.txt` |
| `sbrowser.allowRemote` | `false` | Allow an address that is not this computer. The token is not sent, but everything else crosses the network unencrypted |

The four `sbrowser.*` settings cannot be changed with `sassy_set_config`: a
session that could repoint them could connect you to another listener.
Change them in `config.json`.

## Tool profiles

Tool profiles gate which tools an MCP session can see (`tools/list`) and
call (`tools/call`) — a per-session, human-controlled subset of the
catalog, managed from the Control Panel (a **Profiles** tab, backed by
`GET`/`POST /api/profile`). There is deliberately **no MCP tool** that can
switch or widen the profile, so a session can never escalate itself out of
a restrictive profile; fan-out through `sassy_batch` respects the same
gate.

| Profile | Tool groups |
|---------|-------------|
| `full` | All 18 groups (default on every start) |
| `developer` | meta, core, infrastructure, utility, github_quick, github_full, v020, browser, memory, persona, setup, updater |
| `forensics` | meta, core, infrastructure, forensics, utility, system, memory |
| `devices` | meta, core, infrastructure, android, iphone, utility, memory |
| `sysadmin` | meta, core, infrastructure, system, linux, utility, memory, updater |
| `readonly` | Every tool whose curated MCP annotation is `readOnlyHint=true` — computed per-tool, not from groups |
| `custom` | An explicit group set you tick in the dashboard |

Rules worth knowing:

- **Session-scoped, never persisted.** A restart always comes back up on
  `full`. Profiles are a runtime seatbelt, not access control — the panel
  token is the trust boundary.
- **`meta` stays on.** Its introspection tools (`sassy_tool_groups`,
  `sassy_self_check`, …) are the session's only window into what it can
  see; hiding them would strand the session with no way to inspect the
  gate.
- **Widening needs `confirm='YES'`.** Any switch that would expose a
  currently-hidden tool is an audited escalation and requires explicit
  confirmation (the panel UI sends it for you, mirroring the bypass-mode
  convention). Narrowing never does.
- A tool hidden from `tools/list` is also uncallable via `tools/call` — a
  client cannot call what it cannot see.

## Guided Setup

On first launch (no `~/.sassymcp/persona.md`), the wizard tools are prominently available and the AI is given an onboarding playbook via the registered hook. The flow is conversational — the AI asks, you answer, it calls the tools.

### Onboarding procedure (recommended order)

Each step is independent and skippable. Just tell the AI "set up SassyMCP" or "let's get started" and it'll walk this:

| # | Step | Tool | What happens |
|---|------|------|--------------|
| 0 | **License** *(optional)* | `sassy_setup_license action="status"` then `action="activate" key=...` | Reports supporter tier. All tools are unlocked regardless — a key just registers your seat and supporter status. |
| 1 | **Persona** | `sassy_setup_wizard` | Asks the questionnaire below, generates `~/.sassymcp/persona.md`, hot-reloads the persona module. |
| 2 | **GitHub** | `sassy_setup_github action="check"` → `action="open_browser"` → `action="save_token" token=...` | Validates an existing `GITHUB_TOKEN`, or opens [github.com/settings/tokens](https://github.com/settings/tokens?type=beta), walks you through scope selection, then saves and re-validates. |
| 3 | **SSH / Linux** | `sassy_setup_ssh action="check"` → `action="save" host=... user=... password=...` → `action="test"` | Locates `plink`, stores creds in process env, runs an `echo` round-trip to verify. |
| 4 | **Optional tools** | `sassy_setup_check_tools` | Scans for `nmap`, `tesseract`, `adb`, `scrcpy`, `plink`, Chrome; reports install URLs for what's missing. |
| ✓ | **Status check** | `sassy_setup_status` | Shows what's configured, what's still missing, and the action_required hint. Run this any time. |
| ⚙️ | **Auth tokens** | `sassy_setup_generate_token client_id="claude-desktop"` | Generates a 32-byte URL-safe token for HTTP/tunnel mode and writes `~/.sassymcp/tokens.json`. Default scopes are `read,write`, which cannot run shell commands; add `scopes="read,write,admin"` for that. |

Skip any step with `action="skip"` (where supported) — config records the skip so the AI doesn't re-prompt.

#### Token scopes

Over HTTP, each token can do only what its scopes allow. stdio is the local
user and is not restricted.

| Scope | Allows |
|---|---|
| `read` | Tools that only look (files, screen, processes, logs). Any valid token can call these. |
| `write` | Tools that change things: files, desktop and browser input, GitHub, devices. |
| `admin` | Shell and sessions (`sassy_shell`, `sassy_session_*`, `sassy_linux_exec`, `sassy_launch_exe`), process kill, updates, registry and environment writes, and SassyMCP's own settings, permissions and tokens. |

`sassymcp generate-token` (the command line) makes a token with all three.
`sassy_setup_generate_token` (the tool) defaults to `read,write`. If a call is
refused for a missing scope, the message names the scope and the command to
run. For a client that signs in through OAuth, tick "Give full access" on the
approval page to let it use shell. The env token `SASSYMCP_AUTH_TOKEN` and `tokens.json` entries with no
`scopes` field have full access. `"auth.enforceScopes": false` in
`config.json` switches the check off. Details: [SECURITY.md](SECURITY.md#token-scopes).

### The persona questionnaire

`sassy_setup_wizard` accepts these fields. All optional — defaults shown.

| Field | Values / format | Default |
|---|---|---|
| `role` | `developer` \| `sysadmin` \| `security` \| `devops` \| `data` \| `designer` \| `manager` \| `other` | `developer` |
| `expertise_level` | `junior` \| `mid` \| `senior` \| `principal` \| `staff` | `senior` |
| `specializations` | Comma-separated areas — e.g. `"web security, cloud infra, mobile"` | empty |
| `languages` | Comma-separated — e.g. `"Python, Rust, TypeScript, Go"` | empty |
| `frameworks` | Comma-separated — e.g. `"React, FastAPI, Cloudflare Workers"` | empty |
| `systems` | Newline-separated `hostname — OS — role` entries | empty |
| `projects` | Newline-separated `name — status — description` entries | empty |
| `communication_style` | `terse` (code only) \| `balanced` (brief explanations) \| `verbose` (detailed rationale) | `terse` |
| `security_posture` | `standard` (OWASP) \| `hardened` (+ CSP/HSTS/rate-limit) \| `paranoid` (+ air-gap, cert pinning, zero trust) | `standard` |
| `mcp_clients` | Which AI tools connect — e.g. `"Claude Desktop, Cursor, Grok Desktop"` | empty |
| `notes` | Free-form text — anything else the AI should know about how you work | empty |

Output goes to `~/.sassymcp/persona.md` (the persona module reads it on every session) and the run is recorded in `~/.sassymcp/config.json` (`setup_complete`, `setup_timestamp`, `setup_version`). Re-run `sassy_setup_wizard` any time to regenerate — the persona module hot-reloads with the new profile.

### Triggering the flow from your client

The onboarding hook fires on phrases like `"setup"`, `"first time"`, `"get started"`, `"onboard"`, `"new user"`, `"set up sassymcp"`. Anything close to those will pull the playbook into the AI's context. If you want to drive it manually, just call `sassy_setup_status` first to see where you are, then walk the table above.

## Smart Loading

By default, SassyMCP only loads frequently-used tool groups. This keeps tool definitions under 5% of your context window.

```bash
# Default: loads core, github_quick, persona, meta, utility, setup, infrastructure
uv run sassymcp

# Load everything (~22K tokens of context)
SASSYMCP_LOAD_ALL=1 uv run sassymcp

# Load specific groups
SASSYMCP_GROUPS=core,github_quick,android,v020 uv run sassymcp
```

### Available Groups

| Group | Modules | Default |
|-------|---------|---------|
| `core` | fileops, shell, ui_automation, editor, audit, session | Yes |
| `meta` | meta | Yes |
| `infrastructure` | observability, state_manager, runtime_config | Yes |
| `github_quick` | github_quick (6 lean tools) | Yes |
| `persona` | persona | Yes |
| `utility` | utility | Yes |
| `setup` | setup_wizard, tools_manager | Yes |
| `memory` | memory | Yes |
| `updater` | updater | Yes |
| `combos` | combos (4 tools) | No |
| `prompts` | prompts (slash-menu shortcuts) | Yes |
| `github_full` | github_ops (80 tools) | No |
| `android` | adb, phone_screen | No |
| `system` | network_audit, process_manager, security_audit, registry, bluetooth, eventlog, clipboard | No |
| `v020` | vision, app_launcher, web_inspector, crosslink | No |
| `browser` | browser | No |
| `linux` | linux | No |

## Install

Pick whichever entry point matches how you already work. All four converge on the same shared brain at `~/.sassymcp/` — your persona, memory, license, and audit log are visible to every connected MCP client.

### One-click via DXT (Claude Desktop)

Download `sassymcp.dxt` from the [latest release](https://github.com/sassyconsultingllc/SassyMCP/releases/latest), double-click — Claude Desktop installs it. On first launch, sassymcp auto-detects every other MCP client on your machine (Cursor, VS Code Copilot, Windsurf, Continue, Cline, Zed, Grok Desktop) and patches each one's config so they all see SassyMCP without you editing any JSON.

### VS Code extension

Install the VS Code extension from the `.vsix` attached to the [latest release](https://github.com/sassyconsultingllc/SassyMCP/releases/latest) until the Visual Studio Marketplace listing is live. The extension locates `sassymcp.exe` (PATH or the `sassymcp.exePath` setting), runs the same auto-config CLI, and adds a status bar item showing supporter-tier label and brain health. Command palette: Open Sassy Brain Cockpit, Run Setup Wizard, Reinstall Client Configs, Open Audit Log, Open `_DELETE_` Folder, Show Brain Status.

### Manual auto-config CLI

If you have `sassymcp.exe` already (from a GitHub release or pip install) and want to register it with every MCP client without per-client JSON editing:

```
sassymcp-install
```

That detects Claude Desktop, VS Code Copilot, Cursor, Windsurf, Continue, Cline, Zed, and Grok Desktop and patches each one's config atomically. Re-running is a noop. Take a look first with `sassymcp-install --dry-run`. Remove with `sassymcp-install --uninstall`. The CLI takes a timestamped backup of any existing config before its first edit.

### Portable bundle

The portable zip (`sassymcp-v*-portable.zip` with bundled `adb`, `nmap`, `plink`, `scrcpy`, `tesseract`, `cloudflared`, and the `start-*.bat` launchers) is **no longer published** — the release pipeline does not build it. Use the standalone executable below (and install any helper tools you need on PATH), or `pip install sassymcp` for the full Python install.

### Standalone executable (no tools bundled)

If you don't need the bundled `nmap` / `adb` / `cloudflared` (or you have them on PATH already), grab just `sassymcp.exe` (~35 MB) from the [latest release](https://github.com/sassyconsultingllc/SassyMCP/releases/latest). Drop it anywhere and point your MCP client at it.

**First-run wizard:** Double-click `sassymcp.exe` (or run it from a terminal with no flags) on a fresh machine and you'll get an interactive menu — auto-detect AI agents and register SassyMCP, activate a LemonSqueezy license key, generate / list bearer tokens, or start the HTTP server. Run `sassymcp.exe setup` anytime to re-open the menu. Once a persona is configured, bare invocation falls back to starting the HTTP server (the v1.5 behavior) so existing setups are unchanged.

### Linux (pip only)

CI publishes no Linux binary. On Linux/BSD, install the wheel: `pipx install sassymcp` (or `pip install --user sassymcp`). (The standalone executable is Windows-only; macOS ships a universal2 binary — see `sassymcp-macos` on the release page.) `./build.sh` builds a native binary on any of them.

POSIX launchers mirror the `.bat` files and are plain `/bin/sh`, so they run on Debian/Kali/Ubuntu, Fedora/RHEL, Arch, openSUSE, Alpine, the BSDs and macOS:

| Script | Purpose |
|---|---|
| `./start-local.sh` | stdio mode (point your MCP client here) |
| `./start-lan.sh` | HTTP on localhost or LAN; prompts, or set `BIND_ADDR` / `PORT` / `SASSYMCP_AUTH_TOKEN` |
| `./start-supervised.sh` | HTTP under `sassymcp supervise` (auto-restart) |
| `./start-tunnel.sh [NAME]` | HTTP bridge + `cloudflared tunnel run` |
| `./autostart-bridge.sh install` | start at login: systemd user unit (Linux), LaunchAgent (macOS), or an `@reboot` crontab line elsewhere |
| `./deploy.sh` | package `dist/sassymcp` + launchers into `deploy-posix/` |

Each launcher finds SassyMCP in this order: `./sassymcp`, `dist/sassymcp`, `.venv/bin/python -m sassymcp.server`, `sassymcp` on PATH, then `python3 -m sassymcp.server`.

### MSI installer (manual builds only)

No MSI is published by CI — `build-msi.ps1` exists for manual MSI builds (WiX 3.x) from a staged `sassymcp.exe`, and `installer.wxs` is a manual-build reference template, not a maintained installer.

### Activating a license key

There is no separate "licensed download" and nothing to unlock — everyone runs
the same fully-unlocked binary from the
[GitHub releases](https://github.com/sassyconsultingllc/SassyMCP/releases/latest).
No key is needed for any use. If you buy an optional supporter license at
**[sassyconsultingllc.com/store](https://sassyconsultingllc.com/store)**,
activate it to register your seat and show the supporter badge:

```powershell
# from your AI agent:
sassy_setup_license action=activate key=XXXXXXXX-XXXX-XXXX-XXXX-XXXXXXXXXXXX
# or from a terminal — interactive menu, choose "Activate license":
sassymcp.exe setup
```

The license registers this machine as a LemonSqueezy instance (seat);
`sassy_setup_license action=deactivate` frees the seat to move to another machine.

### From source

```bash
git clone https://github.com/sassyconsultingllc/SassyMCP.git
cd SassyMCP
uv sync

# Optional dependencies:
uv pip install pytesseract playwright
playwright install chromium
```

### Cloudflare Tunnel (remote access)

Want to drive SassyMCP from a remote MCP client (Claude Web, another machine)? Install `cloudflared`, then use the `start-tunnel.bat` launcher from this repo (`deploy/start-tunnel.bat` or the copy next to a standalone `sassymcp.exe`). Full step-by-step is in [**docs/TUNNEL.md**](docs/TUNNEL.md); the short version:

```powershell
winget install Cloudflare.cloudflared          # one-time
cloudflared tunnel login                       # authenticate against your CF account
cloudflared tunnel create sassymcp             # create a named tunnel
cloudflared tunnel route dns sassymcp mcp.<your-domain>.tld
# Write ~/.cloudflared/config.yml with the ingress block (see TUNNEL.md)

[Environment]::SetEnvironmentVariable("SASSYMCP_AUTH_TOKEN", "<your token>", "User")
[Environment]::SetEnvironmentVariable(
    "SASSYMCP_ALLOWED_HOSTS",
    "mcp.<your-domain>.tld,localhost,127.0.0.1", "User")

cd D:\Tools\SassyMCP                           # wherever you extracted
.\start-tunnel.bat sassymcp                    # tunnel name as arg, or set SASSYMCP_TUNNEL_NAME
```

`start-tunnel.bat` launches the HTTP bridge on `127.0.0.1:21001` and runs `cloudflared tunnel run <name>` in the foreground. Nothing in the script is vendor-specific — you supply the tunnel name and the hostname. Clients send `Authorization: Bearer <SASSYMCP_AUTH_TOKEN>` against `https://mcp.<your-domain>.tld/mcp`.

For hosted-Claude clients that require OAuth 2.1 DCR/PKCE instead of a static bearer, deploy the optional Worker under `sassymcp-oauth/` — copy `wrangler.toml.example` to `wrangler.toml`, fill in your hostname and KV id, and `wrangler deploy`. See `docs/TUNNEL.md` for the full OAuth section.

## MCP Client Config

SassyMCP speaks standard MCP. Anything that connects works — **no client-side modifications required**. Ready-to-edit templates live under `deploy/*_config.template.json` in this repo. Pick the row for your client, copy the template, replace `REPLACE_WITH_PATH` with the absolute path to `sassymcp.exe`, and save it where the client expects.

| Client | Transport | Config file location | Template |
|--------|-----------|----------------------|----------|
| **Claude Desktop** | stdio | `%APPDATA%\Claude\claude_desktop_config.json` (Win) / `~/Library/Application Support/Claude/claude_desktop_config.json` (mac) | `claude_desktop_config.template.json` |
| **Cursor** | stdio | `~/.cursor/mcp.json` (global) or `<project>/.cursor/mcp.json` (per-project) | `cursor_mcp_config.template.json` |
| **Windsurf** | stdio | `~/.codeium/windsurf/mcp_config.json` | `windsurf_mcp_config.template.json` |
| **Cline (VS Code)** | stdio | VS Code settings → `cline.mcpServers` (same `mcpServers` shape) | use `claude_desktop_config.template.json` |
| **Continue.dev** | stdio | `~/.continue/config.json` (merge under `experimental.modelContextProtocolServers`) | `continue_mcp_config.template.json` |
| **Grok Desktop** | HTTP | Grok Desktop MCP settings | `grok_desktop_config.template.json` |
| **Any other MCP client** | stdio or HTTP | client's MCP config | use the closest template; the `mcpServers` shape is conventional |

### Standard `mcpServers` shape (Claude Desktop, Cursor, Windsurf, Cline)

Using the exe:
```json
{
  "mcpServers": {
    "sassymcp": {
      "command": "C:\\path\\to\\sassymcp.exe",
      "env": {
        "SASSYMCP_LOAD_ALL": "1",
        "GITHUB_TOKEN": "ghp_your_token_here"
      }
    }
  }
}
```

From source:
```json
{
  "mcpServers": {
    "sassymcp": {
      "command": "uv",
      "args": ["--directory", "C:\\path\\to\\SassyMCP", "run", "sassymcp"],
      "env": {
        "SASSYMCP_LOAD_ALL": "1",
        "GITHUB_TOKEN": "ghp_your_token_here"
      }
    }
  }
}
```

### Continue.dev shape (different schema)

```json
{
  "experimental": {
    "modelContextProtocolServers": [
      {
        "transport": {
          "type": "stdio",
          "command": "C:\\path\\to\\sassymcp.exe"
        }
      }
    ]
  }
}
```

### HTTP / Grok Desktop / custom HTTP clients

Run the server in HTTP mode (`sassymcp.exe --http`, default `127.0.0.1:21001`) and point your client at `http://127.0.0.1:21001/mcp/`. Set `SASSYMCP_AUTH_TOKEN` if the bind is non-loopback.

```json
{
  "mcpServers": {
    "sassymcp": {
      "url": "http://127.0.0.1:21001/mcp/"
    }
  }
}
```

### What's actually Claude-flavored (cosmetic only)

A few docstrings and the legacy `.claude/skills/sassymcp-update.md` slash-command target Claude Code specifically. Other clients ignore them and use `sassy_update_*` tools directly. No tool, transport, or auth path requires Claude — the server doesn't know which LLM is on the other end.

## Transport Modes

| Mode | Command | Use Case |
|------|---------|----------|
| Stdio | `sassymcp.exe` | Claude Desktop, Cursor (direct pipe) |
| HTTP | `sassymcp.exe --http` | Grok Desktop, Windsurf (localhost:21001) |
| HTTP LAN | `sassymcp.exe --http --host 0.0.0.0` | Multi-device (requires auth token) |
| HTTPS | `sassymcp.exe --http --ssl` | Encrypted (auto-generates self-signed cert) |
| SSE | `sassymcp.exe --http --sse` | Legacy transport |

## Running Multiple Instances (Dual Session)

Two SassyMCP processes on the same machine — for example, a **local stdio** instance for Claude Desktop and a **remote HTTPS** instance behind a Cloudflare Tunnel for Claude Web — can clobber each other's state if they share `~/.sassymcp/`. The fix is one env var per instance.

### Conflicts to resolve per-instance

| Resource | Default | How to give each instance its own |
|----------|---------|------------------------------------|
| HTTP port | `21001` | `--port 21002` (HTTP-mode instances only) |
| Crosslink HTTP port | `9377` | `sassy_crosslink_register port=9378` |
| Auth token | env `SASSYMCP_AUTH_TOKEN` | Set per-process in launcher's env |
| Per-user state dir | `~/.sassymcp` | **`SASSYMCP_HOME=/path/to/dir`** ← the new env var (v1.3.4+) |
| SSL cert/key | `$SASSYMCP_HOME/server.{crt,key}` | Auto-isolated when `SASSYMCP_HOME` is set; or `--ssl-cert` / `--ssl-key` |

### Example: local stdio + remote tunnel side-by-side

**Instance A — local stdio for Claude Desktop** (claude_desktop_config.json):

```json
{
  "mcpServers": {
    "sassymcp-local": {
      "command": "C:\\Tools\\SassyMCP\\sassymcp.exe",
      "env": {
        "SASSYMCP_LOAD_ALL": "1",
        "SASSYMCP_HOME": "C:\\Users\\<you>\\.sassymcp-local"
      }
    }
  }
}
```

**Instance B — remote HTTPS via Cloudflare Tunnel** (`start-tunnel.bat` + a wrapper that sets the env):

```batch
set SASSYMCP_HOME=C:\Users\<you>\.sassymcp-remote
set SASSYMCP_AUTH_TOKEN=<token-for-remote>
set PORT=21002
"%~dp0sassymcp.exe" --http --host 127.0.0.1 --port %PORT%
```

Then `cloudflared tunnel run <name>` forwards `https://<your-tunnel>/mcp` to `127.0.0.1:21002`.

### What's isolated when SASSYMCP_HOME differs

Each instance gets its own:

- `persona.md` — different profiles per session
- `config.json` — different runtime config (allowed dirs, blocked commands, etc.)
- `tokens.json` — different auth tokens, each with its own scopes (`read`, `write`, `admin`)
- `license.json` — separate license activation
- `audit.log` / `audit.jsonl` — no interleaved writes
- `crosslink.db` — separate cross-session message queues
- `memory.db` — separate persistent memories
- `tool_state.db` / `tool_usage.json` — separate per-tool state and usage analytics
- `server.crt` / `server.key` — separate self-signed certs
- The `_security` protected-paths check honors `SASSYMCP_HOME` too — neither instance can `sassy_safe_delete` into the other's home

### What's still shared between instances

- The repo source tree (always protected from delete/overwrite by `_security`)
- `%LOCALAPPDATA%\SassyMCP\updates\` — the updater download stage (harmless; tagged by version under it)
- The bundled tools in the portable zip (`adb`, `nmap`, `cloudflared`, etc.) — read-only from both instances

### Putting it in the OS (so both start at boot)

The legacy `personal/autostart-bridge.bat` + `personal/register-autostart.ps1` template is gitignored — copy it, tweak the paths and the `SASSYMCP_HOME` for each instance, then `Register-ScheduledTask` once per instance.

## Environment Variables

| Variable | Purpose |
|----------|---------|
| `SASSYMCP_LOAD_ALL=1` | Load every tool group |
| `SASSYMCP_GROUPS=core,android` | Load specific groups |
| `SASSYMCP_AUTH_TOKEN=xxx` | Bearer token for HTTP auth |
| `SASSYMCP_DESKTOP=isolated` | Give GUI tools their own desktop (Linux); overrides `desktop.mode` |
| `SASSYMCP_DEV=1` | Enable live reload (dev mode) |
| `SASSYMCP_NO_UPDATE_CHECK=1` | Disable the startup update check (no GitHub API call) |
| `SASSYMCP_HOME=/path/to/dir` | Override the per-user state dir (default `~/.sassymcp`). Required when running multiple instances on one machine. |
| `SASSYMCP_REPO=/path/to/repo` | Override the auto-detected repo root in `tools/mercury_audit_sassymcp.py` (dev tool only) |
| `GITHUB_TOKEN=xxx` | GitHub API access |
| `SSH_HOST=xxx` | Remote Linux hostname/IP |
| `SSH_USER=xxx` | Remote Linux username |
| `SSH_PASS=xxx` | Remote Linux password |

## External Tools

All bundled in the [beta zip package](https://github.com/sassyconsultingllc/SassyMCP/releases). Install separately only if using the standalone exe.

| Tool | Used By | Bundled | Install (if needed) |
|------|---------|---------|---------------------|
| ADB | All `sassy_adb_*` + `sassy_phone_*` tools | Yes | [Android Platform Tools](https://developer.android.com/tools/releases/platform-tools) |
| nmap | `sassy_port_scan` | Yes | [nmap.org](https://nmap.org/download.html) |
| plink | `sassy_linux_exec` | Yes | [PuTTY](https://www.chiark.greenend.org.uk/~sgtatham/putty/latest.html) |
| scrcpy | `sassy_scrcpy_*` tools | Yes | [scrcpy releases](https://github.com/Genymobile/scrcpy/releases) |
| Tesseract | `sassy_screen_ocr`, `sassy_find_text_on_screen` | Yes | [tesseract-ocr](https://github.com/tesseract-ocr/tesseract) |
| Chrome | `sassy_url_screenshot` | No | [google.com/chrome](https://www.google.com/chrome/) |

Run `sassy_setup_check_tools` to verify all tools are detected.

## Requirements

- Windows 10/11, macOS 12+, or Linux — one source, routed at the head
  (`sassymcp._platform`) to the right command per host. See
  [Cross-platform](#cross-platform) below.
- Python 3.11+ (only if running from source; the standalone binary is
  self-contained — built per OS, since PyInstaller can't cross-compile)

## Cross-platform

The same SassyMCP source runs on Windows, macOS, and Linux. The host OS is
resolved once at import; every tool then routes to the host-appropriate
command — shells (PowerShell / zsh|bash), clipboard (Get-Clipboard / pbpaste),
event log (Get-WinEvent / `log show` / journald), firewall (netsh /
socketfilterfw / ufw, firewalld, nftables, iptables, pf), Wi-Fi, Bluetooth,
window control (pywinauto / AppleScript System Events / wmctrl or xdotool),
SSH (plink / native ssh), package installs, and more.

On Linux and BSD, SassyMCP finds the native package manager (apt, dnf, yum,
pacman, zypper, apk, xbps, emerge, pkg, pkg_add, pkgin, or Homebrew) and uses
that distro's package names. When it isn't running as root it calls
`sudo -n`, so a password prompt fails at once with a hint instead of
hanging. When a tool is missing on a minimal install, SassyMCP uses
another one: `ss` or `ip neigh` for net-tools, `dig`/`host`/`getent` for
`nslookup`, `tracepath` for `traceroute`, and syslog files when there is no
journald. The clipboard uses wl-clipboard on Wayland and xclip/xsel on X11.
If `pwsh` is installed, `shell="powershell"` runs PowerShell 7 on Linux and macOS.

- **Linux window control** works on X11 and on apps running under XWayland
  (install `wmctrl` or `xdotool`, plus `xrandr`). Native Wayland compositors
  don't let one app control another app's windows, so those tools give a
  clear error there.

- **Build:** `build.bat` (Windows) or `build.sh` (macOS/Linux). Build each
  binary on its own OS.
- **macOS permissions:** window-control and screenshot tools need
  Accessibility and Screen Recording permission for the app running SassyMCP
  (System Settings → Privacy & Security).
- A handful of concepts are Windows-only by nature (raw Registry
  read/write/export); those report a clear message and point to the native
  equivalent (`defaults`, launchd). Forensic persistence
  (`sassy_autorun_entries`) IS cross-platform (Run keys / LaunchAgents /
  systemd+cron).

## License

Licensed under the [Apache License, Version 2.0](LICENSE). See [NOTICE](NOTICE) and [LICENSING.md](LICENSING.md).

Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
