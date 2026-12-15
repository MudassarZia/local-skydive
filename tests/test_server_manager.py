"""Unit tests for hardware-tuned llama-server command generation and VLM payloads."""

from __future__ import annotations

import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from local_skydive.agent.prompts import build_system_prompt
from local_skydive.backend.server_manager import (
    build_llama_server_command,
    resolve_vram_adapted_profile,
)
from local_skydive.backend.vlm_client import VLMClient
from local_skydive.config import (
    AppConfig,
    load_user_preferences,
    save_user_preferences,
)
from local_skydive.models import InteractionMode


def test_qwen4_command_includes_nvme_engram_and_mtp_flags() -> None:
    cfg = AppConfig(active_profile="qwen4-35b-a3b")
    cmd = build_llama_server_command(
        Path("C:/bin/llama-server.exe"),
        cfg.current_profile,
        host="127.0.0.1",
        port=8092,
        root=Path("C:/proj"),
    )
    joined = " ".join(cmd)
    assert "--mmproj" in cmd
    assert "--load-mode" in cmd and "mmap" in cmd
    assert "--lazy-mode" in cmd and "on" in cmd
    assert "-ot" in cmd and "per_layer_token_embd=CPU" in cmd
    assert "--spec-type" in cmd and "draft-mtp" in cmd
    assert "--spec-draft-n-max" in cmd and "2" in cmd
    assert "--flash-attn" in cmd
    assert "-ctk" in cmd and "q8_0" in cmd
    assert "Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf" in joined


def test_qwen35_command_and_payload_reasoning_controls() -> None:
    cfg = AppConfig(active_profile="qwen3.5-9b-fast")
    cmd = build_llama_server_command(
        Path("C:/bin/llama-server.exe"),
        cfg.current_profile,
        root=Path("C:/proj"),
    )
    assert "--mmproj" in cmd
    assert "--spec-type" not in cmd
    assert "--lazy-mode" not in cmd

    client = VLMClient(cfg)
    p35 = client.build_payload([{"role": "user", "content": "hi"}])
    assert p35["chat_template_kwargs"] == {"enable_thinking": False}

    p4_think = client.build_payload(
        [{"role": "user", "content": "hi"}],
        profile=cfg.profiles["qwen4-35b-a3b-think"],
    )
    assert p4_think["chat_template_kwargs"] == {
        "enable_thinking": True,
        "reasoning_effort": "low",
    }


def test_split_gguf_is_installed_checks_all_splits_and_mmproj(tmp_path: Path) -> None:
    cfg = AppConfig(active_profile="qwen4-35b-a3b")
    prof = cfg.current_profile
    q4_dir = tmp_path / "models" / "qwen4-35b-a3b-ud-iq2-xxs"
    q4_dir.mkdir(parents=True)

    # Missing everything
    assert prof.is_installed(tmp_path) is False

    # Only split 1 + mmproj -> still False because split 2 (engram) is missing!
    (q4_dir / "Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf").write_bytes(b"a")
    (q4_dir / "mmproj-BF16.gguf").write_bytes(b"b")
    assert prof.is_installed(tmp_path) is False

    # Add split 2 -> now True!
    (q4_dir / "Qwen4-35B-A3B-UD-IQ2_XXS-00002-of-00002.gguf").write_bytes(b"c")
    assert prof.is_installed(tmp_path) is True


def test_vram_adaptive_tuning_for_qwen4() -> None:
    cfg = AppConfig(active_profile="qwen4-35b-a3b")
    prof = cfg.current_profile

    # Plenty of free VRAM -> untouched
    p_ok, notes_ok = resolve_vram_adapted_profile(prof, free_vram_mb=14200)
    assert p_ok.no_mmproj_offload is False
    assert p_ok.ctx_size == 16384
    assert notes_ok == []

    # Tight headroom (<13400 MiB) -> CPU mmproj offload
    p_tight, notes_tight = resolve_vram_adapted_profile(prof, free_vram_mb=13000)
    assert p_tight.no_mmproj_offload is True
    assert p_tight.ctx_size == 16384
    assert len(notes_tight) == 1

    # Very tight headroom (<12200 MiB) -> CPU mmproj + 8192 ctx
    p_very, notes_very = resolve_vram_adapted_profile(prof, free_vram_mb=11500)
    assert p_very.no_mmproj_offload is True
    assert p_very.ctx_size == 8192
    assert len(notes_very) == 2


def test_vlm_client_cancels_immediately_during_blocking_prefill() -> None:
    unblock = threading.Event()

    class _SlowPrefillHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            # Simulate a 5-second vision prefill before sending any headers/tokens
            unblock.wait(timeout=5.0)
            try:
                self.send_response(200)
                self.end_headers()
            except Exception:
                pass

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = HTTPServer(("127.0.0.1", 0), _SlowPrefillHandler)
    port = srv.server_address[1]
    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()
    try:
        cfg = AppConfig(active_profile="qwen4-35b-a3b", server_port=port)
        client = VLMClient(cfg)
        cancel_ev = threading.Event()
        threading.Timer(0.12, cancel_ev.set).start()

        t0 = time.perf_counter()
        res = client.complete_streaming(
            [{"role": "user", "content": "hi"}],
            cancel_event=cancel_ev,
            timeout_s=10.0,
        )
        elapsed = time.perf_counter() - t0
        assert res.cancelled is True
        assert elapsed < 1.0
    finally:
        unblock.set()
        srv.shutdown()
        srv.server_close()


def test_user_preferences_persistence_and_custom_instructions(tmp_path: Path) -> None:
    settings_file = tmp_path / "settings.json"
    cfg1 = AppConfig(active_profile="qwen3.5-9b-fast", custom_instructions="Always prefer Chrome.")
    cfg1.control.speed_mode = "fastest"
    cfg1.control.pointer_speed = 2.2
    cfg1.safety.block_terminals = False
    cfg1.voice.tts_enabled = False
    assert save_user_preferences(cfg1, settings_file) is True

    cfg2 = AppConfig()
    assert load_user_preferences(cfg2, settings_file) is True
    assert cfg2.active_profile == "qwen3.5-9b-fast"
    assert cfg2.control.speed_mode == "fastest"
    assert cfg2.control.pointer_speed == 2.2
    assert cfg2.safety.block_terminals is False
    assert cfg2.voice.tts_enabled is False
    assert cfg2.custom_instructions == "Always prefer Chrome."

    # Verify VLMClient enables prompt prefix caching on llama-server for fast TTFT
    payload = VLMClient(cfg2).build_payload([{"role": "user", "content": "hi"}])
    assert payload.get("cache_prompt") is True

    prompt = build_system_prompt(InteractionMode.ACT, custom_instructions=cfg2.custom_instructions)
    assert "Always prefer Chrome." in prompt

