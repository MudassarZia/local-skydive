# Research & Architecture: Local Skydive for Windows

## 1. Research Summary: OpenAI Skydive ("Meet Skydive", Dec 2026)

OpenAI Skydive (`https://openai.com/index/meet-skydive/`) is a real-time computer-use desktop interface initially launched inside the ChatGPT macOS desktop app (with Windows planned later). Unlike traditional stop-and-start screenshot-loop agents, Skydive focuses on **"use your computer at the speed of thought"**:

### Core Defining Characteristics of OpenAI Skydive
1. **Continuous Real-Time Vision & Audio Loop**: Continuously observes the desktop and audio stream instead of waiting for rigid turn-based screenshot roundtrips.
2. **Cross-Application OS Control**: Sees any local desktop app (browsers, Office/Excel, creative tools, IDEs) and performs mouse clicks, drags, scrolls, typing, and keyboard shortcuts natively via OS accessibility/input APIs.
3. **Interactive On-Screen Visual Overlays & Annotations**: Draws circles, boxes, arrows, highlights, and text callouts directly over the desktop—both to show what it is about to click and to act as a live visual tutor/guide without clicking. Users can customize pointer speed and overlay/UI colors.
4. **Fluid Voice + Text Switching & Live Interruption**: Switch seamlessly between talking and typing mid-session; interrupt or redirect the agent while it works.
5. **Dynamic Human-in-the-Loop Override**: User physical mouse movement or keyboard input immediately takes priority and yields control. Double-pressing `Escape` (`Esc` × 2) instantly aborts the session.
6. **Real-Time Safety Layer & Boundaries**:
   - Inspects every planned action before execution.
   - Pauses for explicit user confirmation on high-stakes actions (sending messages/emails/posts, deleting files, financial transactions, security changes).
   - Hard blocks elevated OS security/auth dialogs, self-modification of the assistant, and (in strict mode) automated terminal/destructive shell commands.
7. **Zero-Disk Privacy**: Raw desktop video/frames and audio are held in volatile memory only and never persisted during sessions.

---

## 2. Target Hardware Profile & Local Model Selection

### Target Workstation (Benchmarked & Tuned For)
- **OS**: Windows 11 Home (Build 26300)
- **GPU**: NVIDIA GeForce RTX 5070 Ti — **16 GB VRAM** (Blackwell, CUDA 13.5, ~14 GB usable VRAM alongside Windows Desktop Window Manager)
- **CPU**: AMD Ryzen 7 9800X3D (8 cores / 16 threads, 3D V-Cache)
- **RAM**: 32 GB DDR5
- **Storage**: Dual 2 TB NVMe SSDs (`KINGSTON SNV3S2000G` + `AGI2T0G43AI818`)
- **Display**: 5120×2160 ultrawide (21:9, 96 DPI)

### Why Local Inference Must Split Work Intelligently
A naive local stack loads STT + TTS + VLM onto the GPU, starving VRAM and causing PCIe swapping. Because this workstation pairs an **RTX 5070 Ti (16 GB VRAM)** with a fast **Ryzen 7 9800X3D** and **dual NVMe SSDs**:
- **Vision-Language Brain (GPU, ~100% of available VRAM)**: Runs via **`llama.cpp` (`llama-server.exe` b13269, native CUDA 13.5)** with Flash Attention and Q8_0 KV cache.
- **Voice Pipeline (CPU, 0 MB VRAM)**:
  - **VAD**: Low-overhead energy + adaptive noise-floor / optional Silero VAD on CPU.
  - **STT**: `faster-whisper` (`small.en` / `base.en`, `int8` on CPU) — completes in ~150–300 ms on Ryzen 7 9800X3D with **zero VRAM cost**.
  - **TTS**: Local streaming speech synthesis (optional `kokoro-onnx` neural TTS when `models/kokoro/kokoro-v1.0.onnx` + `voices-v1.0.bin` are installed, with automatic zero-dependency Windows native SAPI fallback) with instant barge-in cancellation.

### Model Evaluation: Qwen4-35B-A3B vs Qwen3.5-9B

| Profile | Model & Quant | VRAM Footprint | SSD/RAM Footprint | Strengths & Trade-offs |
|---|---|---|---|---|
| **`qwen4-35b-a3b`** *(Benchmarked Default — Fastest & Most Accurate!)* | `unsloth/Qwen4-35B-A3B-GGUF` (`UD-IQ2_XXS`, 11.06 GB core + 10.73 GB IQ4_NL engram) + `mmproj-BF16.gguf` (0.84 GB) | **15.5 GB peak / 16.3 GB** (live verified!) | **10.73 GB engram streamed from NVMe/RAM** via `-ot per_layer_token_embd=CPU --load-mode mmap --lazy-mode on` | **Live benchmarked at 244.2 tok/s decode, 74.5 ms warm TTFT, 1.03 s warm / 2.21 s cold full-turn**, and pixel-exact `(488, 985)` grounding on 5120×2160! Native MTP (`--spec-type draft-mtp --spec-draft-n-max 2`) + adjustable `reasoning_effort` (`off`, `low`). |
| **`qwen3.5-9b-fast`** *(Low-VRAM Mode)* | `unsloth/Qwen3.5-9B-GGUF` (`UD-Q4_K_XL`, 5.56 GB) + `mmproj-BF16.gguf` (0.86 GB) | **9.6 GB peak / 16.3 GB** (6.7 GB free!) | Minimal | **Live benchmarked at 126.3 tok/s decode, 882 ms cold / 75.2 ms warm TTFT, 1.53 s warm turn.** Ideal when running GPU-heavy games/OBS/creative apps alongside Local Skydive. |
| **`qwen4-35b-a3b-iq3`** *(Optional Higher-Precision Hybrid Split)* | `UD-IQ3_XXS` (16.03 GB core + 10.73 GB engram) | ~13.5 GB VRAM | ~3 GB MoE overflow + 10.73 GB engram in 32 GB RAM/NVMe | Higher precision than 2-bit when running complex multi-step coding/spreadsheet tasks; slightly slower per token due to partial RAM offload. |

---

## 3. System Architecture

```text
┌────────────────────────────────────────────────────────────────────────────┐
│                        Local Skydive (Windows 11)                          │
├──────────────────────────────┬─────────────────────────────────────────────┤
│  INPUTS (Simultaneous)       │  OUTPUTS (Non-Capture, Always-On-Top)       │
│  • Floating HUD Text Bar     │  • Transparent Click-Through Canvas         │
│  • Live Mic (VAD + Whisper)  │    (circles, boxes, arrows, labels,         │
│  • Win32 LL Input Hooks      │     spotlights, click ripples, ghost cursor)│
│    (Human Override + Esc×2)  │  • Floating Confirmation Card (Approve/Deny)│
│                              │  • Streaming Local Voice Feedback (TTS)     │
├──────────────────────────────┴─────────────────────────────────────────────┤
│                     Real-Time Reactive Orchestrator                        │
│  1. Continuous RAM-only Screen Stream (DXGI/mss) + Perceptual Frame Diff   │
│  2. 5120×2160 Smart Downscale + On-Demand 1:1 Crop-and-Zoom Inspection     │
│  3. Foreground Window + Time-Bounded Windows UIA Metadata Assist           │
│  4. Async Streaming VLM Client (llama-server CUDA 13.5 / Ollama compat)    │
│  5. Synchronous Safety Guard (Hard Blocks + High-Stakes Confirmation Gate) │
│  6. Win32 SendInput Executor (Smooth Pointer + Unicode Typing + Hotkeys)   │
└────────────────────────────────────────────────────────────────────────────┘
```

### Critical Windows Engineering Details
1. **Self-Exclusion from Screen Capture (`WDA_EXCLUDEFROMCAPTURE`)**: Every Local Skydive window (transparent annotation canvas, floating HUD pill, confirmation card) calls Win32 `SetWindowDisplayAffinity(hwnd, 0x00000011)` so the local VLM NEVER sees its own drawn annotations or HUD obstructing desktop UI elements.
2. **5120×2160 Ultrawide Coordinate Precision**:
   - Models output normalized coordinates `[0..1000]` relative to the captured image.
   - To preserve precision on a 5120×2160 monitor without blowing up vision token counts, full-screen frames are downscaled with preserved aspect ratio (default `1920×810` for 21:9, or active-window capture), AND the model has a built-in **`zoom_region(x1, y1, x2, y2)`** tool that captures a crisp 1:1 crop and maps subsequent clicks back into exact virtual screen coordinates!
   - Win32 `SendInput` uses `MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK` normalized across `SM_XVIRTUALSCREEN..SM_CXVIRTUALSCREEN` with `SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)`.
3. **Distinguishing Synthetic AI Input from Human Input**:
   - Low-level Win32 hooks (`WH_MOUSE_LL`, `WH_KEYBOARD_LL`) check `LLMHF_INJECTED` (bit `0x01`) and `LLKHF_INJECTED` (bit `0x10`), and remain armed throughout active `ACT`-mode tasks (`SEEING`, `THINKING`, `ACTING`, `action_gap`, `wait_for_settle`; paused during `WAITING_CONFIRMATION` and never armed in `GUIDE` mode).
   - Input targeting Local Skydive's own interactive HUD windows is ignored for human override (so users can click STOP, adjust settings, or type live redirects without false pauses), while physical mouse/keyboard input on other apps pauses into `PAUSED_USER_OVERRIDE` with full goal/history preservation and one-click/voice **Resume**.
