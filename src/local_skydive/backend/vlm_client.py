"""Async streaming OpenAI-compatible VLM client for llama-server / Ollama."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from local_skydive.config import AppConfig, ModelProfile


@dataclass(frozen=True)
class InferenceMetrics:
    ttft_ms: float
    total_ms: float
    completion_tokens: int
    tokens_per_sec: float


@dataclass(frozen=True)
class VLMResult:
    content: str
    reasoning: str
    metrics: InferenceMetrics
    cancelled: bool = False


class VLMClient:
    """Streams multimodal chat completions from local llama-server or Ollama.

    Supports immediate cancellation via a threading.Event so human override or Escx2
    aborts in-flight generation immediately without waiting for completion.
    """

    def __init__(self, config: AppConfig) -> None:
        self.config = config

    def build_payload(
        self,
        messages: list[dict[str, object]],
        profile: ModelProfile | None = None,
        *,
        stream: bool = True,
    ) -> dict[str, object]:
        prof = profile or self.config.current_profile
        payload: dict[str, object] = {
            "model": prof.model_path if prof.backend == "ollama" else prof.id,
            "messages": messages,
            "temperature": prof.temperature,
            "top_p": prof.top_p,
            "max_tokens": prof.max_tokens,
            "stream": stream,
        }
        if prof.backend == "llama-server":
            payload["top_k"] = prof.top_k
            payload["cache_prompt"] = True
            chat_kwargs: dict[str, object] = {"enable_thinking": prof.enable_thinking}
            if prof.reasoning_effort is not None:
                chat_kwargs["reasoning_effort"] = prof.reasoning_effort
            payload["chat_template_kwargs"] = chat_kwargs
        return payload

    def complete_streaming(
        self,
        messages: list[dict[str, object]],
        *,
        profile: ModelProfile | None = None,
        cancel_event: threading.Event | None = None,
        on_token: Callable[[str], None] | None = None,
        timeout_s: float = 90.0,
    ) -> VLMResult:
        """Synchronously stream tokens (safe inside worker thread) with instant cancellation."""
        prof = profile or self.config.current_profile
        url = self.config.api_base_url_for(prof).rstrip("/") + "/chat/completions"
        payload = self.build_payload(messages, profile=prof, stream=True)

        t_start = time.perf_counter()
        if cancel_event is not None and cancel_event.is_set():
            return VLMResult(
                content="",
                reasoning="",
                metrics=InferenceMetrics(ttft_ms=0.0, total_ms=0.0, completion_tokens=0, tokens_per_sec=0.0),
                cancelled=True,
            )

        t_first: float | None = None
        content_chunks: list[str] = []
        reasoning_chunks: list[str] = []
        token_count = 0
        cancelled = False

        timeout = httpx.Timeout(connect=10.0, read=timeout_s, write=30.0, pool=10.0)
        done_event = threading.Event()
        client = httpx.Client(timeout=timeout)
        watcher: threading.Thread | None = None
        if cancel_event is not None:
            def _watch_cancel() -> None:
                while not done_event.is_set():
                    if cancel_event.is_set():
                        try:
                            client.close()
                        except Exception:
                            pass
                        return
                    done_event.wait(0.03)

            watcher = threading.Thread(target=_watch_cancel, name="skydive-vlm-cancel", daemon=True)
            watcher.start()

        try:
            with client.stream(
                "POST",
                url,
                json=payload,
                headers={"Authorization": "Bearer local-skydive"},
            ) as resp:
                resp.raise_for_status()
                for raw_line in resp.iter_lines():
                    if cancel_event is not None and cancel_event.is_set():
                        cancelled = True
                        break
                    line = raw_line.strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    rc = delta.get("reasoning_content") or delta.get("reasoning") or ""
                    if rc:
                        if t_first is None:
                            t_first = time.perf_counter()
                        reasoning_chunks.append(rc)
                        token_count += 1
                    txt = delta.get("content") or ""
                    if txt:
                        if t_first is None:
                            t_first = time.perf_counter()
                        content_chunks.append(txt)
                        token_count += 1
                        if on_token:
                            on_token(txt)

                    timings = chunk.get("timings")
                    if isinstance(timings, dict) and timings.get("predicted_n"):
                        token_count = max(token_count, int(timings["predicted_n"]))
        except Exception:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
            else:
                raise
        finally:
            done_event.set()
            try:
                client.close()
            except Exception:
                pass
            if watcher is not None and watcher.is_alive():
                watcher.join(timeout=0.5)

        t_end = time.perf_counter()
        total_ms = (t_end - t_start) * 1000.0
        ttft_ms = ((t_first - t_start) * 1000.0) if t_first is not None else total_ms
        decode_s = max(0.001, (t_end - (t_first or t_start)))
        tps = token_count / decode_s if token_count > 0 else 0.0

        return VLMResult(
            content="".join(content_chunks),
            reasoning="".join(reasoning_chunks),
            metrics=InferenceMetrics(
                ttft_ms=round(ttft_ms, 1),
                total_ms=round(total_ms, 1),
                completion_tokens=token_count,
                tokens_per_sec=round(tps, 1),
            ),
            cancelled=cancelled,
        )
