"""Unit tests for rolling text-only session debug logs (past N sessions, privacy, concurrency)."""

from __future__ import annotations

import threading
from pathlib import Path

from local_skydive.session_log import SessionLogStore, list_session_logs


def test_session_log_retains_newest_ten_sessions_and_flushes_with_footer(tmp_path: Path) -> None:
    created: list[Path] = []
    for idx in range(15):
        store = SessionLogStore(
            log_dir=tmp_path,
            max_sessions=10,
            enabled=True,
            session_metadata={"session_index": idx, "profile": "qwen4-35b-a3b"},
        )
        assert store.enabled is True
        assert store.path is not None
        store.write("LOG", f"Entry for session {idx}")
        # Immediately flushed before close() so crash logs are preserved
        pre_close_text = store.path.read_text(encoding="utf-8")
        assert f"Entry for session {idx}" in pre_close_text
        assert "=== Local Skydive Session Log ===" in pre_close_text
        store.close()
        post_close_text = store.path.read_text(encoding="utf-8")
        assert "=== Session Ended" in post_close_text
        created.append(store.path)

    remaining = list_session_logs(tmp_path)
    assert len(remaining) == 10
    # Oldest 5 were pruned; newest 10 remain
    remaining_names = {p.name for p in remaining}
    for old_path in created[:5]:
        assert old_path.name not in remaining_names
    for kept_path in created[5:]:
        assert kept_path.name in remaining_names


def test_session_log_redacts_media_uris_handles_concurrency_and_disabled_mode(tmp_path: Path) -> None:
    # 1. Disabled mode creates zero files
    disabled = SessionLogStore(log_dir=tmp_path / "disabled", max_sessions=10, enabled=False)
    disabled.write("LOG", "should not be written")
    disabled.close()
    assert disabled.path is None
    assert not (tmp_path / "disabled").exists()

    # 2. Privacy invariant: inline base64 image/audio URIs are redacted in both header and body
    media_img = "data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAAAQABAAD=="
    media_aud = "data:audio/wav;base64,UklGRiQAAABXQVZFZm10IBAAAA=="
    with SessionLogStore(
        log_dir=tmp_path / "active",
        max_sessions=10,
        session_metadata={"leak_check": f"img={media_img}"},
    ) as store:
        assert store.path is not None
        store.write("DEBUG", f"frame={media_img} audio={media_aud} clean=ok")

        # Concurrent writes from 6 threads must never interleave partially or raise
        def _worker(tid: int) -> None:
            for j in range(15):
                store.write("LOG", f"thread={tid} msg={j}")

        threads = [threading.Thread(target=_worker, args=(t,)) for t in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    content = store.path.read_text(encoding="utf-8")
    assert "/9j/4AAQSkZJRg" not in content
    assert "UklGRiQAAABXQVZF" not in content
    assert content.count("[redacted-media-uri]") >= 3
    assert "clean=ok" in content
    assert "entries=91" in content
