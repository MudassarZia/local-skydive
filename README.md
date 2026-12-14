# Local Skydive (Windows)

A fully local, privacy-first Windows replication of **OpenAI Skydive** (*"Use your computer at the speed of thought"*), tuned for consumer NVIDIA Blackwell GPUs (**RTX 5070 Ti 16 GB VRAM + Ryzen 7 9800X3D + 32 GB RAM + Dual NVMe SSD + 5120×2160 ultrawide**).

## Key Features Replicating OpenAI Skydive

- **Continuous Real-Time Desktop Vision Stream**: RAM-only background screen ring buffer (DXGI / `mss`) with perceptual frame-diffing, automatic UI settle detection, aspect-preserving 5K2K scaling, and an on-demand 1:1 **`zoom_region`** tool for tiny UI elements.
- **Dual Hardware-Optimized Local Models (`llama.cpp` CUDA 13.5, VRAM-Adaptive)**:
  - **`qwen3.5-9b-fast`**: 100% resident in RTX 5070 Ti 16 GB VRAM (~6.4 GB weights + BF16 vision projector) for sub-second Skydive responsiveness.
  - **`qwen4-35b-a3b`**: Alibaba's **Qwen4-35B-A3B** (35B MoE, 3B active) `UD-IQ2_XXS` running **100% of active layers in 16 GB VRAM** (11.1 GB GPU + 0.84 GB BF16 vision projector) while streaming the 10.7 GB engram table lazily from NVMe/RAM (`--load-mode mmap --lazy-mode on -ot per_layer_token_embd=CPU`) with native **MTP speculative decoding** (`--spec-type draft-mtp --spec-draft-n-max 2`) and automatic VRAM-headroom adaptation (`--no-mmproj-offload` / `-c 8192` fallback if desktop apps occupy extra VRAM)!
- **Transparent Click-Through On-Screen Annotations (`WDA_EXCLUDEFROMCAPTURE`)**: Draws animated circles, highlight boxes, arrows, labels, spotlights, click ripples, and a ghost AI cursor over your desktop—while excluding all overlay & HUD windows from screen capture so the VLM always sees an unobstructed desktop.
- **Act Mode & Visual Guide Mode**: Switch between autonomous mouse/keyboard execution (`Act`) and visual coaching (`Guide`) where Local Skydive circles buttons and draws step-by-step arrows without clicking.
- **Fluid Voice + Text Switching (0 MB VRAM Voice Stack)**: Speak or type at any moment and interrupt/redirect mid-action. Runs `faster-whisper` (int8) + VAD + local TTS on your Ryzen 7 9800X3D CPU so 100% of GPU VRAM stays dedicated to Qwen.
- **Instant Human Takeover, Global Summon & Double-Esc Emergency Stop**: Native Win32 low-level input hooks (`WH_MOUSE_LL` / `WH_KEYBOARD_LL`) ignore synthetic AI input (`LLMHF_INJECTED`) and immediately pause/yield control the instant you physically move/scroll your mouse or type. Press `Ctrl+Alt+Space` anywhere to summon/focus the HUD, or double-press `Escape` to abort the entire session immediately.
- **Real-Time Safety Guard, Target-Window Inspection & Confirmation Popups**: Inspects both the active foreground window AND the exact window under pointer target coordinates (`WindowFromPoint`) to hard-block elevated UAC/security prompts, self-modification, and destructive terminal commands; pauses with a sleek near-target confirmation card before sending messages, deleting files, or making purchases.
- **Skydive Settings & Custom Instructions**: Customize pointer speed, preset color themes, safety toggles, and persistent **Custom Instructions** right in the HUD Settings drawer (strictly text preferences saved locally; raw desktop frames and audio remain 100% volatile RAM-only).

## Live Benchmarks on Target Workstation (RTX 5070 Ti 16 GB + Ryzen 7 9800X3D + 32 GB RAM + 5120×2160)

Measured live with `uv run python scripts/benchmark_models.py` using `llama.cpp` `b13269` (CUDA 13.5), full-desktop `5120×2160` downscaled to `1920×810` JPEG vision input:

| Profile | Boot | Peak VRAM (of 16.3 GB) | Cold TTFT | Warm TTFT | Decode Speed | Total Turn (Warm / Cold) | 5K2K Grounding (Start Icon) |
|---|---|---|---|---|---|---|---|
| **`qwen4-35b-a3b`** *(Default)* | 5.3–9.8 s | 15.5 GB (`UD-IQ2_XXS` GPU + 10.7 GB NVMe engram + MTP) | 1,245 ms | **74.5 ms** | **244.2 tok/s** | **1.03 s** / 2.21 s | **`(488, 985)`** (pixel-exact) |
| **`qwen4-35b-a3b-think`** (`reasoning_effort=low`) | 5.3 s | 15.3 GB | 966 ms | 86.7 ms | 221.7 tok/s | 4.68 s (1,019 tok) / 2.80 s | **`(490, 984)`** (pixel-exact) |
| **`qwen3.5-9b-fast`** *(Low-VRAM Mode)* | **3.6 s** | **9.6 GB** (6.7 GB free for games/OBS) | **882 ms** | 75.2 ms | 126.3 tok/s | 1.53 s / 2.38 s | `(500, 950)` |

> **Engineering Takeaway:** Thanks to Qwen4's sparse 3B-active MoE + SSD-streamed 20B n-gram engram (`--load-mode mmap --lazy-mode on -ot per_layer_token_embd=CPU`) + native Multi-Token Prediction (`--spec-type draft-mtp --spec-draft-n-max 2`), **`qwen4-35b-a3b` runs nearly 2× faster in decode (`244 tok/s` vs `126 tok/s`) AND achieves dramatically sharper 5120×2160 GUI grounding** than dense `Qwen3.5-9B`, while `qwen3.5-9b-fast` stays one click away whenever you want 6.7 GB of free VRAM headroom for GPU-heavy apps.

## Quick Start (Windows 11)

```powershell
# 1. Install runtime (llama.cpp CUDA 13.5) and models (if not already downloaded)
.\scripts\setup_runtime.ps1

# 2. Launch Local Skydive (default: Qwen4-35B-A3B Flagship; switch profiles anytime in the HUD)
.\scripts\start_skydive.ps1

# Or launch directly in Low-VRAM mode (Qwen3.5-9B) or Visual Guide mode
.\scripts\start_skydive.ps1 -Profile qwen3.5-9b-fast
.\scripts\start_skydive.ps1 -Mode guide
```

## Architecture & Deep Research

See [`docs/RESEARCH_AND_ARCHITECTURE.md`](docs/RESEARCH_AND_ARCHITECTURE.md) for the complete OpenAI Skydive teardown, Qwen4 vs Qwen3.5 hardware analysis, and Windows system design.
