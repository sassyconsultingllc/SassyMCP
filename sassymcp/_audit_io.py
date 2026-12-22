# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# SPDX-License-Identifier: Apache-2.0
"""Single-writer-safe JSON-line append for the SassyMCP audit log.

Today every audit-log call does:

    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\\n")

Under concurrent processes on Windows, f.write() of a blob larger than
the OS internal buffer can interleave with another process's write — you
end up with `{"a":1,"b":` from one entry followed by `{"c":2}\\n{"d":3}\\n`
from another, and json.loads chokes when reading the log later.

Fix: serialise the whole entry into one bytes blob and emit it in a
single OS-level write that is guaranteed atomic w.r.t. other processes.

  POSIX: O_APPEND on the file descriptor. Linux holds the inode lock
         across the seek-to-end + write, making the operation atomic
         against other O_APPEND writers in practice. Formal POSIX only
         guarantees this for writes ≤ PIPE_BUF on pipes; the regular-file
         case is an implementation property of Linux (and most other
         POSIX kernels). For the audit-log workload (entries up to a
         few MB) this guarantee holds reliably.

  Windows: LockFileEx acquires a byte-range lock on a fixed byte
           (position 0) so every concurrent writer contends on the same
           lock. Locking at "current EOF" after an "ab" open does NOT
           serialize across processes: each process has its own view of
           EOF when opened, so the locks land on different bytes and
           never collide. Position 0 is fixed across processes — the
           lock IS the serialization point. The seek-to-end and write
           happen inside the critical section. Windows allows locking
           ranges beyond EOF, so this works on empty files.

Windows fsync asymmetry: the Windows branch calls os.fsync after every
write to guarantee durability of the audit entry. POSIX does not — recent
entries on POSIX may be in the page cache without being flushed if the
process crashes. This is intentional: Windows file caches can hold
seconds of writes before flushing, which is unacceptable for a forensic
audit log; Linux's writeback is more aggressive (~5s default) so the
asymmetry mostly manifests on Windows.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

# Windows lock: LockFileEx without LOCKFILE_FAIL_IMMEDIATELY blocks in the
# kernel until the byte-range lock is granted. The previous msvcrt approach
# polled LK_NBLCK 100 x 50 ms; under 8-process x fsync-per-write contention a
# writer could lose every poll and the entry was dropped (seen on GitHub's
# windows-latest runners in test_append_audit_no_interleaving_under_concurrent_load).
# A kernel wait has no poll window to lose. The lock is released on
# UnlockFileEx, on handle close, or when the process exits, so a crashed
# writer cannot wedge the others.
_LOCKFILE_EXCLUSIVE_LOCK = 0x2


def _win_lock_api():
    import ctypes
    from ctypes import wintypes

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    lock = k32.LockFileEx
    lock.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_OVERLAPPED),
    ]
    lock.restype = wintypes.BOOL
    unlock = k32.UnlockFileEx
    unlock.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, ctypes.POINTER(_OVERLAPPED),
    ]
    unlock.restype = wintypes.BOOL
    return ctypes, _OVERLAPPED, lock, unlock


def append_audit(path: Path, entry: dict[str, Any]) -> None:
    """Append `entry` as a single JSON line to `path` atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    blob = (json.dumps(entry) + "\n").encode("utf-8")

    if os.name == "nt":
        import msvcrt

        with open(path, "ab") as f:
            # Lock a single byte at a FIXED position (0) so every concurrent
            # writer contends on the same lock. Locking at the current EOF
            # would NOT serialize correctly: the lock position diverges from
            # the write position after the lock is acquired (write happens
            # at end-of-file, which moves; the lock stays where it was set),
            # so two locks taken at "EOF" can land on different bytes once
            # data is mid-flight. Position 0 is fixed across processes — the
            # lock IS the serialization point.
            #
            # Byte-range locks may lie beyond EOF, so this works on a
            # brand-new empty file.
            #
            # If LockFileEx itself fails (not contention: it waits), the
            # OSError propagates. The caller in audit.py wraps in try/except
            # OSError to drop the entry — better to drop than to write
            # unlocked (which would race with concurrent locked writes and
            # produce the interleaved-byte corruption this module exists to
            # prevent — it is not a graceful-degradation path).
            ctypes, overlapped_t, lock_file_ex, unlock_file_ex = _win_lock_api()
            handle = msvcrt.get_osfhandle(f.fileno())
            ov = overlapped_t()  # Offset 0: the fixed serialization byte
            if not lock_file_ex(handle, _LOCKFILE_EXCLUSIVE_LOCK, 0, 1, 0, ctypes.byref(ov)):
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                f.seek(0, 2)  # seek to end inside the critical section
                f.write(blob)
                f.flush()
                os.fsync(f.fileno())
            finally:
                unlock_file_ex(handle, 0, 1, 0, ctypes.byref(ov))
    else:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, blob)
        finally:
            os.close(fd)
