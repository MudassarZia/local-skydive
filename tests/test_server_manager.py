"""Unit tests for hardware-tuned llama-server command generation and VLM payloads."""

from __future__ import annotations

from pathlib import Path

from local_skydive.backend.server_manager import build_llama_server_command
from local_skydive.backend.vlm_client import VLMClient
from local_skydive.config import AppConfig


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
