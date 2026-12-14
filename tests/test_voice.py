"""Unit tests for CPU voice pipeline: VAD onset filtering, thread join on stop, and TTS engines."""

from __future__ import annotations

import sys
import threading
import time
import types
from pathlib import Path

import numpy as np
import pytest

from local_skydive.config import VoiceConfig
from local_skydive.voice.stt import LocalVoiceListener
from local_skydive.voice.tts import LocalVoiceSpeaker


def test_vad_ignores_transient_clicks_triggers_on_consecutive_frames_and_joins_on_stop() -> None:
    cfg = VoiceConfig(
        enabled=True,
        sample_rate=16000,
        vad_energy_threshold=0.02,
        vad_onset_frames=3,
        silence_duration_s=0.15,
        min_speech_duration_s=0.05,
        tts_echo_guard=False,
    )
    speech_starts: list[float] = []
    listener = LocalVoiceListener(
        config=cfg,
        on_transcript=lambda _t: None,
        on_speech_start=lambda: speech_starts.append(time.monotonic()),
    )

    block = int(cfg.sample_rate * 0.03)
    quiet = np.zeros(block, dtype=np.float32)
    loud = np.full(block, 0.2, dtype=np.float32)

    # Start VAD and STT threads directly without requiring a physical microphone device
    listener._running.set()
    listener._vad_thread = threading.Thread(target=listener._vad_loop, daemon=True)
    listener._stt_thread = threading.Thread(target=listener._stt_loop, daemon=True)
    listener._vad_thread.start()
    listener._stt_thread.start()

    try:
        # 1. Single 30ms transient click + quiet -> must NOT trigger speech start / barge-in
        listener._audio_queue.put(loud)
        listener._audio_queue.put(quiet)
        listener._audio_queue.put(quiet)
        time.sleep(0.08)
        assert speech_starts == []

        # 2. Two-frame (60ms) clack + quiet -> STILL below onset_frames=3 -> must NOT trigger
        listener._audio_queue.put(loud)
        listener._audio_queue.put(loud)
        listener._audio_queue.put(quiet)
        time.sleep(0.08)
        assert speech_starts == []

        # 3. Three consecutive voiced frames (90ms) -> MUST trigger speech start exactly once
        listener._audio_queue.put(loud)
        listener._audio_queue.put(loud)
        listener._audio_queue.put(loud)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and not speech_starts:
            time.sleep(0.01)
        assert len(speech_starts) == 1
    finally:
        vad_t = listener._vad_thread
        stt_t = listener._stt_thread
        listener.stop()
        # stop() MUST join both threads and clear references + audio queues
        assert vad_t is not None and not vad_t.is_alive()
        assert stt_t is not None and not stt_t.is_alive()
        assert listener._vad_thread is None
        assert listener._stt_thread is None
        assert listener._audio_queue.empty()
        assert listener._utterance_queue.empty()


def test_tts_initial_last_speaking_ts_and_kokoro_backend_with_barge_in_and_sapi_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Fresh speaker initializes _last_speaking_ts to -10.0 so is_speaking is False even at t~0
    cfg_auto = VoiceConfig(tts_enabled=True, tts_engine="auto")
    spk_fresh = LocalVoiceSpeaker(cfg_auto)
    assert spk_fresh._last_speaking_ts == -10.0
    monkeypatch.setattr(time, "monotonic", lambda: 0.05)
    assert spk_fresh.is_speaking is False
    monkeypatch.undo()

    # 2. Auto engine without kokoro assets falls back cleanly to SAPI
    spk_sapi = LocalVoiceSpeaker(
        VoiceConfig(
            tts_enabled=True,
            tts_engine="auto",
            kokoro_model_path=str(tmp_path / "missing.onnx"),
            kokoro_voices_path=str(tmp_path / "missing.bin"),
        )
    )
    spk_sapi.start()
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and spk_sapi.active_engine == "none":
            time.sleep(0.02)
        assert spk_sapi.active_engine == "sapi"
    finally:
        spk_sapi.stop()

    # 3. Optional kokoro-onnx engine loads when assets & package exist, plays audio, and cancels on barge-in
    model_file = tmp_path / "kokoro-v1.0.onnx"
    voices_file = tmp_path / "voices-v1.0.bin"
    model_file.write_bytes(b"fake-onnx")
    voices_file.write_bytes(b"fake-voices")

    created_texts: list[str] = []
    written_chunks: list[int] = []

    class _FakeKokoro:
        def __init__(self, mpath: str, vpath: str) -> None:
            assert mpath == str(model_file)
            assert vpath == str(voices_file)

        def create(self, text: str, *, voice: str, speed: float, lang: str):
            created_texts.append(text)
            # Return 1.0s of 24kHz audio (~33 chunks of 30ms) so barge-in can interrupt mid-stream
            return np.zeros(24000, dtype=np.float32), 24000

    class _FakeOutputStream:
        aborted = False

        def __init__(self, **kwargs: object) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def abort(self) -> None:
            _FakeOutputStream.aborted = True

        def write(self, block: np.ndarray) -> None:
            written_chunks.append(int(block.size))
            time.sleep(0.015)

    fake_kokoro_mod = types.ModuleType("kokoro_onnx")
    fake_kokoro_mod.Kokoro = _FakeKokoro  # type: ignore[attr-defined]
    fake_sd_mod = types.ModuleType("sounddevice")
    fake_sd_mod.OutputStream = _FakeOutputStream  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "kokoro_onnx", fake_kokoro_mod)
    monkeypatch.setitem(sys.modules, "sounddevice", fake_sd_mod)

    spk_kokoro = LocalVoiceSpeaker(
        VoiceConfig(
            tts_enabled=True,
            tts_engine="kokoro",
            kokoro_model_path=str(model_file),
            kokoro_voices_path=str(voices_file),
        )
    )
    spk_kokoro.start()
    try:
        spk_kokoro.speak("Hello from Kokoro neural TTS")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and len(written_chunks) < 2:
            time.sleep(0.01)
        assert spk_kokoro.active_engine == "kokoro"
        assert created_texts == ["Hello from Kokoro neural TTS"]
        # Barge-in cancellation must stop playback early and abort buffered output immediately
        spk_kokoro.cancel_current()
        time.sleep(0.08)
        assert len(written_chunks) < 20
        assert _FakeOutputStream.aborted is True
    finally:
        spk_kokoro.stop()
        assert spk_kokoro.is_speaking is False
        assert spk_kokoro.active_engine == "none"


def test_vad_enforces_min_voiced_duration_and_stop_suppresses_stale_transcript() -> None:
    cfg = VoiceConfig(
        enabled=True,
        sample_rate=16000,
        vad_energy_threshold=0.02,
        vad_onset_frames=3,
        silence_duration_s=0.22,
        min_speech_duration_s=0.20,
        tts_echo_guard=False,
    )
    transcripts: list[str] = []
    listener = LocalVoiceListener(config=cfg, on_transcript=transcripts.append)

    block = int(cfg.sample_rate * 0.03)
    quiet = np.zeros(block, dtype=np.float32)
    loud = np.full(block, 0.2, dtype=np.float32)

    listener._running.set()
    listener._vad_thread = threading.Thread(target=listener._vad_loop, daemon=True)
    listener._vad_thread.start()
    try:
        # 3 voiced frames (~90ms < min_speech_duration_s=200ms) + 260ms silence must NOT emit an utterance!
        for _ in range(3):
            listener._audio_queue.put(loud)
            time.sleep(0.02)
        for _ in range(10):
            listener._audio_queue.put(quiet)
            time.sleep(0.03)
        assert listener._utterance_queue.empty() is True
    finally:
        listener.stop()

    # Calling stop() mid-transcription must NOT invoke on_transcript after stop completes
    class _SlowSeg:
        text = "stale transcript"

    class _SlowWhisper:
        def transcribe(self, audio, **kwargs):
            time.sleep(0.15)
            return [_SlowSeg()], None

    listener2 = LocalVoiceListener(config=cfg, on_transcript=transcripts.append)
    listener2._whisper_model = _SlowWhisper()
    listener2._running.set()
    listener2._stt_thread = threading.Thread(target=listener2._stt_loop, daemon=True)
    listener2._stt_thread.start()
    listener2._utterance_queue.put(np.zeros(4800, dtype=np.float32))
    time.sleep(0.03)
    listener2.stop()
    assert transcripts == []
