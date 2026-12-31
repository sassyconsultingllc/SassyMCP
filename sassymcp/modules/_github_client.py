# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""SassyMCP GitHub Client - Shared HTTP client for GitHub API.

Handles authentication, rate limiting, retries, and proper SHA management.
Used by both github_ops (full) and github_quick (lean) modules.

Requires GITHUB_TOKEN env var or GITHUB_PERSONAL_ACCESS_TOKEN.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Any
from urllib.parse import quote, unquote

from sassymcp import __version__

logger = logging.getLogger("sassymcp.github")

try:
    import httpx
except ImportError:
    httpx = None  # type: ignore


class GitHubAPIError(Exception):
    """GitHub API error with status code and message."""

    def __init__(self, status: int, message: str, url: str = ""):
        self.status = status
        self.url = url
        super().__init__(f"GitHub API {status}: {message} [{url}]")


# GitHub owner/repo names: letters, digits, '_', '-', '.'. Validated
# centrally in request() so all ~86 tools get it without per-call-site
# edits (audit: "owner/repo unvalidated"). A fabricated 400-style
# GitHubAPIError is raised so every existing `except GitHubAPIError`
# handler returns the clean error string.
_OWNER_REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.\-]+$")
_REPOS_PATH = re.compile(r"^/?repos/([^/]+)/([^/]+?)(?:/|$)")


def _safe_api_path(path: str) -> str:
    """Encode each path segment and refuse dot segments.

    Tool arguments (branch, label name, tag, file path, gist id, thread id,
    team slug...) are interpolated into the path with f-strings. Without this,
    an argument like "../../../user/repos" or "x/../../.." walks the request to
    a different endpoint with the same verb and token, e.g. turning
    remove_branch_protection (DELETE) into DELETE /repos/{owner}/{repo}.
    '?' and '#' are encoded so they can't inject a query string either.
    """
    if path.startswith("http"):
        return path
    out = []
    for seg in path.lstrip("/").split("/"):
        raw = unquote(seg)
        if raw in (".", ".."):
            raise GitHubAPIError(400, f"invalid path segment {raw!r}", path)
        if any(ord(c) < 0x20 or ord(c) == 0x7F for c in raw):
            raise GitHubAPIError(400, "control characters in path", path)
        out.append(quote(raw, safe="@:!$&'()*+,;=-._~"))
    return "/".join(out)


def _validate_owner_repo(path: str) -> None:
    """Reject owner/repo segments outside the safe charset.

    Skips full URLs (not our path space) and paths that don't start with
    repos/{owner}/{repo} (e.g. /user, /search/*, GraphQL).
    """
    if path.startswith("http"):
        return
    m = _REPOS_PATH.match(path)
    if not m:
        return
    owner, repo = m.group(1), m.group(2)
    for label, value in (("owner", owner), ("repo", repo)):
        if not _OWNER_REPO_PATTERN.match(value):
            raise GitHubAPIError(
                400,
                f"invalid {label} {value!r}: only letters, digits, '_', '-', '.' allowed",
                path,
            )


# A token saved through the setup wizard lives here, not in os.environ: an
# environment variable is inherited by every process the server spawns
# (shell tools, ssh, adb, browsers). The environment is still READ, for a
# token the user exported themselves.
_session_token: str | None = None


def current_token() -> str:
    """The token to use now: wizard-saved first, else the environment."""
    return (_session_token
            or os.environ.get("GITHUB_TOKEN")
            or os.environ.get("GITHUB_PERSONAL_ACCESS_TOKEN")
            or "")


def set_token(token: str | None) -> None:
    """Use `token` for this process (None: back to the environment) and drop
    the cached client so the next call authenticates with it."""
    global _session_token
    _session_token = token or None
    _drop_client()


class GitHubClient:
    """Async GitHub REST API client with retry logic and rate-limit awareness."""

    BASE = "https://api.github.com"

    def __init__(self):
        if httpx is None:
            raise RuntimeError("httpx not installed. Install with: pip install httpx")
        token = current_token()
        if not token:
            raise RuntimeError("Set GITHUB_TOKEN or GITHUB_PERSONAL_ACCESS_TOKEN env var")
        self._token = token
        self._headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": f"SassyMCP/{__version__}",
        }
        self._client: httpx.AsyncClient | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                headers=self._headers,
                timeout=httpx.Timeout(30.0, connect=10.0),
                follow_redirects=True,
            )
        return self._client

    async def request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        params: dict | None = None,
        retries: int = 3,
    ) -> httpx.Response:
        """Make an authenticated GitHub API request with retry + rate-limit handling."""
        _validate_owner_repo(path)
        path = _safe_api_path(path)
        client = await self._get_client()
        url = f"{self.BASE}/{path.lstrip('/')}" if not path.startswith("http") else path

        for attempt in range(retries):
            try:
                resp = await client.request(method, url, json=json_body, params=params)

                # Rate limit handling
                remaining = resp.headers.get("X-RateLimit-Remaining")
                if remaining and int(remaining) < 10:
                    logger.warning(f"GitHub rate limit low: {remaining} remaining")

                if resp.status_code == 403 and "rate limit" in resp.text.lower():
                    import time as _time
                    reset = resp.headers.get("X-RateLimit-Reset")
                    wait = max(int(reset or 0) - int(_time.time()), 5)
                    logger.warning(f"Rate limited, waiting {wait}s")
                    await asyncio.sleep(min(wait, 60))
                    continue

                # Retry on server errors
                if resp.status_code >= 500 and attempt < retries - 1:
                    wait = 2 ** attempt
                    logger.warning(f"GitHub {resp.status_code}, retry {attempt + 1} in {wait}s")
                    await asyncio.sleep(wait)
                    continue

                return resp

            except httpx.TransportError as e:
                if attempt < retries - 1:
                    await asyncio.sleep(2 ** attempt)
                    continue
                raise GitHubAPIError(0, str(e), url) from e

        return resp  # type: ignore

    async def get(self, path: str, **kw) -> httpx.Response:
        return await self.request("GET", path, **kw)

    async def post(self, path: str, **kw) -> httpx.Response:
        return await self.request("POST", path, **kw)

    async def put(self, path: str, **kw) -> httpx.Response:
        return await self.request("PUT", path, **kw)

    async def patch(self, path: str, **kw) -> httpx.Response:
        return await self.request("PATCH", path, **kw)

    async def delete(self, path: str, **kw) -> httpx.Response:
        return await self.request("DELETE", path, **kw)

    def _check(self, resp: httpx.Response, context: str = "") -> dict | list | str:
        """Check response status, return parsed JSON or text."""
        if resp.status_code >= 400:
            try:
                body = resp.json()
                msg = body.get("message", resp.text[:500])
            except Exception:
                msg = resp.text[:500]
            raise GitHubAPIError(resp.status_code, f"{context}: {msg}", str(resp.url))
        try:
            return resp.json()
        except Exception:
            return resp.text

    # -- Helpers used by tools --

    async def get_file_sha(self, owner: str, repo: str, path: str, branch: str = "") -> str | None:
        """Get the real blob SHA for a file (not ETag). Returns None if file doesn't exist."""
        params = {"ref": branch} if branch else {}
        resp = await self.get(f"repos/{owner}/{repo}/contents/{path}", params=params)
        if resp.status_code == 404:
            return None
        data = self._check(resp, f"get SHA for {path}")
        if isinstance(data, dict):
            return data.get("sha")
        return None

    async def push_files_atomic(
        self,
        owner: str,
        repo: str,
        branch: str,
        files: list[dict[str, str]],
        message: str,
    ) -> dict:
        """Push multiple files in a single atomic commit via Git Data API.

        files: list of {"path": "...", "content": "..."}
        Returns the updated ref object.
        """
        # 1. Get branch ref
        ref_resp = await self.get(f"repos/{owner}/{repo}/git/refs/heads/{branch}")
        ref_data = self._check(ref_resp, "get branch ref")
        base_sha = ref_data["object"]["sha"]

        # 2. Get base commit to find tree SHA
        commit_resp = await self.get(f"repos/{owner}/{repo}/git/commits/{base_sha}")
        commit_data = self._check(commit_resp, "get base commit")
        base_tree_sha = commit_data["tree"]["sha"]

        # 3. Create tree entries
        tree_entries = []
        for f in files:
            tree_entries.append({
                "path": f["path"],
                "mode": "100644",
                "type": "blob",
                "content": f["content"],
            })

        tree_resp = await self.post(
            f"repos/{owner}/{repo}/git/trees",
            json_body={"base_tree": base_tree_sha, "tree": tree_entries},
        )
        tree_data = self._check(tree_resp, "create tree")

        # 4. Create commit
        commit_resp = await self.post(
            f"repos/{owner}/{repo}/git/commits",
            json_body={
                "message": message,
                "tree": tree_data["sha"],
                "parents": [base_sha],
            },
        )
        new_commit = self._check(commit_resp, "create commit")

        # 5. Update ref
        update_resp = await self.patch(
            f"repos/{owner}/{repo}/git/refs/heads/{branch}",
            json_body={"sha": new_commit["sha"]},
        )
        return self._check(update_resp, "update ref")


# Module-level singleton
_client: GitHubClient | None = None


def _drop_client() -> None:
    """Forget the singleton, closing its connection pool when a loop is running."""
    global _client
    old, _client = _client, None
    http = getattr(old, "_client", None)
    if http is not None and not http.is_closed:
        try:
            import asyncio
            asyncio.get_running_loop().create_task(http.aclose())
        except RuntimeError:
            pass  # no running loop: the pool is released when collected


def get_client() -> GitHubClient:
    """Get or create the shared GitHubClient singleton.

    Rebuilt whenever the effective token changed (wizard save, or the
    env var replaced), so a rotated token is used on the very next call
    instead of the revoked one until restart.
    """
    global _client
    if _client is not None and _client._token != current_token():
        _drop_client()
    if _client is None:
        _client = GitHubClient()
    return _client
