"""Live hardware benchmark for Local Skydive profiles on RTX 5070 Ti (VRAM, TTFT, tok/s, JSON grounding)."""

from __future__ import annotations

import argparse
import json
import time

from local_skydive.agent.parser import parse_agent_turn
from local_skydive.agent.prompts import build_observation_user_message, build_system_prompt
from local_skydive.backend.server_manager import LocalServerManager, query_gpu_vram_mb
from local_skydive.backend.vlm_client import VLMClient
from local_skydive.config import AppConfig
from local_skydive.models import InteractionMode, WindowContext
from local_skydive.vision.capture import ScreenStream


def benchmark_profile(profile_id: str, port: int = 8095) -> dict[str, object]:
    config = AppConfig(active_profile=profile_id, server_port=port)
    prof = config.profiles[profile_id]
    if not prof.is_installed():
        return {"profile": profile_id, "status": "missing"}

    screen = ScreenStream(config.vision, prefer_dxgi=False)
    frame = screen.capture_once()
    data_url, img_size = frame.encode_jpeg_base64(
        max_width=config.vision.max_send_width,
        max_height=config.vision.max_send_height,
        quality=config.vision.jpeg_quality,
    )

    server = LocalServerManager(config)
    vlm = VLMClient(config)
    vram_before = query_gpu_vram_mb()

    t_boot0 = time.perf_counter()
    try:
        server.ensure_started(profile_id, startup_timeout_s=150.0)
        boot_s = round(time.perf_counter() - t_boot0, 2)
        vram_loaded = query_gpu_vram_mb()

        messages = [
            {"role": "system", "content": build_system_prompt(InteractionMode.GUIDE)},
            build_observation_user_message(
                goal="Circle the Windows Start button on the taskbar and explain what it does.",
                image_data_url=data_url,
                image_size=img_size,
                capture_region=screen.mapper.capture_region,
                virtual_desktop=screen.mapper.virtual_desktop,
                window=WindowContext(title="Benchmark", process_name="benchmark.exe"),
                step_index=1,
                recent_history=[],
            ),
        ]
        # Run 2 turns (1st warms vision cache / kernels, 2nd measures steady-state latency)
        r1 = vlm.complete_streaming(messages)
        r2 = vlm.complete_streaming(messages)
        vram_peak = query_gpu_vram_mb()

        turn2 = parse_agent_turn(r2.content)
        valid_json = bool(turn2.annotations or turn2.actions or turn2.thought)
        return {
            "profile": profile_id,
            "status": "ok",
            "boot_s": boot_s,
            "image_size": list(img_size),
            "vram_before_mb": vram_before[0] if vram_before else None,
            "vram_loaded_mb": vram_loaded[0] if vram_loaded else None,
            "vram_after_vision_mb": vram_peak[0] if vram_peak else None,
            "vram_total_mb": vram_peak[1] if vram_peak else None,
            "cold_ttft_ms": r1.metrics.ttft_ms,
            "cold_total_ms": r1.metrics.total_ms,
            "cold_tps": r1.metrics.tokens_per_sec,
            "warm_ttft_ms": r2.metrics.ttft_ms,
            "warm_total_ms": r2.metrics.total_ms,
            "warm_tps": r2.metrics.tokens_per_sec,
            "warm_tokens": r2.metrics.completion_tokens,
            "valid_structured_turn": valid_json,
            "annotations_count": len(turn2.annotations),
            "sample_speech": turn2.speech[:120],
            "sample_annotation": turn2.annotations[0].model_dump() if turn2.annotations else None,
        }
    finally:
        server.stop()
        screen.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark Local Skydive models live on GPU.")
    parser.add_argument(
        "profiles",
        nargs="*",
        default=["qwen3.5-9b-fast", "qwen4-35b-a3b"],
        help="Profile IDs to benchmark.",
    )
    args = parser.parse_args(argv)
    results = []
    for pid in args.profiles:
        print(f"\n>>> Benchmarking {pid} ...", flush=True)
        res = benchmark_profile(pid)
        results.append(res)
        print(json.dumps(res, indent=2), flush=True)
    return 0 if all(r.get("status") == "ok" for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
