"""Continuous RAM-only microphone capture + energy VAD + CPU faster-whisper STT.

Runs completely on CPU (Ryzen 7 9800X3D int8) so 0 MB of RTX 5070 Ti VRAM is taken from Qwen.
Never saves audio to disk.
"""

from __future__ import annotations

import queue
import threading
import time
from collections.abc import Callable

import numpy as np

from local_skydive.config import VoiceConfig


class LocalVoiceListener:
    """Streams mic audio in RAM, detects speech segments via VAD, and transcribes via faster-whisper."""

    def __init__(
        self,
        config: VoiceConfig,
        on_transcript: Callable[[str], None],
        on_speech_start: Callable[[], None] | None = None,
        on_level: Callable[[float], None] | None = None,
        on_status: Callable[[str], None] | None = None,
        is_tts_speaking: Callable[[], bool] | None = None,
    ) -> None:
        self.config = config
        self._on_transcript = on_transcript
        self._on_speech_start = on_speech_start
        self._on_level = on_level
        self._on_status = on_status
        self._is_tts_speaking = is_tts_speaking

        self._running = threading.Event()
        self._muted = threading.Event()
        self._audio_queue: queue.Queue[np.ndarray] = queue.Queue(maxsize=200)
        self._utterance_queue: queue.Queue[np.ndarray] = queue.Queue(maxsize=8)
        self._stream = None
        self._vad_thread: threading.Thread | None = None
        self._stt_thread: threading.Thread | None = None
        self._whisper_model = None

    @property
    def is_running(self) -> bool:
        return self._running.is_set()

    @property
    def is_muted(self) -> bool:
        return self._muted.is_set()

    def set_muted(self, muted: bool) -> None:
        if muted:
            self._muted.set()
            self._drain_queue(self._audio_queue)
        else:
            self._muted.clear()

    def start(self) -> bool:
        """Start microphone listener and background STT worker. Returns False if audio device unavailable."""
        if self._running.is_set() or not self.config.enabled:
            return False
        try:
            import sounddevice as sd

            self._running.set()
            block_size = int(self.config.sample_rate * 0.03)  # 30ms frames

            def audio_callback(indata: np.ndarray, frames: int, time_info: object, status: object) -> None:
                if not self._running.is_set() or self._muted.is_set():
                    return
                chunk = np.copy(indata[:, 0]).astype(np.float32)
                try:
                    self._audio_queue.put_nowait(chunk)
                except queue.Full:
                    pass

            self._stream = sd.InputStream(
                samplerate=self.config.sample_rate,
                channels=1,
                dtype="float32",
                blocksize=block_size,
                callback=audio_callback,
            )
            self._stream.start()
        except Exception as exc:
            self._running.clear()
            if self._on_status:
                self._on_status(f"Mic unavailable: {exc}")
            return False

        self._vad_thread = threading.Thread(target=self._vad_loop, name="skydive-vad", daemon=True)
        self._stt_thread = threading.Thread(target=self._stt_loop, name="skydive-stt", daemon=True)
        self._vad_thread.start()
        self._stt_thread.start()
        return True

    def stop(self) -> None:
        """Stop capture immediately, join worker threads, and clear all audio queues from RAM."""
        self._running.clear()
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        self._drain_queue(self._audio_queue)
        self._drain_queue(self._utterance_queue)

        cur = threading.current_thread()
        for t in (self._vad_thread, self._stt_thread):
            if t is not None and t.is_alive() and t is not cur:
                t.join(timeout=2.0)
        self._vad_thread = None
        self._stt_thread = None

        self._drain_queue(self._audio_queue)
        self._drain_queue(self._utterance_queue)

    @staticmethod
    def _drain_queue(q: queue.Queue[np.ndarray]) -> None:
        while True:
            try:
                q.get_nowait()
            except queue.Empty:
                break

    def _vad_loop(self) -> None:
        sr = self.config.sample_rate
        frame_dur_s = 0.03
        onset_frames = max(1, int(self.config.vad_onset_frames))
        speech_buf: list[np.ndarray] = []
        onset_buf: list[np.ndarray] = []
        pre_roll: list[np.ndarray] = []
        in_speech = False
        silence_start: float | None = None
        speech_start_ts: float = 0.0
        noise_floor = self.config.vad_energy_threshold * 0.5

        while self._running.is_set():
            if self._muted.is_set():
                if in_speech or onset_buf or speech_buf or pre_roll:
                    speech_buf.clear()
                    onset_buf.clear()
                    pre_roll.clear()
                    in_speech = False
                    silence_start = None
                time.sleep(0.05)
                continue
            try:
                chunk = self._audio_queue.get(timeout=0.1)
            except queue.Empty:
                continue

            rms = float(np.sqrt(np.mean(chunk * chunk) + 1e-12))
            if self._on_level:
                self._on_level(min(1.0, rms * 10.0))

            dynamic_thresh = max(self.config.vad_energy_threshold, noise_floor * 2.4)
            tts_active = bool(
                self.config.tts_echo_guard and self._is_tts_speaking and self._is_tts_speaking()
            )
            effective_thresh = max(dynamic_thresh * 3.0, 0.08) if tts_active else dynamic_thresh
            now = time.monotonic()

            if rms >= effective_thresh:
                if not in_speech:
                    onset_buf.append(chunk)
                    if len(onset_buf) >= onset_frames:
                        in_speech = True
                        speech_start_ts = now - (len(onset_buf) - 1) * frame_dur_s
                        speech_buf = list(pre_roll) + list(onset_buf)
                        onset_buf.clear()
                        silence_start = None
                        if self._on_speech_start:
                            self._on_speech_start()
                else:
                    speech_buf.append(chunk)
                    silence_start = None
            else:
                if not in_speech:
                    if onset_buf:
                        # Transient noise spike did not sustain across consecutive frames; preserve in pre_roll
                        pre_roll.extend(onset_buf)
                        onset_buf.clear()
                    # Do not adapt ambient noise floor upward during TTS playback
                    if not tts_active:
                        noise_floor = 0.96 * noise_floor + 0.04 * rms
                    pre_roll.append(chunk)
                    if len(pre_roll) > 8:  # ~240ms pre-roll
                        del pre_roll[:-8]
                else:
                    speech_buf.append(chunk)
                    if silence_start is None:
                        silence_start = now
                    elif (now - silence_start) >= self.config.silence_duration_s:
                        voiced_dur = max(0.0, silence_start - speech_start_ts)
                        if voiced_dur >= self.config.min_speech_duration_s and speech_buf:
                            audio = np.concatenate(speech_buf)
                            # Cap utterance length to 20s to prevent runaway memory
                            max_samples = sr * 20
                            if audio.size > max_samples:
                                audio = audio[-max_samples:]
                            try:
                                self._utterance_queue.put_nowait(audio)
                            except queue.Full:
                                pass
                        speech_buf.clear()
                        in_speech = False
                        silence_start = None

    def _load_whisper(self):
        if self._whisper_model is not None:
            return self._whisper_model
        if self._on_status:
            self._on_status(f"Loading Whisper STT ({self.config.stt_model} on {self.config.stt_device})...")
        from faster_whisper import WhisperModel

        self._whisper_model = WhisperModel(
            self.config.stt_model,
            device=self.config.stt_device,
            compute_type=self.config.stt_compute_type,
        )
        if self._on_status:
            self._on_status("Voice listening ready")
        return self._whisper_model

    def _stt_loop(self) -> None:
        while self._running.is_set():
            try:
                audio = self._utterance_queue.get(timeout=0.2)
            except queue.Empty:
                continue

            try:
                if not self._running.is_set():
                    break
                model = self._load_whisper()
                segments, _info = model.transcribe(
                    audio,
                    language="en",
                    beam_size=1,
                    vad_filter=True,
                    condition_on_previous_text=False,
                )
                if not self._running.is_set():
                    break
                text = " ".join(seg.text.strip() for seg in segments).strip()
                # Filter common whisper silence hallucinations
                if text and text.lower() not in {"thank you.", "thanks for watching.", "you", "."}:
                    self._on_transcript(text)
            except Exception as exc:
                if self._on_status:
                    self._on_status(f"STT error: {exc}")
            finally:
                # Explicitly drop audio reference immediately after transcription
                del audio
