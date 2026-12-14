"""Low-latency local TTS with instant barge-in cancellation (Windows native SAPI + optional Kokoro)."""

from __future__ import annotations

import queue
import threading
import time

from local_skydive.config import VoiceConfig

# SAPI SpeechVoiceSpeakFlags / SpeechRunState
SVSFlagsAsync = 1
SVSFPurgeBeforeSpeak = 2
SRSEIsSpeaking = 2


class LocalVoiceSpeaker:
    """Speaks concise Skydive updates locally with 0 MB VRAM and instant stop/barge-in."""

    def __init__(self, config: VoiceConfig) -> None:
        self.config = config
        self._queue: queue.Queue[str | None] = queue.Queue(maxsize=16)
        self._stop_event = threading.Event()
        self._purge_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._voice_obj = None
        self._speaking_flag = False
        self._last_speaking_ts: float = 0.0
        self._lock = threading.Lock()

    @property
    def is_speaking(self) -> bool:
        """True while SAPI is actively outputting audio plus a short acoustic tail window."""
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
        # Lazily start SAPI worker if launched with --no-tts and later enabled in the HUD!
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
        # Enqueue an empty sentinel to wake the COM thread and purge SAPI synchronously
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

    def _run_loop(self) -> None:
        try:
            import comtypes
            import comtypes.client

            comtypes.CoInitialize()
        except Exception:
            return

        try:
            voice = comtypes.client.CreateObject("SAPI.SpVoice")
            voice.Rate = max(-10, min(10, int(self.config.tts_rate)))
            self._voice_obj = voice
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
