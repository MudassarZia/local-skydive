# Local Skydive (Windows)

A fully local, privacy-first Windows replication of **OpenAI Skydive** (*"Use your computer at the speed of thought"*), tuned for consumer NVIDIA Blackwell GPUs (**RTX 5070 Ti 16 GB VRAM + Ryzen 7 9800X3D + 32 GB RAM + Dual NVMe SSD + 5120×2160 ultrawide**).

## Key Features Replicating OpenAI Skydive

- **Continuous Real-Time Desktop Vision Stream**: RAM-only background screen ring buffer (DXGI / `mss`) with perceptual frame-diffing, automatic UI settle detection, aspect-preserving 5K2K scaling, and an on-demand 1:1 **`zoom_region`** tool for tiny UI elements.
- **Dual Hardware-Optimized Local Models (`llama.cpp` CUDA 13.5)**:
  - **`qwen3.5-9b-fast`**: 100% resident in RTX 5070 Ti 16 GB VRAM (~6.4 GB weights + BF16 vision projector) for sub-second Skydive responsiveness.
  - **`qwen4-35b-a3b`**: Alibaba's **Qwen4-35B-A3B** (35B MoE, 3B active) `UD-IQ2_XXS` running **100% of active layers in 16 GB VRAM** (11.1 GB GPU + 0.84 GB BF16 vision projector) while streaming the 10.7 GB engram table lazily from NVMe/RAM (`--load-mode mmap --lazy-mode on -ot per_layer_token_embd=CPU`) with native **MTP speculative decoding** (`--spec-type draft-mtp --spec-draft-n-max 2`)!
- **Transparent Click-Through On-Screen Annotations (`WDA_EXCLUDEFROMCAPTURE`)**: Draws animated circles, highlight boxes, arrows, labels, spotlights, click ripples, and a ghost AI cursor over your desktop—while excluding all overlay & HUD windows from screen capture so the VLM always sees an unobstructed desktop.
- **Act Mode & Visual Guide Mode**: Switch between autonomous mouse/keyboard execution (`Act`) and visual coaching (`Guide`) where Local Skydive circles buttons and draws step-by-step arrows without clicking.
- **Fluid Voice + Text Switching (0 MB VRAM Voice Stack)**: Speak or type at any moment and interrupt/redirect mid-action. Runs `faster-whisper` (int8) + VAD + local TTS on your Ryzen 7 9800X3D CPU so 100% of GPU VRAM stays dedicated to Qwen.
- **Instant Human Takeover & Double-Esc Emergency Stop**: Native Win32 low-level input hooks (`WH_MOUSE_LL` / `WH_KEYBOARD_LL`) ignore synthetic AI input (`LLMHF_INJECTED`) and immediately pause/yield control the instant you physically move your mouse or type. Double-pressing `Escape` aborts the entire session immediately.
- **Real-Time Safety Guard & Confirmation Popups**: Hard-blocks elevated UAC/security prompts, self-modification, and destructive terminal commands; pauses with a sleek near-target confirmation card before sending messages, deleting files, or making purchases.
- **Zero-Disk Privacy**: Raw desktop frames and audio live strictly in volatile RAM ring buffers and are never written to disk.

## Quick Start (Windows 11)

```powershell
# 1. Install runtime (llama.cpp CUDA 13.5) and models (if not already downloaded)
.\scripts\setup_runtime.ps1

# 2. Launch Local Skydive (default: Qwen3.5-9B Fast; switch to Qwen4 anytime in the HUD or via --profile)
.\scripts\start_skydive.ps1

# Or launch directly with Qwen4-35B-A3B Flagship
uv run local-skydive --profile qwen4-35b-a3b
```

## Architecture & Deep Research

See [`docs/RESEARCH_AND_ARCHITECTURE.md`](docs/RESEARCH_AND_ARCHITECTURE.md) for the complete OpenAI Skydive teardown, Qwen4 vs Qwen3.5 hardware analysis, and Windows system design.
