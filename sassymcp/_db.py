# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Multi-process-safe SQLite connection helper for SassyMCP.

Every SassyMCP SQLite database lives in ~/.sassymcp/ (or $SASSYMCP_HOME).
Multiple sassymcp.exe processes — one per connected MCP client — write to
these DBs concurrently. WAL mode + a generous busy_timeout makes that
safe; without them you get 'database is locked' errors and partial writes.

Pragmas applied:
  journal_mode = WAL          concurrent readers + one writer, no blocking
  synchronous  = NORMAL       fsync on checkpoint only — recommended pair for WAL
  busy_timeout = 5000 ms      writer waits up to 5s for the lock instead of erroring
  timeout      = 5.0 s        connect-time wait to open the file (sqlite3.connect arg,
                              not a pragma — distinct from busy_timeout above)

WAL leaves '<db>-wal' and '<db>-shm' sidecar files alongside the main DB.
This is expected. Webview readers (sub-project #5) must keep both visible.
"""
from __future__ import annotations

import random
import sqlite3
import time
from pathlib import Path

# Switching a fresh DB to WAL needs an exclusive lock, and SQLite does not
# always run the busy handler for that step: when several processes open a
# brand-new DB at once, PRAGMA journal_mode=WAL can raise "database is
# locked" immediately despite busy_timeout (seen in CI on
# test_mixed_workload_stress). Retry it with jittered backoff for about the
# same budget as busy_timeout.
_WAL_RETRY_BUDGET_S = 5.0


def open_db(path: Path, *, check_same_thread: bool = False) -> sqlite3.Connection:
    """Open a SassyMCP SQLite DB with multi-process-safe pragmas."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=check_same_thread, timeout=5.0)
    # busy_timeout MUST be set before journal_mode=WAL: concurrent first-open
    # of a new DB races on the WAL conversion, and without a wait the pragma
    # itself raises "database is locked".
    conn.execute("PRAGMA busy_timeout=5000")
    actual_mode = _set_wal(conn)
    if actual_mode.lower() != "wal":
        conn.close()
        raise RuntimeError(
            f"open_db: WAL journal mode rejected for {path!r}; got {actual_mode!r}. "
            "WAL is required for multi-process safety; refusing to return a non-WAL connection."
        )
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def _set_wal(conn: sqlite3.Connection) -> str:
    deadline = time.monotonic() + _WAL_RETRY_BUDGET_S
    delay = 0.01
    while True:
        try:
            return conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        except sqlite3.OperationalError as e:
            msg = str(e).lower()
            if ("locked" not in msg and "busy" not in msg) or time.monotonic() >= deadline:
                conn.close()
                raise
            time.sleep(delay + random.uniform(0, delay))
            delay = min(delay * 2, 0.25)
