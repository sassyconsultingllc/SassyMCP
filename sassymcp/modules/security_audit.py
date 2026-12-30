# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""SecurityAudit - Hash verification, permissions, certs, APK analysis, forensics."""

import asyncio
import hashlib
import json
import os

from sassymcp import _platform
from sassymcp.modules._security import is_sensitive_read_path
from sassymcp.modules.clipboard import _safe_wait


async def _run_capture(argv, timeout: float, env=None) -> tuple[bytes, bytes] | str:
    """Run argv (no shell, no stdin) and return (stdout, stderr).

    Returns a ready-to-show error STRING instead when the program is missing
    or exceeds `timeout`; on timeout the child is killed and reaped, so it
    cannot linger holding this tool's pipes.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, env=env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except FileNotFoundError:
        return f"Error: {argv[0]} not found"
    try:
        return await _safe_wait(proc, timeout=timeout)
    except TimeoutError:
        return f"Error: {argv[0]} timed out after {timeout}s (process killed)"


def _register_hooks():
    from sassymcp.modules._hooks import register_hook

    register_hook(
        name="security_scan",
        module="security_audit",
        description="System security assessment — firewall, defender, certs, permissions, autoruns",
        triggers=["security scan", "security audit", "check security", "am i secure", "hardening check",
                  "system security", "security assessment"],
        instructions="""
## System Security Assessment Playbook

Evaluate the system's security posture across all available vectors.

### 1. PERIMETER (network exposure)
- sassy_open_ports — what's listening? Flag unexpected services.
- sassy_firewall_status — all profiles ON? Policy correct?
- sassy_netstat — active connections to unknown IPs?

### 2. DEFENSE (endpoint protection)
- sassy_defender_status — Defender active? Signatures current?
- sassy_autorun_entries — anything suspicious in startup?
- sassy_eventlog_search keyword="error" or keyword="warning" — recent security events

### 3. CERTIFICATES (TLS health)
- sassy_cert_check on any exposed services — valid? Expiring soon?
- Check cert chain, issuer, SAN coverage

### 4. FILE INTEGRITY (spot checks)
- sassy_hash_file on critical binaries/configs — compare against known-good
- sassy_file_permissions on sensitive directories — ACLs correct?

### 5. PROCESS AUDIT
- sassy_processes — anything unexpected running? High CPU/memory anomalies?
- Cross-reference with sassy_autorun_entries — is everything accounted for?

### Report:
- CRITICAL: immediate action required (exposed services, disabled firewall, malware indicators)
- WARNING: should fix soon (expiring certs, missing hardening, weak permissions)
- INFO: noted for awareness (configuration details, version info)
""",
    )

    register_hook(
        name="forensics",
        module="security_audit",
        description="Digital forensics investigation — evidence collection, timeline analysis",
        triggers=["forensics", "investigate", "breach", "compromise", "incident", "suspicious activity",
                  "was i hacked", "malware check"],
        instructions="""
## Digital Forensics Playbook

PRESERVE EVIDENCE FIRST. Read-only operations until you understand the scope.

### Phase 1: TRIAGE (read-only)
- sassy_processes — snapshot running processes NOW
- sassy_netstat — snapshot active connections NOW
- sassy_open_ports — what's listening that shouldn't be?
- sassy_autorun_entries — new/unknown startup items?
- sassy_eventlog count=50 — recent system events
- sassy_defender_status — any recent detections?

### Phase 2: TIMELINE
- sassy_eventlog_search keyword="<suspicious term>" — correlate events
- sassy_audit_log — SassyMCP's own activity log
- sassy_file_info on suspicious files — timestamps (created, modified, accessed)

### Phase 3: INDICATORS
- sassy_hash_file on suspicious files — check against known malware hashes
- sassy_dns_lookup on suspicious domains from netstat
- sassy_cert_check on suspicious TLS connections

### Rules:
- NEVER modify files or kill processes until evidence is documented
- Hash before touching — sassy_hash_file first
- If active threat found: recommend isolation, don't remediate without approval
""",
    )

try:
    _register_hooks()
except Exception:
    pass


# Probe every common Linux firewall front-end; distros differ (Kali/Ubuntu:
# ufw or raw nftables; Fedora/RHEL: firewalld; Arch: nftables/iptables).
# Read-only queries; non-root runs fall back to whatever is readable.
_LINUX_FW = (
    'found=0; '
    'if command -v ufw >/dev/null 2>&1; then echo "== ufw =="; ufw status verbose 2>&1; found=1; fi; '
    'if command -v firewall-cmd >/dev/null 2>&1; then echo "== firewalld =="; '
    'firewall-cmd --state 2>&1 && firewall-cmd --list-all 2>&1; found=1; fi; '
    'if command -v nft >/dev/null 2>&1; then echo "== nftables =="; nft list ruleset 2>&1 | head -150; found=1; '
    'elif command -v iptables >/dev/null 2>&1; then echo "== iptables =="; iptables -L -n 2>&1; found=1; fi; '
    '[ $found = 0 ] && echo "No firewall front-end found (ufw/firewalld/nft/iptables)"; true'
)


def _fetch_cert(target: str, port: int, timeout: float = 10):
    """(cert dict, verified, verify_error) for target:port. Blocking.

    Pass 1 is a normal verifying handshake: its outcome is the verification
    result. If it fails verification, pass 2 fetches the certificate with
    verification OFF, purely so it can be DISPLAYED: nothing is sent over
    that connection and its trust is never relied on. A verifying context
    alone can only ever show certificates that are already fine, which is
    the opposite of what a certificate check is for.
    """
    import socket
    import ssl
    import tempfile

    try:
        with (
            socket.create_connection((target, port), timeout=timeout) as sock,
            ssl.create_default_context().wrap_socket(sock, server_hostname=target) as ssock,
        ):
            return ssock.getpeercert(), True, None
    except ssl.SSLCertVerificationError as e:
        verify_error = e.verify_message or str(e)

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # inspection only, see docstring
    with (
        socket.create_connection((target, port), timeout=timeout) as sock,
        ctx.wrap_socket(sock, server_hostname=target) as ssock,
    ):
        der = ssock.getpeercert(binary_form=True)
    if not der:
        return None, False, verify_error
    # getpeercert() returns {} without verification; decode the DER instead.
    fd, tmp = tempfile.mkstemp(suffix=".pem")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(ssl.DER_cert_to_PEM_cert(der))
        cert = ssl._ssl._test_decode_cert(tmp)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return cert, False, verify_error


def register(server):
    @server.tool()
    def sassy_hash_file(path: str, algorithm: str = "sha256") -> str:
        """Compute file hash. algorithm: md5, sha1, sha256, sha512.

        Refuses paths in the sensitive-read denylist (SSH keys, credential
        stores, browser login DBs, Windows SAM/SECURITY hives, /etc/shadow,
        SassyMCP's own tokens.json, etc.) so an attacker-controlled LLM
        can't use the hash function for confirmation-of-existence or
        partial-content exfiltration on credential files.
        """
        algos = {"md5": hashlib.md5, "sha1": hashlib.sha1, "sha256": hashlib.sha256, "sha512": hashlib.sha512}
        if algorithm not in algos: return f"Error: use {', '.join(algos)}"
        denied, reason = is_sensitive_read_path(path)
        if denied:
            return json.dumps({"error": "Refused: sensitive read path", "reason": reason})
        # Regular files only: /dev/zero never reaches EOF and a FIFO blocks
        # until something writes to it.
        if not os.path.isfile(path):
            if not os.path.exists(path):
                return f"Error: {path} does not exist"
            return f"Error: {path} is not a regular file (directory, device or FIFO)"
        h = algos[algorithm]()
        try:
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
        except OSError as e:
            return f"Error reading {path}: {e}"
        return f"{algorithm}: {h.hexdigest()}"

    @server.tool()
    async def sassy_file_permissions(path: str) -> str:
        """Check file/directory permissions. Windows: ACLs (Get-Acl). macOS:
        POSIX mode + ACLs + flags (ls -led@). Linux: getfacl, or ls -lad.
        Surfaces only metadata/ACLs — never file bytes — so the
        sensitive-read denylist does not apply here."""
        # argv form means `path` is a single token (no shell), so no escaping
        # is needed on POSIX. On Windows `path` reaches PowerShell only via
        # $env: -- never as script text. Doubling ' was not enough: PowerShell
        # also ends single-quoted strings at U+2018/U+2019/U+201A/U+201B.
        # -LiteralPath also stops [ ] * ? in a filename acting as wildcards.
        env = None
        if _platform.IS_WINDOWS:
            env = {**os.environ, "SASSYMCP_ACL_PATH": path}
        argv = _platform.pick(
            windows=["powershell.exe", "-NoProfile", "-Command",
                     "Get-Acl -LiteralPath $env:SASSYMCP_ACL_PATH | Format-List"],
            macos=["ls", "-l", "-e", "-d", "-@", path],
            linux=(["getfacl", path] if _platform.which("getfacl")
                   else ["ls", "-l", "-a", "-d", path]),
            feature="file permissions",
        )
        res = await _run_capture(argv, 15, env=env)
        if isinstance(res, str):
            return res
        stdout, stderr = res
        out = stdout.decode("utf-8", errors="replace").strip()
        return out or stderr.decode("utf-8", errors="replace").strip()

    @server.tool()
    async def sassy_cert_check(target: str, port: int = 443) -> str:
        """Check TLS certificate for a host."""
        import re
        # Leading alphanumeric (or ":" for an IPv6 literal): never an option.
        if not re.match(r'^[A-Za-z0-9:][A-Za-z0-9\.\-\:]*$', target):
            return f"Error: invalid target: {target!r}"
        if not isinstance(port, int) or not 0 < port < 65536:
            return f"Error: invalid port: {port!r}"
        # Use synchronous ssl socket — avoids Python 3.14 asyncio
        # APPLICATION_DATA_AFTER_CLOSE_NOTIFY errors
        try:
            cert, verified, verify_error = await asyncio.get_event_loop().run_in_executor(
                None, _fetch_cert, target, port)
        except Exception as e:
            return json.dumps({"error": str(e)})
        if not cert:
            return json.dumps({"error": "could not retrieve certificate",
                               "verified": verified, "verify_error": verify_error})
        return json.dumps({
            "subject": dict(x[0] for x in cert.get("subject", ())),
            "issuer": dict(x[0] for x in cert.get("issuer", ())),
            "notBefore": cert.get("notBefore"), "notAfter": cert.get("notAfter"),
            "SAN": [e[1] for e in cert.get("subjectAltName", ())],
            # Chain + hostname verification against the system trust store,
            # reported separately so an expired / self-signed / mismatched
            # certificate can still be inspected above.
            "verified": verified,
            "verify_error": verify_error,
        }, indent=2)

    @server.tool()
    async def sassy_apk_info(apk_path: str) -> str:
        """Analyze APK: permissions, signatures, package info.

        Validates the target before opening: refuses sensitive-read paths
        and requires a .apk extension so the tool can't be repurposed as
        a "dump arbitrary file as zip" primitive against, say, an MSI or
        an Outlook PST.
        """
        import shutil
        import zipfile
        denied, reason = is_sensitive_read_path(apk_path)
        if denied:
            return json.dumps({"error": "Refused: sensitive read path", "reason": reason})
        if not str(apk_path).lower().endswith(".apk"):
            return json.dumps({
                "error": "sassy_apk_info refuses non-.apk inputs",
                "hint": "Pass a path ending in .apk. For arbitrary zip inspection use sassy_unzip.",
            })
        aapt = shutil.which("aapt") or shutil.which("aapt2")
        if aapt:
            res = await _run_capture([aapt, "dump", "badging", apk_path], 30)
            if isinstance(res, str):
                return res
            stdout, _ = res
            return stdout.decode("utf-8", errors="replace").strip()[:5000]
        with zipfile.ZipFile(apk_path) as zf:
            files = zf.namelist()
            return json.dumps({"total_files": len(files), "has_dex": any(f.endswith(".dex") for f in files),
                "has_native_libs": any("lib/" in f for f in files),
                "manifest": "AndroidManifest.xml" in files,
                "signed": any(f.startswith("META-INF/") and f.endswith((".RSA", ".DSA")) for f in files)}, indent=2)

    @server.tool()
    async def sassy_firewall_status() -> str:
        """Check the host firewall. Windows: netsh advfirewall. macOS:
        Application Firewall (socketfilterfw) + pf. Linux: ufw, firewalld,
        nftables, or iptables (whichever is present). BSD: pf / ipfw."""
        argv = _platform.pick(
            windows=["netsh", "advfirewall", "show", "allprofiles"],
            macos=["/usr/libexec/ApplicationFirewall/socketfilterfw",
                   "--getglobalstate", "--getstealthmode",
                   "--getblockall", "--getloggingmode"],
            linux=["/bin/sh", "-c", _LINUX_FW],
            posix=["/bin/sh", "-c",
                   "pfctl -s info 2>&1 || ipfw list 2>&1 || echo 'no pf/ipfw found'"],
            feature="firewall status",
        )
        res = await _run_capture(argv, 15)
        if isinstance(res, str):
            return res
        stdout, stderr = res
        out = stdout.decode("utf-8", errors="replace").strip()
        return out or stderr.decode("utf-8", errors="replace").strip()

    @server.tool()
    async def sassy_open_ports() -> str:
        """List all listening ports (netstat; `ss` on Linux without net-tools)."""
        argv = _platform.pick(
            windows=["netstat", "-an"],
            macos=["netstat", "-an"],
            linux=_platform.first_available(["ss", "-tuln"], ["netstat", "-an"]),
            posix=_platform.first_available(["netstat", "-an"], ["sockstat", "-l"]),
        )
        if argv[:2] == ["ss", "-tuln"]:
            # ss marks UDP listeners UNCONN; keep both so UDP services show.
            res = await _run_capture(argv, 15)
            if isinstance(res, str):
                return res
            stdout, _ = res
            return stdout.decode("utf-8", errors="replace").strip()
        res = await _run_capture(argv, 15)
        if isinstance(res, str):
            return res
        stdout, _ = res
        # Windows prints state "LISTENING"; macOS/Linux print "LISTEN".
        lines = [l for l in stdout.decode("utf-8", errors="replace").splitlines()
                 if "LISTEN" in l.upper()]
        return "\n".join(lines)

    @server.tool()
    async def sassy_defender_status() -> str:
        """Endpoint-protection status. Windows: Defender via Event Log (ATD-safe),
        falling back to Get-MpComputerStatus. macOS has no Defender — reports the
        equivalent posture: Gatekeeper (spctl), SIP (csrutil), XProtect. Linux:
        reports ClamAV if installed."""
        # Windows: Event Log approach (ATD-safe), falls back to Get-MpComputerStatus.
        win_ps = (
            "try { "
            "$events = Get-WinEvent -LogName 'Microsoft-Windows-Windows Defender/Operational' -MaxEvents 5 -ErrorAction Stop; "
            "$events | Select TimeCreated,Id,Message | FL "
            "} catch { "
            "try { Get-MpComputerStatus | Select AntivirusEnabled,RealTimeProtectionEnabled,AntivirusSignatureLastUpdated | FL } "
            "catch { 'Defender status unavailable: ' + $_.Exception.Message } "
            "}"
        )
        mac_sh = (
            'echo "== Gatekeeper =="; spctl --status 2>&1; '
            'echo "== System Integrity Protection =="; csrutil status 2>&1; '
            'echo "== XProtect =="; '
            'system_profiler SPInstallHistoryDataType 2>/dev/null '
            '| grep -A2 -i "xprotect\\|MRT\\|Gatekeeper" | head -30; '
            'echo "(macOS uses Gatekeeper + XProtect + MRT instead of Defender)"'
        )
        linux_sh = (
            'if command -v clamscan >/dev/null 2>&1; then clamscan --version; '
            # Debian/Kali: clamav-daemon; Fedora/RHEL: clamd@scan; Arch/SUSE: clamd
            'for u in clamav-daemon clamd@scan clamd; do '
            's=$(systemctl is-active "$u" 2>/dev/null) && echo "$u: $s"; done; '
            'else echo "No on-access AV (ClamAV) detected."; fi; '
            'echo "== MAC =="; '
            '(command -v getenforce >/dev/null 2>&1 && echo "SELinux: $(getenforce)") ; '
            '(command -v aa-enabled >/dev/null 2>&1 && echo "AppArmor: $(aa-enabled 2>&1)") ; '
            'true'
        )
        argv = _platform.pick(
            windows=["powershell.exe", "-NoProfile", "-Command", win_ps],
            macos=["/bin/sh", "-c", mac_sh],
            linux=["/bin/sh", "-c", linux_sh],
            posix=["/bin/sh", "-c", "freebsd-version 2>/dev/null; securelevel=$(sysctl -n kern.securelevel 2>/dev/null) && echo kern.securelevel=$securelevel; command -v clamscan >/dev/null && clamscan --version || echo 'No ClamAV detected.'"],
            feature="endpoint protection status",
        )
        res = await _run_capture(argv, 20)
        if isinstance(res, str):
            return res
        stdout, stderr = res
        out = stdout.decode("utf-8", errors="replace").strip()
        return out or stderr.decode("utf-8", errors="replace").strip()
