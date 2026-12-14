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

