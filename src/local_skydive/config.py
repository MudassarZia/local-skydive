"""Hardware-tuned model profiles and runtime configuration for Local Skydive."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class ModelProfile(BaseModel):
    """Configuration for launching and querying a local multimodal inference model."""

    id: str
    display_name: str
    description: str
    backend: Literal["llama-server", "ollama"] = "llama-server"
    model_path: str
    mmproj_path: str | None = None
    engram_path: str | None = None
    hf_repo: str = ""
    ctx_size: int = 16384
    n_gpu_layers: int = 999
    parallel_slots: int = 1
    flash_attn: bool = True
    cache_type_k: str = "q8_0"
    cache_type_v: str = "q8_0"
    temperature: float = 0.2
    top_p: float = 0.85
    top_k: int = 20
    max_tokens: int = 1024
    # Qwen4-specific optimizations (SSD/RAM engram lazy mmap + MTP speculative decoding)
    lazy_mode: bool = False
    load_mode: str | None = None
    tensor_overrides: list[str] = Field(default_factory=list)
    spec_type: str | None = None
    spec_draft_n_max: int | None = None
    no_mmproj_offload: bool = False
    # Thinking control sent via OpenAI-compatible chat_template_kwargs / reasoning_effort
    enable_thinking: bool = False
    reasoning_effort: Literal["off", "low", "high", "xhigh"] | None = None
    extra_args: list[str] = Field(default_factory=list)

    def resolve_path(self, raw: str | None, root: Path = PROJECT_ROOT) -> Path | None:
        if not raw:
            return None
        p = Path(raw)
        return p if p.is_absolute() else (root / p)

    def is_installed(self, root: Path = PROJECT_ROOT) -> bool:
        if self.backend == "ollama":
            return True
        model_file = self.resolve_path(self.model_path, root)
        if not model_file or not model_file.exists():
            return False
        # Verify all companion GGUF splits (e.g. -00001-of-00002.gguf -> -00002-of-00002.gguf)
        if not self.engram_path:
            m = re.search(r"-(\d{5})-of-(\d{5})\.gguf$", model_file.name)
            if m:
                total = int(m.group(2))
                for idx in range(1, total + 1):
                    split_name = re.sub(
                        r"-\d{5}-of-\d{5}\.gguf$",
                        f"-{idx:05d}-of-{total:05d}.gguf",
                        model_file.name,
                    )
                    if not (model_file.parent / split_name).exists():
                        return False
        if self.engram_path:
            engram_file = self.resolve_path(self.engram_path, root)
            if not engram_file or not engram_file.exists():
                return False
        if self.mmproj_path:
            mmproj_file = self.resolve_path(self.mmproj_path, root)
            if not mmproj_file or not mmproj_file.exists():
                return False
        return True


def default_model_profiles() -> dict[str, ModelProfile]:
    """Curated profiles tuned for RTX 5070 Ti (16 GB VRAM) + Ryzen 7 9800X3D + 32 GB RAM + NVMe."""

    return {
        "qwen3.5-9b-fast": ModelProfile(
            id="qwen3.5-9b-fast",
            display_name="Qwen3.5-9B Fast (100% VRAM)",
            description=(
                "100% GPU-resident on RTX 5070 Ti (~6.4 GB weights + vision). "
                "Sub-second response latency for real-time Skydive speed."
            ),
            backend="llama-server",
            model_path="models/qwen3.5-9b-ud-q4-k-xl/Qwen3.5-9B-UD-Q4_K_XL.gguf",
            mmproj_path="models/qwen3.5-9b-ud-q4-k-xl/mmproj-BF16.gguf",
            hf_repo="unsloth/Qwen3.5-9B-GGUF",
            ctx_size=16384,
            n_gpu_layers=999,
            flash_attn=True,
            cache_type_k="q8_0",
            cache_type_v="q8_0",
            temperature=0.2,
            top_p=0.85,
            top_k=20,
            max_tokens=512,
            enable_thinking=False,
        ),
        "qwen4-35b-a3b": ModelProfile(
            id="qwen4-35b-a3b",
            display_name="Qwen4-35B-A3B Flagship (NVMe Engram + MTP)",
            description=(
                "Alibaba Qwen4 35B MoE (3B active) UD-IQ2_XXS: 11.1 GB active weights in RTX 5070 Ti VRAM, "
                "10.7 GB engram table streamed from NVMe/RAM + native MTP speculative decoding."
            ),
            backend="llama-server",
            model_path="models/qwen4-35b-a3b-ud-iq2-xxs/Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf",
            mmproj_path="models/qwen4-35b-a3b-ud-iq2-xxs/mmproj-BF16.gguf",
            hf_repo="unsloth/Qwen4-35B-A3B-GGUF",
            ctx_size=16384,
            n_gpu_layers=999,
            flash_attn=True,
            cache_type_k="q8_0",
            cache_type_v="q8_0",
            temperature=0.3,
            top_p=0.90,
            top_k=20,
            max_tokens=512,
            lazy_mode=True,
            load_mode="mmap",
            tensor_overrides=["per_layer_token_embd=CPU"],
            spec_type="draft-mtp",
            spec_draft_n_max=2,
            enable_thinking=False,
            reasoning_effort="off",
        ),
        "qwen4-35b-a3b-think": ModelProfile(
            id="qwen4-35b-a3b-think",
            display_name="Qwen4-35B-A3B Deep Reasoning (Low Think)",
            description=(
                "Same Qwen4-35B-A3B UD-IQ2_XXS stack with concise thinking enabled (reasoning_effort=low) "
                "for complex spreadsheets, coding, and multi-app workflows."
            ),
            backend="llama-server",
            model_path="models/qwen4-35b-a3b-ud-iq2-xxs/Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf",
            mmproj_path="models/qwen4-35b-a3b-ud-iq2-xxs/mmproj-BF16.gguf",
            hf_repo="unsloth/Qwen4-35B-A3B-GGUF",
            ctx_size=16384,
            n_gpu_layers=999,
            flash_attn=True,
            cache_type_k="q8_0",
            cache_type_v="q8_0",
            temperature=0.6,
            top_p=0.95,
            top_k=20,
            max_tokens=2048,
            lazy_mode=True,
            load_mode="mmap",
            tensor_overrides=["per_layer_token_embd=CPU"],
            spec_type="draft-mtp",
            spec_draft_n_max=2,
            enable_thinking=True,
            reasoning_effort="low",
        ),
        "ollama-qwen4": ModelProfile(
            id="ollama-qwen4",
            display_name="Ollama: qwen4 (External Server)",
            description="Connects to an already-running Ollama server on http://127.0.0.1:11434.",
            backend="ollama",
            model_path="qwen4",
            ctx_size=16384,
            temperature=0.3,
            enable_thinking=False,
        ),
    }


def _relative_luminance(hex_color: str) -> float:
    """Return approximate sRGB luminance in [0.0, 1.0] for a #RRGGBB color."""
    raw = hex_color.strip().lstrip("#")
    if len(raw) != 6:
        return 0.0
    try:
        r = int(raw[0:2], 16) / 255.0
        g = int(raw[2:4], 16) / 255.0
        b = int(raw[4:6], 16) / 255.0
    except ValueError:
        return 0.0
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


class ThemeConfig(BaseModel):
    """Customizable Skydive HUD & overlay color theme."""

    name: str = "Midnight Cyan"
    hud_bg: str = "#111622"
    hud_border: str = "#2A364F"
    hud_text: str = "#F1F5F9"
    accent: str = "#38BDF8"
    highlight: str = "#F59E0B"
    danger: str = "#EF4444"
    success: str = "#22C55E"

    @property
    def is_light(self) -> bool:
        return _relative_luminance(self.hud_bg) >= 0.55

    @property
    def muted_text(self) -> str:
        return "#334155" if self.is_light else "#94A3B8"

    @property
    def hint_text(self) -> str:
        return "#475569" if self.is_light else "#64748B"

    @property
    def input_bg(self) -> str:
        return "#FFFFFF" if self.is_light else "rgba(255, 255, 255, 0.06)"

    @property
    def surface_bg(self) -> str:
        return "#E2E8F0" if self.is_light else "rgba(255, 255, 255, 0.08)"

    @property
    def log_bg(self) -> str:
        return "#F1F5F9" if self.is_light else "rgba(0, 0, 0, 0.25)"

    @property
    def log_text(self) -> str:
        return "#0F172A" if self.is_light else "#CBD5E1"

    @property
    def accent_text(self) -> str:
        return "#FFFFFF" if _relative_luminance(self.accent) < 0.45 else "#08121E"

    @property
    def success_text(self) -> str:
        return "#FFFFFF" if _relative_luminance(self.success) < 0.45 else "#052E16"


PRESET_THEMES: dict[str, ThemeConfig] = {
    "Midnight Cyan": ThemeConfig(),
    "Emerald Pulse": ThemeConfig(
        name="Emerald Pulse",
        hud_bg="#0D1916",
        hud_border="#1F4238",
        hud_text="#ECFDF5",
        accent="#10B981",
        highlight="#FBBF24",
    ),
    "Solar Amber": ThemeConfig(
        name="Solar Amber",
        hud_bg="#1A140F",
        hud_border="#4A3525",
        hud_text="#FFFBEB",
        accent="#F59E0B",
        highlight="#38BDF8",
    ),
    "High Contrast Light": ThemeConfig(
        name="High Contrast Light",
        hud_bg="#F8FAFC",
        hud_border="#94A3B8",
        hud_text="#0F172A",
        accent="#0284C7",
        highlight="#D97706",
    ),
}


class SafetyConfig(BaseModel):
    """Real-time safety layer policy."""

    enabled: bool = True
    block_elevated_security_dialogs: bool = True
    block_self_modification: bool = True
    block_terminals: bool = True
    confirm_high_stakes: bool = True
    human_override_mouse_px: int = Field(default=28, ge=8, le=200)
    double_esc_window_ms: int = Field(default=450, ge=150, le=1200)


class VisionConfig(BaseModel):
    """Real-time screen streaming and ultrawide scaling parameters."""

    target_fps: float = Field(default=15.0, ge=1.0, le=30.0)
    max_send_width: int = Field(default=1440, ge=800, le=3840)
    max_send_height: int = Field(default=810, ge=600, le=2160)
    jpeg_quality: int = Field(default=78, ge=40, le=95)
    ring_buffer_size: int = Field(default=16, ge=2, le=60)
    settle_diff_threshold: float = Field(default=0.008, ge=0.0005, le=0.2)
    settle_wait_max_s: float = Field(default=0.45, ge=0.05, le=5.0)
    include_uia_elements: bool = True
    uia_timeout_ms: int = Field(default=75, ge=20, le=1000)


class VoiceConfig(BaseModel):
    """CPU-hosted local voice stack (keeps 100% of GPU VRAM free for Qwen)."""

    enabled: bool = True
    stt_model: str = "small.en"
    stt_device: Literal["cpu", "cuda", "auto"] = "cpu"
    stt_compute_type: str = "int8"
    sample_rate: int = 16000
    vad_energy_threshold: float = 0.015
    vad_onset_frames: int = Field(default=3, ge=1, le=15)  # Consecutive 30ms voiced frames before barge-in
    silence_duration_s: float = 0.50
    min_speech_duration_s: float = 0.22
    tts_enabled: bool = False
    tts_engine: Literal["auto", "kokoro", "sapi", "none"] = "auto"
    tts_rate: int = 2  # Windows SAPI speech rate (-10..10)
    tts_echo_guard: bool = True  # Raise VAD threshold while TTS speaks to avoid self-echo loops
    kokoro_model_path: str = "models/kokoro/kokoro-v1.0.onnx"
    kokoro_voices_path: str = "models/kokoro/voices-v1.0.bin"
    kokoro_voice: str = "af_heart"
    kokoro_speed: float = Field(default=1.05, ge=0.5, le=2.0)


class ControlConfig(BaseModel):
    """OS input speed, Skydive speed mode, and reliable typing parameters."""

    speed_mode: Literal["default", "fastest"] = "default"
    pointer_speed: float = Field(default=2.0, ge=0.3, le=4.0)
    typing_delay_ms: int = Field(default=22, ge=0, le=80)
    use_clipboard_paste: bool = True
    action_gap_ms: int = Field(default=15, ge=0, le=500)


class AppConfig(BaseModel):
    """Top-level configuration for Local Skydive."""

    active_profile: str = "qwen4-35b-a3b"
    initial_mode: Literal["act", "guide"] = "act"
    llama_server_bin: str = ".runtime/llama-cpp/llama-server.exe"
    server_host: str = "127.0.0.1"
    server_port: int = 8092
    ollama_base_url: str = "http://127.0.0.1:11434/v1"
    max_steps_per_task: int = Field(default=25, ge=1, le=100)
    max_session_logs: int = Field(default=10, ge=1, le=100)
    store_raw_media: bool = False  # Privacy invariant: never persist frames/audio
    custom_instructions: str = ""  # Optional persistent behavioral rules (matches OpenAI Skydive)
    invoke_hotkey: str = "ctrl+alt+space"  # Global shortcut to summon/focus HUD command input
    theme: ThemeConfig = Field(default_factory=ThemeConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
    vision: VisionConfig = Field(default_factory=VisionConfig)
    voice: VoiceConfig = Field(default_factory=VoiceConfig)
    control: ControlConfig = Field(default_factory=ControlConfig)
    profiles: dict[str, ModelProfile] = Field(default_factory=default_model_profiles)

    @property
    def current_profile(self) -> ModelProfile:
        return self.profiles[self.active_profile]

    @property
    def api_base_url(self) -> str:
        return self.api_base_url_for(self.current_profile)

    def api_base_url_for(self, profile: ModelProfile) -> str:
        if profile.backend == "ollama":
            return self.ollama_base_url
        return f"http://{self.server_host}:{self.server_port}/v1"

    def resolve_llama_server(self, root: Path = PROJECT_ROOT) -> Path:
        p = Path(self.llama_server_bin)
        return p if p.is_absolute() else (root / p)

    def to_user_preferences(self) -> dict[str, object]:
        """Serialize strictly non-media text preferences for persistence across restarts."""
        return {
            "active_profile": self.active_profile,
            "theme_name": self.theme.name,
            "speed_mode": self.control.speed_mode,
            "pointer_speed": self.control.pointer_speed,
            "confirm_high_stakes": self.safety.confirm_high_stakes,
            "block_terminals": self.safety.block_terminals,
            "tts_enabled": self.voice.tts_enabled,
            "custom_instructions": self.custom_instructions,
        }

    def apply_user_preferences(self, prefs: dict[str, object]) -> None:
        """Apply persisted text preferences defensively without failing on unknown/corrupt fields."""
        prof = prefs.get("active_profile")
        if isinstance(prof, str) and prof in self.profiles:
            self.active_profile = prof
        tname = prefs.get("theme_name")
        if isinstance(tname, str) and tname in PRESET_THEMES:
            self.theme = PRESET_THEMES[tname]
        smode = prefs.get("speed_mode")
        if smode in ("default", "fastest"):
            self.control.speed_mode = smode  # type: ignore[assignment]
        speed = prefs.get("pointer_speed")
        if isinstance(speed, (int, float)) and 0.3 <= float(speed) <= 4.0:
            self.control.pointer_speed = float(speed)
        if isinstance(prefs.get("confirm_high_stakes"), bool):
            self.safety.confirm_high_stakes = bool(prefs["confirm_high_stakes"])
        if isinstance(prefs.get("block_terminals"), bool):
            self.safety.block_terminals = bool(prefs["block_terminals"])
        if isinstance(prefs.get("tts_enabled"), bool):
            self.voice.tts_enabled = bool(prefs["tts_enabled"])
        ci = prefs.get("custom_instructions")
        if isinstance(ci, str):
            self.custom_instructions = ci[:1000]


def default_settings_path() -> Path:
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "LocalSkydive" / "settings.json"
    return Path.home() / ".local-skydive" / "settings.json"


def default_logs_dir() -> Path:
    """Return the default directory storing rolling text-only debugging session logs."""
    return default_settings_path().parent / "logs"


def load_user_preferences(config: AppConfig, path: Path | None = None) -> bool:
    """Load saved text preferences into `config` if present. Returns True if loaded."""
    target = path or default_settings_path()
    if not target.exists():
        return False
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            config.apply_user_preferences(raw)
            return True
    except Exception:
        return False
    return False


def save_user_preferences(config: AppConfig, path: Path | None = None) -> bool:
    """Persist strictly text preferences (zero media) to disk."""
    target = path or default_settings_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(config.to_user_preferences(), indent=2), encoding="utf-8")
        return True
    except Exception:
        return False
