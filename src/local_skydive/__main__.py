"""CLI entrypoint for Local Skydive."""

from __future__ import annotations

import argparse
import sys

from local_skydive.backend.server_manager import query_gpu_vram_mb
from local_skydive.config import PROJECT_ROOT, AppConfig
from local_skydive.models import InteractionMode


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="local-skydive",
        description="Local-AI Windows replication of OpenAI Skydive powered by local Qwen4 / Qwen3.5.",
    )
    p.add_argument(
        "--profile",
        default="qwen3.5-9b-fast",
        help="Model profile ID (qwen3.5-9b-fast, qwen4-35b-a3b, qwen4-35b-a3b-think, ollama-qwen4)",
    )
    p.add_argument(
        "--mode",
        choices=["act", "guide"],
        default="act",
        help="Initial operating mode: 'act' (full control + overlays) or 'guide' (visual annotations only).",
    )
    p.add_argument("--no-voice", action="store_true", help="Disable microphone voice listener at startup.")
    p.add_argument("--no-tts", action="store_true", help="Disable spoken TTS responses.")
    p.add_argument(
        "--no-server",
        action="store_true",
        help="Do not auto-launch llama-server.exe (attach to an already-running server).",
    )
    p.add_argument("--port", type=int, default=8092, help="Local llama-server HTTP port.")
    p.add_argument(
        "--check",
        action="store_true",
        help="Print hardware, llama.cpp runtime, and model profile readiness report and exit.",
    )
    return p


def run_diagnostics(config: AppConfig) -> int:
    print("=== Local Skydive Diagnostics ===")
    print(f"Project root:  {PROJECT_ROOT}")
    llama_bin = config.resolve_llama_server()
    print(f"llama-server:  {llama_bin} ({'OK' if llama_bin.exists() else 'MISSING'})")
    vram = query_gpu_vram_mb()
    if vram:
        print(f"GPU VRAM:      {vram[0]} MiB used / {vram[1]} MiB total")
    else:
        print("GPU VRAM:      nvidia-smi unavailable")
    print("\nModel Profiles:")
    for pid, prof in config.profiles.items():
        ready = prof.is_installed()
        marker = "*" if pid == config.active_profile else " "
        print(f" {marker} {pid:22s} | {'INSTALLED' if ready else 'MISSING  '} | {prof.display_name}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    config = AppConfig(server_port=args.port)
    if args.profile not in config.profiles:
        print(f"Unknown profile {args.profile!r}. Available: {', '.join(config.profiles)}", file=sys.stderr)
        return 2
    config.active_profile = args.profile
    if args.no_voice:
        config.voice.enabled = False
    if args.no_tts:
        config.voice.tts_enabled = False

    if args.check:
        return run_diagnostics(config)

    from local_skydive.overlay.app import LocalSkydiveApp

    app = LocalSkydiveApp(config, launch_server=not args.no_server)
    app.orchestrator.set_mode(InteractionMode(args.mode))
    return app.run()


if __name__ == "__main__":
    raise SystemExit(main())
