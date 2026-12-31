# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""SassyMCP Setup Wizard — First-run questionnaire that generates persona.md.

On first launch (no ~/.sassymcp/persona.md), the wizard tool is prominently
available. The AI calls sassy_setup_wizard with answers to generate a
tailored persona file. Subsequent sessions use the generated persona
automatically via the persona module.

For monetization: this is the onboarding flow. Every new user gets a
personalized experience from their first session.
"""

import asyncio
import json
import logging
import os
import secrets
import time
from typing import Any

from sassymcp import _platform
from sassymcp._atomic import atomic_write_json, atomic_write_text

logger = logging.getLogger("sassymcp.setup")

# Secrets saved through the wizard for this session. Deliberately NOT put in
# os.environ: an environment variable is inherited by every process the
# server spawns. The environment is only read, for values the user exported.
_SESSION_SECRETS: dict[str, str] = {}


def get_secret(name: str) -> str:
    """A wizard-saved secret, else the same-named environment variable."""
    return _SESSION_SECRETS.get(name) or os.environ.get(name, "")


def _save_ssh_password(password: str) -> None:
    _SESSION_SECRETS["SSH_PASS"] = password
    # modules/linux.py reads the password through its _env_ssh_pass() hook
    # on every call; point that hook at the holder so sassy_linux_exec keeps
    # working without the password ever entering the process environment.
    try:
        from sassymcp.modules import linux as _linux
        _linux._env_ssh_pass = lambda: get_secret("SSH_PASS")
    except Exception as e:  # linux module optional / not loadable here
        logger.debug(f"could not route SSH password to linux module: {e}")


def _ssh_test_command(
    client: str, *, windows: bool, host: str = "", user: str = "",
    key: str = "", session: str = "", password: str = "",
    sshpass: str | None = None,
) -> dict[str, Any]:
    """Build the connection-test command for the platform's ssh client.

    Returns {"argv", "stdin", "env"} or {"error"}. plink and OpenSSH share
    no flags: `-ssh -batch -load` are plink-only and make OpenSSH exit with
    a usage error, so each client gets its own argv.
    """
    probe = ["echo", "SassyMCP_SSH_OK"]
    if windows:
        argv = [client, "-ssh", "-batch"]
        stdin = None
        if session:
            argv += ["-load", session]
            if host and user:
                argv.append(f"{user}@{host}")
            elif host:
                argv.append(host)
        else:
            if key:
                argv += ["-i", key]
            elif password:
                # via stdin so it isn't visible in the process list
                stdin = (password + "\n").encode("utf-8")
            argv.append(f"{user}@{host}")
        return {"argv": argv + probe, "stdin": stdin, "env": None}

    # POSIX OpenSSH. SSH_SESSION is a ~/.ssh/config Host alias (as in linux.py).
    target = session if (session and not host) else (f"{user}@{host}" if user else host)
    prefix = [client]
    if key:
        prefix += ["-i", key]
    if password and not key and not session:
        if not sshpass:
            return {"error": ("SSH_PASS is set but `sshpass` is not installed. Install it "
                              "or switch to key auth (key=<path>).")}
        # SSHPASS goes to this one child only, never into our own environment.
        return {"argv": [sshpass, "-e", *prefix, "-o", "ConnectTimeout=5", "--", target, *probe],
                "stdin": None, "env": {**os.environ, "SSHPASS": password}}
    return {"argv": [*prefix, "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
                     "--", target, *probe],
            "stdin": None, "env": None}



def _register_hooks():
    from sassymcp.modules._hooks import register_hook

    register_hook(
        name="onboarding",
        module="setup_wizard",
        description="New user onboarding — guided setup flow for first-time users",
        triggers=["setup", "first time", "configure", "get started", "onboard", "new user",
                  "initial setup", "set up sassymcp"],
        instructions="""
## Onboarding Playbook

Guide new users through setup in THIS order. Each step can be skipped.

### Step 0: License (sassy_setup_license)
1. action="status" — check current tier
2. If free: mention upgrade at sassyconsultingllc.com/store (one-time perpetual license)
3. If they have a key: action="activate" with their key
4. Don't push — just inform what Pro unlocks and move on

### Step 1: Persona (sassy_setup_wizard)
Ask about: role, expertise level, languages, frameworks, communication style.
Also ask two device questions:
- "Do you have an Android phone you want to control?" → has_android=True
- "Do you have a Linux server or WSL you work with?" → has_linux=True
Keep it conversational — don't dump all parameters at once.

### Step 2: Tools (sassy_setup_tools)
Run action="check" first. ALWAYS install tesseract if missing — it is required
for OCR/vision regardless of other choices:
  sassy_setup_tools(action="install_required")
If has_android is True: also install adb and scrcpy.
If has_linux is True: also install plink.
Present install results clearly.

### Step 3: GitHub (sassy_setup_github)
1. action="check" — is a token already set?
2. If not: action="open_browser" — opens the token creation page
3. Walk them through scope selection (Contents, Issues, PRs, Metadata)
4. action="save_token" with their token — validates and saves
5. If they don't use GitHub: action="skip"

### Step 4: SSH / Linux (sassy_setup_ssh)
Only if has_linux is True (or user expressed interest).
1. action="check" — plink installed? Credentials set?
2. If they have a Linux server: collect host, user, password
3. action="save" then action="test" to verify
4. If no Linux: action="skip"

### Tone:
- First-time users: patient, explain what each thing does
- Returning users: fast, just confirm what changed
- Call sassy_setup_status to check what already configured
""",
    )

try:
    _register_hooks()
except Exception:
    pass

from sassymcp._paths import (
    CONFIG_FILE as _CONFIG_FILE,
)
from sassymcp._paths import (
    HOME as _SASSYMCP_DIR,
)
from sassymcp._paths import (
    PERSONA_FILE as _PERSONA_FILE,
)
from sassymcp._paths import (
    TOKENS_FILE as _TOKENS_FILE,
)


def _is_setup_complete() -> bool:
    """Check if initial setup has been completed."""
    return _PERSONA_FILE.exists() and _PERSONA_FILE.stat().st_size > 50


def _load_config() -> dict:
    """Load persistent config."""
    try:
        if _CONFIG_FILE.exists():
            return json.loads(_CONFIG_FILE.read_text())
    except Exception:
        pass
    return {}


def _save_config(config: dict):
    """Save persistent config."""
    atomic_write_json(_CONFIG_FILE, config)


def _generate_persona_md(answers: dict) -> str:
    """Generate persona.md content from questionnaire answers."""
    sections = []

    sections.append("# SassyMCP User Profile")
    sections.append(f"*Generated: {time.strftime('%Y-%m-%d %H:%M')}*\n")

    # Role & Expertise
    role = answers.get("role", "developer")
    expertise = answers.get("expertise_level", "senior")
    specializations = answers.get("specializations", "")
    sections.append("## Role & Expertise")
    sections.append(f"- **Role**: {role}")
    sections.append(f"- **Level**: {expertise}")
    if specializations:
        sections.append(f"- **Specializations**: {specializations}")
    sections.append("")

    # Languages & Frameworks
    languages = answers.get("languages", "")
    frameworks = answers.get("frameworks", "")
    if languages or frameworks:
        sections.append("## Tech Stack")
        if languages:
            sections.append(f"- **Languages**: {languages}")
        if frameworks:
            sections.append(f"- **Frameworks/Tools**: {frameworks}")
        sections.append("")

    # Systems
    systems = answers.get("systems", "")
    if systems:
        sections.append("## Systems Managed")
        for line in systems.split("\n"):
            line = line.strip()
            if line:
                sections.append(f"- {line}")
        sections.append("")

    # Projects
    projects = answers.get("projects", "")
    if projects:
        sections.append("## Active Projects")
        for line in projects.split("\n"):
            line = line.strip()
            if line:
                sections.append(f"- {line}")
        sections.append("")

    # Communication Style
    style = answers.get("communication_style", "terse")
    sections.append("## Communication Preferences")
    style_map = {
        "terse": "Minimal output. Code and results only. No explanations unless asked.",
        "balanced": "Brief explanations with code. State what changed and why.",
        "verbose": "Detailed explanations, rationale, and alternatives discussed.",
    }
    sections.append(f"- **Style**: {style} — {style_map.get(style, style)}")
    sections.append("")

    # Security Posture
    security = answers.get("security_posture", "standard")
    sections.append("## Security Posture")
    security_map = {
        "standard": "OWASP defaults. Validate inputs, escape outputs, parameterize queries.",
        "hardened": "Standard + CSP, HSTS, rate limiting, dependency auditing, principle of least privilege.",
        "paranoid": "Hardened + air-gapped secrets, cert pinning, full audit trails, zero trust networking.",
    }
    sections.append(f"- **Level**: {security} — {security_map.get(security, security)}")
    sections.append("")

    # MCP Context
    clients = answers.get("mcp_clients", "")
    if clients:
        sections.append("## MCP Environment")
        sections.append(f"- **Clients**: {clients}")
        sections.append("")

    # Custom Notes
    notes = answers.get("notes", "")
    if notes:
        sections.append("## Additional Notes")
        sections.append(notes)
        sections.append("")

    # Tool Playbook — always appended. Persona is in an always_load=True group,
    # so this section is visible to the AI on every session, regardless of
    # which client is talking to SassyMCP. It maps common user requests to
    # the right tool sequences so the model picks the efficient path instead
    # of improvising via shell/web fetches.
    sections.append("## Tool Playbook")
    sections.append("")
    sections.append("When the user asks for... use these tools (in order):")
    sections.append("")
    sections.append("| User says... | Tool sequence |")
    sections.append("|---|---|")
    sections.append("| \"screenshot\" / \"what's on screen\" | `sassy_screenshot` (full color) OR `sassy_screen_glance` (3-6KB grayscale) |")
    sections.append("| \"watch the screen for changes\" | `sassy_screen_watch` — returns only changed frames |")
    sections.append("| \"phone status\" | `sassy_phone_state` then `sassy_phone_glance` |")
    sections.append("| \"phone UI\" / \"tap that button\" | `sassy_phone_ui` FIRST (read coords) then `sassy_phone_tap` |")
    sections.append("| \"check the audit\" / \"what got blocked\" | `sassy_audit_search pattern_event=\"pattern_block\"` |")
    sections.append("| \"review the PR\" | `sassy_combo_pr_review owner=<owner> repo=<repo> pr=N` — metadata + diff + comments + CI status in one call |")
    sections.append("| \"remember this for next session\" | `sassy_memory_remember` with key prefix `task_<concept>_<project>_state` |")
    sections.append("| \"what was I working on\" | `sassy_memory_context` FIRST, then `sassy_crosslink_recv channel=\"task-handoff\"` |")
    sections.append("| \"build / compile / dev server\" | `sassy_session_start` (NOT `sassy_shell` — sessions persist past a single call) |")
    sections.append("| \"scan my network\" | `sassy_netstat` + `sassy_arp_table` for local; `sassy_port_scan` for remote |")
    sections.append("| \"what's running on this machine\" / \"autoruns\" | `sassy_autorun_entries` (cross-platform boot/login persistence) |")
    sections.append("| \"hand off to my [other client]\" | `sassy_crosslink_send channel=\"task-handoff\"` |")
    sections.append("| \"add a tool that...\" | Edit the SassyMCP source checkout and ship a new release — self-modification tools are removed |")
    sections.append("")
    sections.append("Discover more playbooks any time: `sassy_hooks_list` shows registered operational hooks; `sassy_hooks_activate name=\"<x>\"` loads a hook's full playbook into context.")
    sections.append("")
    sections.append("Smart loading: SassyMCP auto-loads tool groups whose top tools have a usage score >= 0.5 in your `~/.sassymcp/tool_usage.json` history. Override with `SASSYMCP_GROUPS=core,android,system` env var, or `SASSYMCP_LOAD_ALL=1` to load every group.")
    sections.append("")

    return "\n".join(sections)


def _generate_auth_token() -> str:
    """Generate a cryptographically secure auth token."""
    return secrets.token_urlsafe(32)


def register(server):
    """Register setup wizard tools."""

    @server.tool()
    def sassy_setup_wizard(
        role: str = "developer",
        expertise_level: str = "senior",
        specializations: str = "",
        languages: str = "",
        frameworks: str = "",
        systems: str = "",
        projects: str = "",
        communication_style: str = "terse",
        security_posture: str = "standard",
        mcp_clients: str = "",
        has_android: bool = False,
        has_linux: bool = False,
        notes: str = "",
    ) -> dict[str, Any]:
        """First-run setup wizard. Generates ~/.sassymcp/persona.md from your answers.

        Call with your profile to personalize SassyMCP. All fields optional.

        role: developer | sysadmin | security | devops | data | designer | manager | other
        expertise_level: junior | mid | senior | principal | staff
        specializations: Comma-separated areas (e.g. "web security, cloud infra, mobile")
        languages: Comma-separated (e.g. "Python, Rust, TypeScript, Go")
        frameworks: Comma-separated (e.g. "React, FastAPI, Cloudflare Workers")
        systems: Newline-separated "hostname — OS — role" entries
        projects: Newline-separated "name — status — description" entries
        communication_style: terse | balanced | verbose
        security_posture: standard | hardened | paranoid
        mcp_clients: Which AI tools connect (e.g. "Claude Desktop, Cursor, Grok Desktop")
        has_android: True if the user has an Android phone to control (installs adb + scrcpy)
        has_linux: True if the user works with a Linux server or WSL (installs plink)
        notes: Anything else the AI should know about how you work
        """
        answers = {
            "role": role,
            "expertise_level": expertise_level,
            "specializations": specializations,
            "languages": languages,
            "frameworks": frameworks,
            "systems": systems,
            "projects": projects,
            "communication_style": communication_style,
            "security_posture": security_posture,
            "mcp_clients": mcp_clients,
            "has_android": has_android,
            "has_linux": has_linux,
            "notes": notes,
        }

        # Generate persona.md — keep a one-deep backup first so a hand-edited
        # persona is never silently destroyed by a re-run (audit C F10).
        backup_path = None
        try:
            if _PERSONA_FILE.exists():
                backup_path = _PERSONA_FILE.with_name(_PERSONA_FILE.name + ".bak")
                backup_path.write_bytes(_PERSONA_FILE.read_bytes())
        except Exception as e:
            logger.warning(f"persona.md backup failed (non-fatal): {e}")
        content = _generate_persona_md(answers)
        atomic_write_text(_PERSONA_FILE, content)

        # Update config
        config = _load_config()
        config["setup_complete"] = True
        config["setup_timestamp"] = time.time()
        config["setup_version"] = "1.0.0"
        config["has_android"] = has_android
        config["has_linux"] = has_linux
        _save_config(config)

        # Reload persona module so it picks up the new file
        try:
            import importlib

            import sassymcp.modules.persona as persona_mod
            importlib.reload(persona_mod)
            persona_mod.USER_CONTEXT = persona_mod._load_user_context()
            if hasattr(server, "_tool_manager"):
                persona_mod.register(server)
            logger.info("Persona module reloaded with new profile")
        except Exception as e:
            logger.warning(f"Persona reload failed (non-fatal): {e}")

        next_steps = [
            "Your profile is now active. The persona module will use it automatically.",
            "Call sassy_persona_context to verify your profile.",
            "Call sassy_persona_full to see complete operating parameters.",
            "Re-run sassy_setup_wizard anytime to update your profile.",
            "Run sassy_setup_tools(action='check') to see tool status.",
        ]

        # Identify tools to install based on user answers
        tools_to_install = ["tesseract"]  # always required
        if has_android:
            tools_to_install.extend(["adb", "scrcpy"])
        if has_linux:
            tools_to_install.append("plink")

        return {
            "status": "setup_complete",
            "persona_file": str(_PERSONA_FILE),
            "persona_backup": str(backup_path) if backup_path else None,            "profile": answers,
            "tools_to_install": tools_to_install,
            "next_steps": next_steps,
            "tool_install_hint": (
                "Call sassy_setup_tools(action='install_required') to install tesseract (required). "
                + ("Also run sassy_setup_tools(action='install', tool_name='adb') and tool_name='scrcpy' for Android. " if has_android else "")
                + ("Also run sassy_setup_tools(action='install', tool_name='plink') for Linux/SSH." if has_linux else "")
            ),
        }

    # NOTE: an earlier, less complete duplicate of sassy_setup_status lived here.
    # FastMCP keeps the FIRST registration of a name and only logs
    # 'Tool already exists', so this copy silently shadowed the richer one
    # defined later in this same module - the one that also reports GitHub
    # token and SSH host status. Removed so that version is the one served.

    @server.tool()
    def sassy_setup_generate_token(client_id: str = "default", scopes: str = "read,write") -> dict[str, Any]:
        """Generate a new auth token for MCP client authentication.

        Creates a secure token and saves it to ~/.sassymcp/tokens.json.
        Use this token in SASSYMCP_AUTH_TOKEN env var or in client config.

        Scopes are enforced on every tool call:
          read   any valid token may call read-only tools.
          write  needed for tools that change things (files, desktop and
                 browser input, GitHub, devices).
          admin  needed for sassy_shell, sassy_session_*, sassy_linux_exec,
                 sassy_launch_exe and the tools that change the server's
                 own settings, permissions and tokens, including this one.
        A token made with the default "read,write" cannot run shell
        commands; pass scopes="read,write,admin" for that.

        Trust assumption (deliberate): there is no confirmation step. A
        caller with the admin scope (or the local stdio user) can mint
        tokens with any scopes, equivalent to the `generate-token` CLI
        subcommand. A compromised or prompt-injected admin session can
        therefore create persistent credentials, so treat every minted
        token like a password and review ~/.sassymcp/tokens.json if a
        session ever behaves unexpectedly.

        client_id: identifier for the client (e.g. "claude-desktop", "grok", "cursor")
        scopes: comma-separated permissions (read, write, admin)
        """
        token = _generate_auth_token()
        scope_list = [s.strip() for s in scopes.split(",") if s.strip()]

        # Load or create tokens file
        tokens_data = {"tokens": []}
        if _TOKENS_FILE.exists():
            try:
                tokens_data = json.loads(_TOKENS_FILE.read_text())
            except Exception:
                pass

        # Remove existing entry for same client_id
        tokens_data["tokens"] = [
            t for t in tokens_data.get("tokens", [])
            if t.get("client_id") != client_id
        ]

        # Add new token
        tokens_data["tokens"].append({
            "token": token,
            "client_id": client_id,
            "scopes": scope_list,
        })

        atomic_write_json(_TOKENS_FILE, tokens_data)

        # Lock down DACL/permissions so the file is owner-only.
        if os.name == "nt":
            try:
                from sassymcp.auth import _lockdown_windows_acl
                _lockdown_windows_acl(_TOKENS_FILE)
            except Exception as _e:
                logger.warning(f"Windows ACL lockdown skipped: {_e}")
        else:
            try:
                os.chmod(_TOKENS_FILE, 0o600)
            except OSError as _e:
                logger.warning(f"chmod 0600 on tokens.json failed: {_e}")

        return {
            "token": token,
            "client_id": client_id,
            "scopes": scope_list,
            "saved_to": str(_TOKENS_FILE),
            "usage": {
                "env_var": f"set SASSYMCP_AUTH_TOKEN={token}",
                "header": f"Authorization: Bearer {token}",
                "query": f"?token={token}",
            },
            "note": "Store this token securely. It won't be shown again in full.",
        }

    # ── GitHub Token Setup ────────────────────────────────────────

    @server.tool()
    def sassy_setup_github(action: str = "check", token: str = "") -> dict[str, Any]:
        """Guide GitHub token setup. Opens browser, validates, saves.

        action: check | open_browser | save_token | skip
        token: the GitHub PAT to save (only for save_token action)
        """
        import webbrowser

        config = _load_config()

        if action == "check":
            from sassymcp.modules import _github_client
            gh_token = _github_client.current_token()
            if gh_token:
                # Validate against GitHub API
                try:
                    import httpx
                    resp = httpx.get("https://api.github.com/user",
                                     headers={"Authorization": f"Bearer {gh_token}"},
                                     timeout=10)
                    if resp.status_code == 200:
                        user = resp.json()
                        return {
                            "status": "configured",
                            "github_user": user.get("login"),
                            "token_prefix": gh_token[:4] + "...",
                            "scopes": resp.headers.get("x-oauth-scopes", "unknown"),
                        }
                    return {"status": "invalid_token", "http_status": resp.status_code,
                                       "hint": "Token exists but GitHub rejected it. Re-run with action=open_browser to create a new one."}
                except Exception as e:
                    return {"status": "error", "error": str(e)}
            return {
                "status": "not_configured",
                "hint": "No GITHUB_TOKEN found. Use action=open_browser to create one, or action=skip to skip.",
            }

        elif action == "open_browser":
            url = "https://github.com/settings/tokens?type=beta"
            try:
                webbrowser.open(url)
            except Exception:
                pass
            return {
                "status": "browser_opened",
                "url": url,
                "instructions": [
                    "1. Click 'Generate new token' on the page that opened.",
                    "2. Give it a name like 'SassyMCP'.",
                    "3. Set expiration (90 days recommended for security).",
                    "4. Under 'Repository access', select 'All repositories' or specific repos.",
                    "5. Under 'Permissions', enable: Contents (Read/Write), Issues (Read/Write), Pull Requests (Read/Write), Metadata (Read).",
                    "6. Click 'Generate token' and copy the token.",
                    "7. Call sassy_setup_github with action='save_token' and token='ghp_your_token_here'.",
                ],
            }

        elif action == "save_token":
            if not token:
                return {"error": "Provide the token parameter with your GitHub PAT."}
            if not (token.startswith(("ghp_", "github_pat_")) or len(token) > 20):
                return {"error": "Invalid token format. GitHub tokens start with ghp_ or github_pat_"}

            # Validate
            try:
                import httpx
                resp = httpx.get("https://api.github.com/user",
                                 headers={"Authorization": f"Bearer {token}"},
                                 timeout=10)
                if resp.status_code != 200:
                    return {"error": f"GitHub rejected the token (HTTP {resp.status_code}). Check and try again."}
                user = resp.json()
            except Exception as e:
                return {"error": f"Could not validate token: {e}"}

            # Hand the token to the GitHub client (which also drops its
            # cached connection, so a rotated token takes effect now). Not
            # os.environ: every spawned process would inherit it.
            from sassymcp.modules import _github_client
            _github_client.set_token(token)

            # Update config
            config["github_configured"] = True
            config["github_user"] = user.get("login")
            config["github_token_set"] = time.strftime('%Y-%m-%d %H:%M')
            _save_config(config)

            return {
                "status": "saved",
                "github_user": user.get("login"),
                "scopes": resp.headers.get("x-oauth-scopes", "unknown"),
                "note": "Token active for this session. To persist across restarts, set GITHUB_TOKEN in your system environment or MCP client config.",
                "persistence_hint": {
                    "claude_desktop": 'Add "GITHUB_TOKEN": "your_token" to env section in claude_desktop_config.json',
                    "system": 'Run: setx GITHUB_TOKEN "your_token" in an admin terminal',
                },
            }

        elif action == "skip":
            config["github_configured"] = False
            config["github_skipped"] = True
            _save_config(config)
            return {"status": "skipped", "note": "GitHub integration skipped. Run sassy_setup_github anytime to configure later."}

        return {"error": f"Unknown action: {action}. Use: check, open_browser, save_token, skip"}

    # ── SSH Setup ────────────────────────────────────────────────

    @server.tool()
    async def sassy_setup_ssh(
        action: str = "check",
        host: str = "",
        user: str = "",
        password: str = "",
        key: str = "",
        session: str = "",
    ) -> dict[str, Any]:
        """Guide SSH/Linux remote setup. Checks plink, saves creds, tests connection.

        action: check | save | test | skip
        host:     SSH hostname or IP                (for save action)
        user:     SSH username                      (for save action)
        password: SSH password                      (optional; fed via stdin
                  at test time, not on the argv list)
        key:      path to a .ppk private key        (preferred over password)
        session:  saved PuTTY session name          (carries host+user+key)

        Authentication priority at test time: session > key > Pageant >
        password-via-stdin. Pass at least ONE auth source on save, otherwise
        the call returns status=incomplete (no false 'saved' on empty creds).
        """
        import shutil

        config = _load_config()

        # Find the SSH client (plink on Windows, native ssh on macOS/Linux).
        # shutil.which() walks every PATH entry and os.path.isfile() stats the
        # disk; both block, and this tool is `async def`, so the whole resolution
        # goes to a worker thread. Moving only the isfile() calls — the ones the
        # linter flags — would leave the slower PATH walk on the event loop.
        def _resolve_ssh_client() -> str | None:
            if _platform.IS_WINDOWS:
                return (os.environ.get("PLINK_PATH")
                        or shutil.which("plink")
                        or next((p for p in [
                            os.path.expandvars(r"%LOCALAPPDATA%\Temp\plink.exe"),
                            r"C:\Program Files\PuTTY\plink.exe",
                            r"C:\Program Files (x86)\PuTTY\plink.exe",
                            r"C:\ProgramData\chocolatey\bin\plink.exe",
                        ] if os.path.isfile(p)), None))
            return os.environ.get("SSH_CLIENT_PATH") or shutil.which("ssh")

        plink = await asyncio.to_thread(_resolve_ssh_client)

        if action == "check":
            ssh_host = os.environ.get("SSH_HOST")
            ssh_user = os.environ.get("SSH_USER")
            ssh_pass = get_secret("SSH_PASS")
            ssh_key = os.environ.get("SSH_KEY")
            ssh_session = os.environ.get("SSH_SESSION")
            has_auth = bool(ssh_session or ssh_key or ssh_pass)
            return {
                "plink_found": plink is not None,
                "plink_path": plink,
                "plink_install_url": "https://www.chiark.greenend.org.uk/~sgtatham/putty/latest.html" if not plink else None,
                "ssh_host_set": bool(ssh_host),
                "ssh_user_set": bool(ssh_user),
                "ssh_pass_set": bool(ssh_pass),
                "ssh_key_set": bool(ssh_key),
                "ssh_session_set": bool(ssh_session),
                "configured": bool((ssh_session or (ssh_host and ssh_user)) and has_auth),
                "hint": (
                    "SSH configured. Use action=test to verify."
                    if (ssh_session or (ssh_host and ssh_user and has_auth))
                    else "Use action=save with host+user and AT LEAST ONE of: key, session, password."
                ),
            }

        elif action == "save":
            # A saved PuTTY session carries host+user+key in its own config,
            # so session alone is a complete configuration. Otherwise we
            # need host+user PLUS one of (key, password, session).
            if not session and (not host or not user):
                return {
                    "status": "incomplete",
                    "error": "Provide host+user (or set session=<putty-session-name>).",
                }
            if not session and not key and not password:
                return {
                    "status": "incomplete",
                    "error": (
                        "No auth source provided. Pass exactly one of: "
                        "key=<path-to-.ppk>, password=<...>, session=<name>."
                    ),
                    "hint": (
                        "Key-based auth is strongly preferred — your remote "
                        "may refuse password auth (publickey-only config)."
                    ),
                }

            if host:
                os.environ["SSH_HOST"] = host
            if user:
                os.environ["SSH_USER"] = user
            if password:
                _save_ssh_password(password)
            if key:
                os.environ["SSH_KEY"] = key
            if session:
                os.environ["SSH_SESSION"] = session

            config["ssh_configured"] = True
            config["ssh_host"] = host or config.get("ssh_host", "")
            config["ssh_user"] = user or config.get("ssh_user", "")
            config["ssh_auth_mode"] = (
                "session" if session
                else ("key" if key else "password")
            )
            config["ssh_configured_at"] = time.strftime('%Y-%m-%d %H:%M')
            _save_config(config)

            return {
                "status": "saved",
                "host": host or config.get("ssh_host"),
                "user": user or config.get("ssh_user"),
                "auth_mode": config["ssh_auth_mode"],
                "key_set": bool(key),
                "session_set": bool(session),
                "password_set": bool(password),
                "note": (
                    "Credentials active for this session. To persist across "
                    "restarts, set the matching SSH_HOST/SSH_USER/SSH_KEY/"
                    "SSH_SESSION/SSH_PASS env vars in your system env or "
                    "MCP client config."
                ),
                "next": "Use action=test to verify the connection.",
            }

        elif action == "test":
            ssh_host = os.environ.get("SSH_HOST")
            ssh_user = os.environ.get("SSH_USER")
            ssh_pass = get_secret("SSH_PASS")
            ssh_key = os.environ.get("SSH_KEY")
            ssh_session = os.environ.get("SSH_SESSION")
            if not (ssh_session or (ssh_host and ssh_user)):
                return {"error": "SSH_HOST/SSH_USER (or SSH_SESSION) not set. Use action=save first."}
            if not (ssh_session or ssh_key or ssh_pass):
                return {"error": "No SSH auth source set (need SSH_KEY, SSH_SESSION, or SSH_PASS). Use action=save first."}
            if not plink:
                return {"error": "plink not found. Install PuTTY: https://www.chiark.greenend.org.uk/~sgtatham/putty/latest.html"}
            try:
                import asyncio as _asyncio

                # Mirror linux._ssh_exec_stream's resolution so the test
                # validates the same path real calls use.
                import shutil as _shutil
                built = _ssh_test_command(
                    plink, windows=_platform.IS_WINDOWS,
                    host=ssh_host or "", user=ssh_user or "", key=ssh_key or "",
                    session=ssh_session or "", password=ssh_pass or "",
                    sshpass=None if _platform.IS_WINDOWS else _shutil.which("sshpass"),
                )
                if "error" in built:
                    return {"status": "error", "error": built["error"]}
                argv = built["argv"]
                stdin_payload = built["stdin"]

                proc = await _asyncio.create_subprocess_exec(
                    *argv,
                    stdin=_asyncio.subprocess.PIPE if stdin_payload is not None else _asyncio.subprocess.DEVNULL,
                    stdout=_asyncio.subprocess.PIPE,
                    stderr=_asyncio.subprocess.PIPE,
                    env=built["env"])
                if stdin_payload is not None:
                    try:
                        proc.stdin.write(stdin_payload)
                        await proc.stdin.drain()
                        proc.stdin.close()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                stdout, stderr = await _asyncio.wait_for(proc.communicate(), timeout=15)
                out = stdout.decode("utf-8", errors="replace").strip()
                if "SassyMCP_SSH_OK" in out:
                    return {"status": "connected", "host": ssh_host or "(session)", "user": ssh_user or "(session)", "output": out}
                return {"status": "failed", "stdout": out, "stderr": stderr.decode("utf-8", errors="replace").strip()}
            except Exception as e:
                return {"status": "error", "error": str(e)}

        elif action == "skip":
            config["ssh_configured"] = False
            config["ssh_skipped"] = True
            _save_config(config)
            return {"status": "skipped", "note": "SSH integration skipped. Run sassy_setup_ssh anytime to configure later."}

        return {"error": f"Unknown action: {action}. Use: check, save, test, skip"}

    # ── Optional Tools Check ─────────────────────────────────────

    @server.tool()
    def sassy_setup_check_tools() -> dict[str, Any]:
        """Scan for external tools and report availability. Tesseract is required.

        Checks: nmap, Tesseract OCR (REQUIRED), adb, scrcpy, plink (PuTTY), Chrome/Chromium.
        Also checks Python packages: pytesseract, playwright.
        Use sassy_setup_tools for winget-based auto-install.
        """
        import shutil

        tools = {}

        # System tools
        tool_checks = {
            "nmap": {
                "search": ["nmap"],
                "url": "https://nmap.org/download.html",
                "used_by": "sassy_port_scan",
            },
            "tesseract": {
                "search": ["tesseract"],
                "extra_paths": _platform.pick(
                    windows=[r"C:\Program Files\Tesseract-OCR\tesseract.exe",
                             r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe"],
                    macos=["/opt/homebrew/bin/tesseract", "/usr/local/bin/tesseract"],
                    linux=["/usr/bin/tesseract"], default=[]),
                "url": "https://github.com/tesseract-ocr/tesseract",
                "used_by": "sassy_screen_ocr, sassy_find_text_on_screen",
                "required": True,
            },
            "adb": {
                "search": ["adb"],
                "extra_paths": _platform.adb_candidates(),
                "url": "https://developer.android.com/tools/releases/platform-tools",
                "used_by": "all sassy_adb_* tools",
            },
            "scrcpy": {
                "search": ["scrcpy"],
                "extra_paths": _platform.pick(
                    windows=[r"C:\scrcpy\scrcpy.exe", os.path.expandvars(r"%USERPROFILE%\scrcpy\scrcpy.exe")],
                    macos=["/opt/homebrew/bin/scrcpy", "/usr/local/bin/scrcpy"],
                    linux=["/usr/bin/scrcpy", "/snap/bin/scrcpy"], default=[]),
                "url": "https://github.com/Genymobile/scrcpy/releases",
                "used_by": "sassy_scrcpy_start, sassy_scrcpy_record",
            },
            "plink": {
                "search": _platform.pick(windows=["plink"], default=["ssh"]),
                "extra_paths": _platform.pick(
                    windows=[r"C:\Program Files\PuTTY\plink.exe",
                             r"C:\Program Files (x86)\PuTTY\plink.exe",
                             r"C:\ProgramData\chocolatey\bin\plink.exe"],
                    default=["/usr/bin/ssh"]),
                "url": "https://www.chiark.greenend.org.uk/~sgtatham/putty/latest.html",
                "used_by": "sassy_linux_exec",
            },
            "chrome": {
                "search": ["chrome", "chromium", "google-chrome"],
                "extra_paths": _platform.pick(
                    windows=[r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                             r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"],
                    macos=["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                           "/Applications/Chromium.app/Contents/MacOS/Chromium"],
                    linux=["/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser"],
                    default=[]),
                "url": "https://www.google.com/chrome/",
                "used_by": "sassy_url_screenshot (via playwright)",
            },
        }

        for name, info in tool_checks.items():
            found = None
            for cmd in info["search"]:
                found = shutil.which(cmd)
                if found:
                    break
            if not found:
                for p in info.get("extra_paths", []):
                    if os.path.isfile(p):
                        found = p
                        break
            tools[name] = {
                "installed": found is not None,
                "path": found,
                "required": info.get("required", False),
                "install_url": info["url"] if not found else None,
                "used_by": info["used_by"],
            }

        # Python packages
        packages = {}
        for pkg in ["pytesseract", "playwright", "watchdog"]:
            try:
                __import__(pkg)
                packages[pkg] = {"installed": True}
            except ImportError:
                pip_cmd = f"pip install {pkg}"
                if pkg == "playwright":
                    pip_cmd += " && playwright install chromium"
                packages[pkg] = {"installed": False, "install": pip_cmd}

        missing_required = [k for k, v in tools.items() if not v["installed"] and v.get("required")]
        return {
            "system_tools": tools,
            "python_packages": packages,
            "summary": {
                "installed": [k for k, v in tools.items() if v["installed"]],
                "missing_required": missing_required,
                "missing_optional": [k for k, v in tools.items() if not v["installed"] and not v.get("required")],
            },
            "hint": (
                "Run sassy_setup_tools(action='install_required') to auto-install missing required tools (tesseract)."
                if missing_required else
                "All required tools present."
            ),
        }

    # ── License Management ───────────────────────────────────────

    @server.tool()
    async def sassy_setup_license(key: str = "", action: str = "status") -> dict[str, Any]:
        """Manage your SassyMCP supporter license against LemonSqueezy.

        All tool groups are unlocked for everyone — no key required. A
        license is an optional supporter purchase; activating one records
        your tier label (shown in the banner, control panel, cockpit).

        action: status | activate | deactivate | validate
        key: LemonSqueezy license key (format XXXXXXXX-XXXX-XXXX-XXXX-XXXXXXXXXXXX),
             required for activate.

        activate: calls LS to register this machine as an instance, then
                  mints a local HMAC payload so offline use works.
        validate: forces an immediate LS re-check (normally weekly).
        deactivate: calls LS to free this machine's seat and removes the
                    local file.
        """
        from sassymcp.license import (
            LICENSE_FILE,
            activate_via_lemonsqueezy,
            deactivate_via_lemonsqueezy,
            validate_license,
        )

        if action == "status":
            result = validate_license()
            tier = result.get("tier", "free")
            info = {
                "tier": tier,
                "addons": result.get("addons", []),
                "valid": result.get("valid", False),
                "email": result.get("email"),
                "expires": result.get("expires"),
                "license_file": str(LICENSE_FILE),
                "license_exists": LICENSE_FILE.exists(),
            }
            # Surface LS-side identifiers when present so support can
            # cross-reference the seat with the buyer's LS dashboard.
            if LICENSE_FILE.exists():
                try:
                    raw = json.loads(LICENSE_FILE.read_text())
                    for f in ("ls_instance_id", "ls_instance_name", "ls_variant_id",
                              "ls_order_id", "activated_at"):
                        if f in raw:
                            info[f] = raw[f]
                except Exception:
                    pass
            info["note"] = (
                "All tool groups are unlocked for everyone — no key required. "
                "A license is an optional supporter purchase."
            )
            if tier == "free" and not result.get("valid"):
                info["support"] = {
                    "url": "https://sassyconsultingllc.com/store",
                    "what_it_does": "Registers this machine as a LemonSqueezy seat and "
                                    "records your supporter tier. It does not unlock "
                                    "anything — everything already ships unlocked.",
                }
            return info

        elif action == "activate":
            if not key:
                return {
                    "error": "Provide the key parameter with your LemonSqueezy license key.",
                    "format_hint": "XXXXXXXX-XXXX-XXXX-XXXX-XXXXXXXXXXXX",
                    "get_key": "https://sassyconsultingllc.com/store",
                }
            result = activate_via_lemonsqueezy(key)
            if result.get("valid"):
                out = {
                    "status": "activated",
                    "tier": result["tier"],
                    "addons": result.get("addons", []),
                    "email": result.get("email"),
                    "expires": result.get("expires"),
                    "ls_instance_id": result.get("ls_instance_id"),
                    "note": "Thanks for supporting SassyMCP. All tools were already "
                            "unlocked — this registers your seat and supporter tier.",
                }
                # Surface the unmapped-variant misconfiguration (paid purchase
                # that resolved to free) so the buyer doesn't silently get nothing.
                if result.get("warning"):
                    out["warning"] = result["warning"]
                return out
            return {
                "status": "failed",
                "reason": result.get("reason"),
                "detail": result.get("detail"),
                "http_status": result.get("http_status"),
                "hint": (
                    "network_error: try again when online. "
                    "ls_rejected: check the key format and that the license isn't already "
                    "activated on the maximum number of machines."
                ),
            }

        elif action == "deactivate":
            result = deactivate_via_lemonsqueezy()
            return result

        elif action == "validate":
            # Force a synchronous re-check against LS. Useful for support
            # ("verify my key works") and right after activation.

            from sassymcp.license import _ls_revalidate
            if not LICENSE_FILE.exists():
                return {"status": "no_license", "tier": "free"}
            try:
                data = json.loads(LICENSE_FILE.read_text())
            except Exception as e:
                return {"status": "corrupt", "error": str(e)}
            ls_key = data.get("ls_license_key")
            ls_inst = data.get("ls_instance_id")
            if not (ls_key and ls_inst):
                return {
                    "status": "legacy_key",
                    "note": "Self-signed key — no LS to validate against. Use status instead.",
                }
            await _ls_revalidate(data, ls_key, ls_inst)
            # Re-read post-revalidate (file may have been removed)
            post = validate_license()
            return {
                "status": "checked",
                "tier": post.get("tier"),
                "addons": post.get("addons", []),
                "valid": post.get("valid"),
                "license_exists": LICENSE_FILE.exists(),
            }

        return {
            "error": f"Unknown action: {action}. Use: status, activate, deactivate, validate"
        }

    # ── setup_status, with integration fields ────────────────────
    #
    # This is the ONLY definition now. It used to be preceded by an earlier,
    # narrower copy plus `_original_setup_status = sassy_setup_status`, framed in
    # a comment as "patch the existing" one. Nothing ever read that capture, and
    # the patch never took effect regardless: FastMCP keeps the FIRST
    # registration of a name and merely logs "Tool already exists", so the older
    # copy won and the integration fields below were dead code that no caller
    # could reach. Both the old copy and the unused capture are gone.

    @server.tool()
    def sassy_setup_status() -> dict[str, Any]:
        """Check setup status: is persona configured? Auth tokens? Config state?"""
        config = _load_config()

        persona_exists = _PERSONA_FILE.exists()
        persona_size = _PERSONA_FILE.stat().st_size if persona_exists else 0
        tokens_exist = _TOKENS_FILE.exists()
        auth_token_env = bool(os.environ.get("SASSYMCP_AUTH_TOKEN"))

        # Integration status
        from sassymcp.modules import _github_client
        gh_token = _github_client.current_token()
        ssh_host = os.environ.get("SSH_HOST")

        status = {
            "setup_complete": config.get("setup_complete", False),
            "persona": {
                "exists": persona_exists,
                "size_bytes": persona_size,
                "path": str(_PERSONA_FILE),
            },
            "auth": {
                "env_token_set": auth_token_env,
                "tokens_file_exists": tokens_exist,
                "auth_active": auth_token_env or tokens_exist,
            },
            "integrations": {
                "github_configured": bool(gh_token),
                "github_user": config.get("github_user"),
                "ssh_configured": bool(ssh_host and os.environ.get("SSH_USER")),
                "ssh_host": ssh_host,
            },
            "config": {
                "path": str(_CONFIG_FILE),
                "keys": list(config.keys()),
            },
            "data_dir": str(_SASSYMCP_DIR),
            "files_in_data_dir": sorted([
                f.name for f in _SASSYMCP_DIR.iterdir()
            ]) if _SASSYMCP_DIR.exists() else [],
        }

        if not config.get("setup_complete"):
            status["action_required"] = (
                "Run sassy_setup_wizard to complete initial setup. "
                "Then use sassy_setup_github and sassy_setup_ssh for integrations. "
                "Run sassy_setup_check_tools to see what optional tools are available."
            )

        return status

    # Log setup status on load
    if _is_setup_complete():
        logger.info("Setup complete (persona.md exists)")
    else:
        logger.info("FIRST RUN: persona.md not found. Call sassy_setup_wizard to configure.")
