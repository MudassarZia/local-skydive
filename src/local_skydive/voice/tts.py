"""Low-latency local TTS with instant barge-in cancellation (optional Kokoro ONNX + Windows SAPI)."""

from __future__ import annotations

import queue
import threading
import time
from pathlib import Path

import numpy as np

from local_skydive.config import PROJECT_ROOT, VoiceConfig

# SAPI SpeechVoiceSpeakFlags / SpeechRunState
SVSFlagsAsync = 1
SVSFPurgeBeforeSpeak = 2
SRSEIsSpeaking = 2


def _resolve_asset_path(raw: str) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else (PROJECT_ROOT / p)


class LocalVoiceSpeaker:
    """Speaks concise Skydive updates locally with 0 MB VRAM and instant stop/barge-in.

    Supports optional local `kokoro-onnx` neural TTS (when installed alongside ONNX voice
    weights) with automatic fallback to zero-dependency Windows native SAPI.
    """

    def __init__(self, config: VoiceConfig) -> None:
        self.config = config
        self._queue: queue.Queue[str | None] = queue.Queue(maxsize=16)
        self._stop_event = threading.Event()
        self._purge_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._voice_obj = None
        self._active_engine: str = "none"
        self._speaking_flag = False
        self._last_speaking_ts: float = -10.0
        self._lock = threading.Lock()

    @property
    def active_engine(self) -> str:
        """Return the active TTS backend ('kokoro', 'sapi', or 'none')."""
        return self._active_engine

    @property
    def is_speaking(self) -> bool:
        """True while TTS is actively outputting audio plus a short acoustic tail window."""
        if self._speaking_flag:
            return True
        return (time.monotonic() - self._last_speaking_ts) < 0.35

    def start(self) -> None:
        if not self.config.tts_enabled or self.config.tts_engine == "none":
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._run_loop, name="skydive-tts", daemon=True)
            self._thread.start()

    def speak(self, text: str, *, interrupt: bool = True) -> None:
        """Queue text to speak. If interrupt=True, immediately cuts off previous utterance."""
        clean = text.strip()
        if not clean or not self.config.tts_enabled or self.config.tts_engine == "none":
            return
        # Lazily start TTS worker if launched with --no-tts and later enabled in the HUD!
        if self._thread is None or not self._thread.is_alive():
            self.start()
        if interrupt:
            self.cancel_current()
        try:
            self._queue.put_nowait(clean)
        except queue.Full:
            pass

    def cancel_current(self) -> None:
        """Immediately stop any active speech (used for human barge-in or Escx2 abort)."""
        self._purge_event.set()
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        # Enqueue an empty sentinel to wake the worker thread and purge active audio immediately
        try:
            self._queue.put_nowait("")
        except queue.Full:
            pass

    def stop(self) -> None:
        self.cancel_current()
        self._stop_event.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None
        self._speaking_flag = False
        self._last_speaking_ts = -10.0
        self._active_engine = "none"

    def _try_init_kokoro(self):
        """Initialize optional `kokoro-onnx` engine if package AND model/voices assets exist."""
        if self.config.tts_engine not in ("auto", "kokoro"):
            return None
        model_path = _resolve_asset_path(self.config.kokoro_model_path)
        voices_path = _resolve_asset_path(self.config.kokoro_voices_path)
        if not model_path.exists() or not voices_path.exists():
            return None
        try:
            from kokoro_onnx import Kokoro  # type: ignore[import-not-found]

            return Kokoro(str(model_path), str(voices_path))
        except Exception:
            return None

    def _run_loop(self) -> None:
        kokoro = self._try_init_kokoro()
        if kokoro is not None:
            self._active_engine = "kokoro"
            self._run_kokoro_loop(kokoro)
            return
        self._run_sapi_loop()

    def _run_kokoro_loop(self, kokoro) -> None:
        try:
            import sounddevice as sd
        except Exception:
            self._run_sapi_loop()
            return

        while not self._stop_event.is_set():
            try:
                item = self._queue.get(timeout=0.12)
            except queue.Empty:
                self._purge_event.clear()
                self._speaking_flag = False
                continue

            if item is None:
                break
            if item == "":
                self._purge_event.clear()
                self._speaking_flag = False
                continue

            self._purge_event.clear()
            try:
                samples, sample_rate = kokoro.create(
                    item,
                    voice=self.config.kokoro_voice,
                    speed=float(self.config.kokoro_speed),
                    lang="en-us",
                )
                pcm = np.asarray(samples, dtype=np.float32).reshape(-1)
                if pcm.size == 0 or self._stop_event.is_set() or self._purge_event.is_set():
                    self._speaking_flag = False
                    continue

                sr = int(sample_rate)
                chunk_samples = max(256, int(sr * 0.03))  # 30ms slices for instant barge-in
                self._speaking_flag = True
                self._last_speaking_ts = time.monotonic()
                with sd.OutputStream(samplerate=sr, channels=1, dtype="float32") as stream:
                    for offset in range(0, pcm.size, chunk_samples):
                        if self._stop_event.is_set() or self._purge_event.is_set():
                            abort_fn = getattr(stream, "abort", None)
                            if callable(abort_fn):
                                try:
                                    abort_fn()
                                except Exception:
                                    pass
                            break
                        block = pcm[offset : offset + chunk_samples]
                        stream.write(block)
                        self._last_speaking_ts = time.monotonic()
            except Exception:
                pass
            finally:
                self._speaking_flag = False

    def _run_sapi_loop(self) -> None:
        try:
            import comtypes
            import comtypes.client

            comtypes.CoInitialize()
        except Exception:
            self._active_engine = "none"
            return

        try:
            voice = comtypes.client.CreateObject("SAPI.SpVoice")
            voice.Rate = max(-10, min(10, int(self.config.tts_rate)))
            self._voice_obj = voice
            self._active_engine = "sapi"
            while not self._stop_event.is_set():
                try:
                    speaking_now = int(voice.Status.RunningState) == SRSEIsSpeaking
                    if speaking_now:
                        self._last_speaking_ts = time.monotonic()
                    self._speaking_flag = speaking_now
                except Exception:
                    self._speaking_flag = False

                try:
                    item = self._queue.get(timeout=0.12)
                except queue.Empty:
                    if self._purge_event.is_set():
                        self._purge_event.clear()
                        voice.Speak("", SVSFlagsAsync | SVSFPurgeBeforeSpeak)
                        self._speaking_flag = False
                    continue

                if item is None:
                    break
                if item == "":
                    self._purge_event.clear()
                    voice.Speak("", SVSFlagsAsync | SVSFPurgeBeforeSpeak)
                    self._speaking_flag = False
                    continue

                flags = SVSFlagsAsync
                if self._purge_event.is_set():
                    self._purge_event.clear()
                    flags |= SVSFPurgeBeforeSpeak
                self._speaking_flag = True
                self._last_speaking_ts = time.monotonic()
                voice.Speak(item, flags)
        except Exception:
            pass
        finally:
            self._speaking_flag = False
            try:
                if self._voice_obj is not None:
                    self._voice_obj.Speak("", SVSFlagsAsync | SVSFPurgeBeforeSpeak)
            except Exception:
                pass
            try:
                import comtypes

                comtypes.CoUninitialize()
            except Exception:
                pass
