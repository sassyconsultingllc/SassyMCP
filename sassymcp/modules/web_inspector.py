# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""WebInspector - URL-level analysis and inspection tools.

Screenshot URLs, analyze security headers, check accessibility,
and audit performance without needing a browser open.

Dependencies: httpx (for async HTTP), playwright (optional for screenshots).
Falls back to urllib if httpx unavailable, Chrome CLI if playwright unavailable.
"""

import asyncio
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from sassymcp.modules._security import is_protected_path as _is_protected_path
from sassymcp.modules._security import validate_path as _validate_path
from sassymcp.modules._security import safe_async_client, safe_urlopen
from sassymcp.modules._security import validate_url as _raw_validate_url

# Response bodies are read through a byte cap: a multi-GB or endless body
# must not be buffered whole just to look at its first few KB.
_MAX_BODY_BYTES = 5_000_000


def _validate_url(url: str, allow_private: bool = False) -> tuple[bool, str | None]:
    """validate_url that refuses instead of raising on an unencodable host.

    A DNS label over 63 characters makes the resolver's IDNA step raise
    UnicodeError (a ValueError), which escaped the tool as a crash.
    """
    try:
        return _raw_validate_url(url, allow_private=allow_private)
    except (UnicodeError, ValueError) as e:
        return False, f"Blocked: invalid hostname in URL ({e})"


async def _get_capped(url: str, timeout: float, max_bytes: int = _MAX_BODY_BYTES):
    """GET `url` with httpx, reading at most `max_bytes` of the body.

    Returns (lower-cased headers, body bytes, truncated, encoding). Raises
    ImportError when httpx is unavailable so callers keep their urllib
    fallback.
    """
    import httpx  # noqa: F401 - availability probe; client comes from safe_async_client
    async with safe_async_client(follow_redirects=True, timeout=timeout) as client:
        async with client.stream("GET", url, headers={"User-Agent": "SassyMCP-WebInspector/1.0"}) as resp:
            raw = bytearray()
            truncated = False
            async for chunk in resp.aiter_bytes():
                room = max_bytes - len(raw)
                if len(chunk) > room:
                    raw += chunk[:room]
                    truncated = True
                    break
                raw += chunk
            headers = {k.lower(): v for k, v in resp.headers.items()}
            encoding = resp.encoding or "utf-8"
    return headers, bytes(raw), truncated, encoding


def _decode(body: bytes, encoding: str) -> str:
    try:
        return body.decode(encoding, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def _register_hooks():
    from sassymcp.modules._hooks import register_hook

    register_hook(
        name="web_audit",
        module="web_inspector",
        description="Full website audit — security, performance, practicality, content, technical",
        triggers=["audit website", "audit site", "check my site", "evaluate website", "review site",
                  "website security", "is my site secure", "site audit", "web audit"],
        instructions="""
## Website Audit Playbook

Do NOT just check headers and call it done. Evaluate through FIVE lenses, in order:

### 1. SECURITY (sassy_url_headers)
- Grade the security headers (A+ to F)
- Check: HSTS, CSP, X-Frame-Options, X-Content-Type-Options, Referrer-Policy
- Flag missing critical headers with specific recommendations
- Check for server info leakage (server header, x-powered-by)

### 2. PERFORMANCE (sassy_url_performance)
- Response time (target: <200ms)
- Page size and compression (gzip/brotli?)
- Cache-Control headers (are static assets cached?)
- External resource count (CDN usage, third-party scripts)

### 3. TECHNICAL (sassy_url_tech_stack)
- What's the stack? (CDN, CMS, framework, hosting)
- Version exposure? (outdated? known CVEs?)
- Architecture assessment (serverless vs traditional, static vs dynamic)

### 4. CONTENT & LINKS (sassy_url_links)
- Internal link structure (navigation makes sense?)
- External dependencies (fonts, analytics, third-party)
- Broken links or orphaned pages
- Anchor structure (proper in-page navigation?)

### 5. PRACTICALITY (the lens most audits miss)
- Does the site accomplish its PURPOSE?
- Is the value proposition clear within 5 seconds?
- Are CTAs visible and actionable?
- Would a customer trust this site enough to buy/hire?
- Mobile considerations (viewport, tap targets, load time)
- Is contact info easy to find?

### Report Format:
Grade each lens (A-F), then overall assessment with prioritized action items.
Don't list what's fine — focus on what needs fixing, ordered by impact.
""",
    )

    register_hook(
        name="web_recon",
        module="web_inspector",
        description="Technology reconnaissance — discover what a site runs on",
        triggers=["what tech", "tech stack", "what's running", "what framework", "recon site", "scan website"],
        instructions="""
## Web Technology Reconnaissance Playbook

### Tools in order:
1. sassy_url_tech_stack — CDN, CMS, framework detection from headers + HTML
2. sassy_url_headers — server headers, security posture, infrastructure clues
3. sassy_url_links — external deps reveal CDN, font providers, analytics
4. sassy_url_performance — compression type, caching strategy, hosting quality
5. sassy_http — raw request to check specific endpoints (/robots.txt, /sitemap.xml, /.well-known/)

### What to look for:
- Server header → hosting platform
- X-Powered-By → framework/language
- CSP header → third-party services in use
- Link tags → CMS indicators (wp-content, _next, etc.)
- Script sources → analytics, A/B testing, chat widgets
""",
    )

try:
    _register_hooks()
except Exception:
    pass


def register(server):

    @server.tool()
    async def sassy_url_headers(url: str, follow_redirects: bool = True) -> dict[str, Any]:
        """Fetch and analyze HTTP security headers for a URL.

        Checks HSTS, CSP, X-Frame-Options, X-Content-Type-Options,
        Referrer-Policy, Permissions-Policy, COOP, CORP, X-XSS-Protection.
        Returns a security grade (A+ to F) and recommendations.
        """
        ok, err = _validate_url(url)
        if not ok:
            return {"error": err}
        try:
            import httpx  # noqa: F401 - availability probe; client comes from safe_async_client
        except ImportError:
            import urllib.request
            try:
                req = urllib.request.Request(url, method="HEAD")
                req.add_header("User-Agent", "SassyMCP-WebInspector/1.0")
                # urllib blocks; this tool is async, so inline it would stall the
                # event loop (and every other session) for up to the timeout.
                resp = await asyncio.to_thread(safe_urlopen, req, timeout=10)
                headers = dict(resp.headers)
                status = resp.status
            except Exception as e:
                return {"error": str(e)}
        else:
            try:
                async with safe_async_client(follow_redirects=follow_redirects, timeout=15) as client:
                    resp = await client.head(url, headers={"User-Agent": "SassyMCP-WebInspector/1.0"})
                    headers = dict(resp.headers)
                    status = resp.status_code
            except Exception as e:
                return {"error": str(e)}

        checks = {
            "strict-transport-security": {"present": False, "header": "HSTS", "severity": "high"},
            "content-security-policy": {"present": False, "header": "CSP", "severity": "high"},
            "x-frame-options": {"present": False, "header": "X-Frame-Options", "severity": "medium"},
            "x-content-type-options": {"present": False, "header": "X-Content-Type-Options", "severity": "medium"},
            "referrer-policy": {"present": False, "header": "Referrer-Policy", "severity": "medium"},
            "permissions-policy": {"present": False, "header": "Permissions-Policy", "severity": "low"},
            "x-xss-protection": {"present": False, "header": "X-XSS-Protection", "severity": "low"},
            "cross-origin-opener-policy": {"present": False, "header": "COOP", "severity": "low"},
            "cross-origin-resource-policy": {"present": False, "header": "CORP", "severity": "low"},
        }

        headers_lower = {k.lower(): v for k, v in headers.items()}
        for key, check in checks.items():
            if key in headers_lower:
                check["present"] = True
                check["value"] = headers_lower[key]

        total = len(checks)
        present = sum(1 for c in checks.values() if c["present"])
        high_missing = [c["header"] for c in checks.values() if not c["present"] and c["severity"] == "high"]
        medium_missing = [c["header"] for c in checks.values() if not c["present"] and c["severity"] == "medium"]

        if present == total: grade = "A+"
        elif present >= total - 1 and not high_missing: grade = "A"
        elif not high_missing: grade = "B"
        elif len(high_missing) == 1: grade = "C"
        else: grade = "D" if present > 2 else "F"

        recommendations = []
        if "HSTS" in high_missing:
            recommendations.append("Add Strict-Transport-Security header (max-age=31536000; includeSubDomains)")
        if "CSP" in high_missing:
            recommendations.append("Add Content-Security-Policy header to prevent XSS")
        for h in medium_missing:
            recommendations.append(f"Add {h} header")

        leaks = {}
        for lh in ["server", "x-powered-by", "x-aspnet-version", "x-generator"]:
            if lh in headers_lower:
                leaks[lh] = headers_lower[lh]
        if leaks:
            recommendations.append(f"Remove server info headers: {', '.join(leaks.keys())}")

        return {
            "url": url, "status": status, "grade": grade, "score": f"{present}/{total}",
            "headers": {c["header"]: {"present": c["present"], "value": c.get("value"), "severity": c["severity"]} for c in checks.values()},
            "server_leaks": leaks or None, "recommendations": recommendations,
        }

    @server.tool()
    def sassy_url_screenshot(url: str, width: int = 1280, height: int = 720, full_page: bool = False, save_path: str = "") -> dict[str, Any]:
        """Screenshot a URL via headless Chrome or Playwright. Returns base64 JPEG."""
        import base64
        import io
        ok_url, err_url = _validate_url(url)
        if not ok_url:
            return {"error": err_url}
        if save_path:
            ok_p, err_p = _validate_path(save_path)
            if not ok_p:
                return {"error": err_p}
            prot, reason = _is_protected_path(Path(save_path).absolute())
            if prot:
                return {"error": f"Refused: save_path is protected ({reason})"}
        if save_path:
            save = save_path
        else:
            # A unique file, created 0600 by mkstemp. The old fixed name in
            # the shared temp dir let two calls overwrite each other and let
            # another local user pre-plant a symlink at that path.
            fd, save = tempfile.mkstemp(prefix="sassymcp_url_screenshot_", suffix=".png")
            os.close(fd)

        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page(viewport={"width": width, "height": height})
                page.goto(url, wait_until="networkidle", timeout=30000)
                page.screenshot(path=save, full_page=full_page)
                browser.close()
            from PIL import Image
            img = Image.open(save)
            buf = io.BytesIO()
            img.convert("RGB").save(buf, format="JPEG", quality=75, optimize=True)
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            return {"image_base64": b64, "format": "jpeg", "size": list(img.size), "bytes": len(buf.getvalue()), "saved_to": save, "method": "playwright"}
        except ImportError:
            import sys as _sys
            if getattr(_sys, "frozen", False):
                _pw_err = "playwright not bundled in sassymcp.exe (keeps the binary lean). Falling back to Chrome CLI. For full playwright support, run from source: uv sync && uv pip install playwright && playwright install chromium."
            else:
                _pw_err = "playwright not installed. Install: pip install playwright && playwright install chromium"
        except Exception as e:
            _pw_err = str(e)

        try:
            chrome_paths = [r"C:\Program Files\Google\Chrome\Application\chrome.exe", r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe", "chrome", "chromium"]
            chrome = None
            for cp in chrome_paths:
                try:
                    # check=False: this is a probe — a non-zero exit just means
                    # "not this binary", handled by the except/continue below.
                    subprocess.run([cp, "--version"], stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=False)
                    chrome = cp
                    break
                except Exception: continue
            if not chrome:
                return {"error": f"No screenshot backend. Playwright: {_pw_err}. Chrome/Chromium: not found."}
            cmd = [chrome, "--headless", "--disable-gpu", "--no-sandbox", f"--window-size={width},{height}", f"--screenshot={save}", url]
            # check=False: headless Chrome can exit non-zero and still have
            # written the screenshot; success is decided by the file existing.
            subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=30, check=False)
            # Size, not existence: the unique temp file already exists (empty).
            if Path(save).exists() and Path(save).stat().st_size > 0:
                from PIL import Image
                img = Image.open(save)
                buf = io.BytesIO()
                img.convert("RGB").save(buf, format="JPEG", quality=75, optimize=True)
                b64 = base64.b64encode(buf.getvalue()).decode("ascii")
                return {"image_base64": b64, "format": "jpeg", "size": list(img.size), "bytes": len(buf.getvalue()), "saved_to": save, "method": "chrome-headless"}
            return {"error": "Chrome screenshot failed"}
        except Exception as e:
            return {"error": str(e)}

    @server.tool()
    async def sassy_url_tech_stack(url: str) -> dict[str, Any]:
        """Detect technology stack from HTTP headers and HTML (CDN, CMS, framework, analytics)."""
        ok, err = _validate_url(url)
        if not ok:
            return {"error": err}
        try:
            headers, raw, _trunc, enc = await _get_capped(url, 15, max_bytes=200_000)
            body = _decode(raw, enc)[:50000]
        except ImportError:
            import urllib.request
            req = urllib.request.Request(url); req.add_header("User-Agent", "SassyMCP-WebInspector/1.0")

            def _blocking_fetch() -> tuple[dict, str]:
                # Both the connect and the body read block - do them together on
                # the worker thread rather than hopping back to the loop between.
                with safe_urlopen(req, timeout=15) as r:
                    return ({k.lower(): v for k, v in r.headers.items()},
                            r.read(50000).decode("utf-8", errors="replace"))

            headers, body = await asyncio.to_thread(_blocking_fetch)

        d = {}
        if "server" in headers: d["server"] = headers["server"]
        if "cf-ray" in headers or "cf-cache-status" in headers: d["cdn"] = "Cloudflare"
        elif "x-vercel" in headers or "x-vercel-id" in headers: d["cdn"] = "Vercel"
        elif "x-netlify" in headers: d["cdn"] = "Netlify"
        bl = body.lower()
        if "wp-content" in bl: d["cms"] = "WordPress"
        elif "shopify" in bl: d["cms"] = "Shopify"
        if "__next" in bl or "_next/static" in bl: d["framework"] = "Next.js"
        elif "__nuxt" in bl: d["framework"] = "Nuxt.js"
        elif "ng-version" in bl: d["framework"] = "Angular"
        analytics = []
        if "google-analytics.com" in bl or "gtag" in bl: analytics.append("Google Analytics")
        if "cloudflareinsights.com" in bl: analytics.append("Cloudflare Web Analytics")
        if "plausible.io" in bl: analytics.append("Plausible")
        if analytics: d["analytics"] = analytics
        if "x-powered-by" in headers: d["x_powered_by"] = headers["x-powered-by"]
        if "strict-transport-security" in headers: d["hsts"] = True
        return {"url": url, "detected": d}

    @server.tool()
    async def sassy_url_links(url: str, external_only: bool = False) -> dict[str, Any]:
        """Extract all links from a URL. Useful for site auditing and SEO."""
        import re
        from urllib.parse import urljoin, urlparse
        ok, err = _validate_url(url)
        if not ok:
            return {"error": err}
        try:
            _hdrs, raw, truncated, enc = await _get_capped(url, 15)
            body = _decode(raw, enc)
        except ImportError:
            import urllib.request
            req = urllib.request.Request(url); req.add_header("User-Agent", "SassyMCP-WebInspector/1.0")

            def _blocking_body() -> str:
                with safe_urlopen(req, timeout=15) as r:
                    return r.read(_MAX_BODY_BYTES + 1).decode("utf-8", errors="replace")

            body = await asyncio.to_thread(_blocking_body)
            truncated = len(body.encode("utf-8", errors="replace")) > _MAX_BODY_BYTES

        matches = re.findall(r'href=["\']([^"\']+)["\']', body, re.IGNORECASE)
        base_domain = urlparse(url).netloc.lower()
        links = {"internal": [], "external": [], "resources": [], "anchors": []}
        seen = set()
        for href in matches:
            if href in seen: continue
            seen.add(href)
            if href.startswith("#"): links["anchors"].append(href); continue
            if href.startswith(("mailto:", "tel:")): continue
            full = urljoin(url, href); parsed = urlparse(full)
            if parsed.path.endswith((".css",".js",".png",".jpg",".svg",".ico",".woff",".woff2")): links["resources"].append(full)
            elif parsed.netloc.lower() == base_domain or not parsed.netloc: links["internal"].append(full)
            else: links["external"].append(full)
        result = {"url": url, "total_links": len(links["internal"]) + len(links["external"]), "internal": len(links["internal"]), "external": len(links["external"]), "resources": len(links["resources"])}
        result["links"] = links["external"] if external_only else links
        if truncated:
            result["truncated"] = f"page exceeded {_MAX_BODY_BYTES} bytes; only the first part was scanned"
        return result

    @server.tool()
    async def sassy_url_performance(url: str) -> dict[str, Any]:
        """Quick performance check: response time, page size, compression, caching."""
        import re
        import time as t
        ok, err = _validate_url(url)
        if not ok:
            return {"error": err}
        try:
            start = t.monotonic()
            headers, body, truncated, _enc = await _get_capped(url, 30)
            elapsed = t.monotonic() - start
        except ImportError:
            import urllib.request
            req = urllib.request.Request(url); req.add_header("User-Agent", "SassyMCP-WebInspector/1.0")

            def _blocking_timed() -> tuple[float, dict, bytes]:
                # Time the fetch inside the thread so the measurement covers the
                # request only, not the scheduling delay of the thread hop.
                s = t.monotonic()
                with safe_urlopen(req, timeout=30) as r:
                    hdrs = {k.lower(): v for k, v in r.headers.items()}
                    payload = r.read(_MAX_BODY_BYTES + 1)
                return t.monotonic() - s, hdrs, payload

            elapsed, headers, body = await asyncio.to_thread(_blocking_timed)
            truncated = len(body) > _MAX_BODY_BYTES
            body = body[:_MAX_BODY_BYTES]
        return {
            "url": url, "response_time_ms": round(elapsed * 1000),
            "page_size_bytes": len(body), "page_size_kb": round(len(body) / 1024, 1),
            # True when the body hit the read cap: sizes above are then a floor.
            "size_truncated": truncated,
            "compressed": "content-encoding" in headers,
            "compression": headers.get("content-encoding", "none"),
            "cache_control": headers.get("cache-control", "none"),
            "external_resources": len(re.findall(r'(?:src|href)=["\']https?://', body.decode("utf-8", errors="replace"))),
            "content_type": headers.get("content-type", "unknown"),
        }
