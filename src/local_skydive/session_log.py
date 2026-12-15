"""Rolling text-only session debug logger retaining the past N sessions on disk.

Privacy invariant:
- Strictly persists structured text/event metadata only (never screenshots, frames, or audio).
- Strips any accidental inline `data:image/...` or `data:audio/...` payloads defensively.
- Automatically prunes the oldest `session_*.log` files so at most `max_sessions` (default 10)
  files remain on disk.
"""

from __future__ import annotations

import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import TextIO

from local_skydive.config import default_logs_dir

_SESSION_GLOB = "session_*.log"
_MEDIA_URI_RE = re.compile(r"data:(?:image|audio|video)/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=]+", re.IGNORECASE)

_seq_lock = threading.Lock()
_seq_counter = 0


def _next_session_seq() -> int:
    global _seq_counter
    with _seq_lock:
        _seq_counter += 1
        return _seq_counter


def _sanitize_log_text(text: str) -> str:
    """Strip any accidental inline base64 media payloads while preserving clean text."""
    return _MEDIA_URI_RE.sub("[redacted-media-uri]", text or "")


def list_session_logs(log_dir: Path | None = None) -> list[Path]:
    """Return existing session log files sorted newest-first."""
    target_dir = log_dir or default_logs_dir()
    if not target_dir.exists():
        return []
    try:
        files = [p for p in target_dir.glob(_SESSION_GLOB) if p.is_file()]
    except OSError:
        return []
    # Filenames start with ISO-ordered YYYYMMDD_HHMMSS_uuuuuu_seq_pid so lexical order is chronological
    files.sort(key=lambda p: (p.name, p.stat().st_mtime_ns), reverse=True)
    return files


def prune_session_logs(log_dir: Path, *, max_sessions: int = 10, keep: Path | None = None) -> int:
    """Delete the oldest `session_*.log` files so at most `max_sessions` remain. Returns deleted count."""
    limit = max(1, int(max_sessions))
    if not log_dir.exists():
        return 0
    files = list_session_logs(log_dir)
    if len(files) <= limit:
        return 0

    keep_resolved = keep.resolve() if keep is not None else None
    deleted = 0
    # Iterate oldest-first (reverse of newest-first list)
    for candidate in reversed(files):
        if len(files) - deleted <= limit:
            break
        if keep_resolved is not None:
            try:
                if candidate.resolve() == keep_resolved:
                    continue
            except OSError:
                pass
        try:
            candidate.unlink()
            deleted += 1
        except OSError:
            continue
    return deleted


class SessionLogStore:
    """Thread-safe, immediately-flushed text debug logger for one Local Skydive session."""

    def __init__(
        self,
        log_dir: Path | None = None,
        *,
        max_sessions: int = 10,
        enabled: bool = True,
        session_metadata: dict[str, object] | None = None,
    ) -> None:
        self._log_dir = log_dir or default_logs_dir()
        self._max_sessions = max(1, int(max_sessions))
        self._enabled = bool(enabled)
        self._lock = threading.Lock()
        self._handle: TextIO | None = None
        self._path: Path | None = None
        self._started_mono = time.monotonic()
        self._line_count = 0
        self._closed = False

        if self._enabled:
            self._open_session_file(session_metadata or {})

    @property
    def enabled(self) -> bool:
        return self._enabled and self._handle is not None and not self._closed

    @property
    def log_dir(self) -> Path:
        return self._log_dir

    @property
    def path(self) -> Path | None:
        return self._path

    def _open_session_file(self, metadata: dict[str, object]) -> None:
        try:
            self._log_dir.mkdir(parents=True, exist_ok=True)
            now = datetime.now()
            seq = _next_session_seq()
            pid = os.getpid()
            fname = f"session_{now.strftime('%Y%m%d_%H%M%S_%f')}_{seq:04d}_{pid}.log"
            path = self._log_dir / fname
            handle = path.open("a", encoding="utf-8", errors="replace")
            self._path = path
            self._handle = handle

            header_lines = [
                "=== Local Skydive Session Log ===",
                f"started_at: {now.isoformat(timespec='milliseconds')}",
                f"pid: {pid}",
            ]
            for key, val in metadata.items():
                clean_val = _sanitize_log_text(str(val)).replace("\r", " ").replace("\n", " ")
                header_lines.append(f"{key}: {clean_val}")
            header_lines.append("=================================")
            handle.write("\n".join(header_lines) + "\n")
            handle.flush()

            prune_session_logs(self._log_dir, max_sessions=self._max_sessions, keep=path)
        except OSError:
            self._handle = None
            self._path = None

    def write(self, category: str, message: str) -> None:
        """Append one timestamped entry and flush immediately so crash logs are never lost."""
        if not self._enabled or self._closed:
            return
        cat = (category or "LOG").strip().upper()[:16] or "LOG"
        clean = _sanitize_log_text(message).replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
        if not clean:
            return
        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        lines = clean.split("\n")
        formatted = f"[{ts}] [{cat}] {lines[0]}"
        if len(lines) > 1:
            formatted += "\n" + "\n".join(f"  {line}" for line in lines[1:])
        formatted += "\n"

        with self._lock:
            if self._handle is None or self._closed:
                return
            try:
                self._handle.write(formatted)
                self._handle.flush()
                self._line_count += 1
            except OSError:
                pass

    def close(self) -> None:
        """Write a clean session footer and close the underlying file handle."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            handle = self._handle
            self._handle = None
            if handle is not None:
                try:
                    elapsed = max(0.0, time.monotonic() - self._started_mono)
                    ended = datetime.now().isoformat(timespec="milliseconds")
                    handle.write(
                        f"=== Session Ended ({ended}, duration={elapsed:.1f}s, entries={self._line_count}) ===\n"
                    )
                    handle.flush()
                except OSError:
                    pass
                try:
                    handle.close()
                except OSError:
                    pass

    def __enter__(self) -> SessionLogStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()
