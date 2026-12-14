"""Lifecycle manager for local llama-server.exe (CUDA 13.5, Qwen4 NVMe engram + MTP, Qwen3.5)."""

from __future__ import annotations

import subprocess
import threading
import time
from collections import deque
from pathlib import Path

import httpx

from local_skydive.config import PROJECT_ROOT, AppConfig, ModelProfile


def build_llama_server_command(
    llama_bin: Path,
    profile: ModelProfile,
    *,
    host: str = "127.0.0.1",
    port: int = 8092,
    root: Path = PROJECT_ROOT,
) -> list[str]:
    """Construct an exact, hardware-optimized llama-server command line for a profile."""
    model_path = profile.resolve_path(profile.model_path, root)
    if model_path is None:
        raise ValueError(f"Profile {profile.id!r} is missing model_path")

    cmd: list[str] = [
        str(llama_bin),
        "--host",
        host,
        "--port",
        str(port),
        "-m",
        str(model_path),
        "-c",
        str(profile.ctx_size),
        "-ngl",
        str(profile.n_gpu_layers),
        "-np",
        str(profile.parallel_slots),
        "--jinja",
        "--no-warmup",
    ]

    if profile.mmproj_path:
        mmproj = profile.resolve_path(profile.mmproj_path, root)
        if mmproj is not None:
            cmd.extend(["--mmproj", str(mmproj)])
        if profile.no_mmproj_offload:
            cmd.append("--no-mmproj-offload")

    if profile.engram_path:
        engram = profile.resolve_path(profile.engram_path, root)
        if engram is not None:
            cmd.extend(["--ple", str(engram)])

    if profile.flash_attn:
        cmd.extend(["--flash-attn", "on"])

    if profile.cache_type_k:
        cmd.extend(["-ctk", profile.cache_type_k])
    if profile.cache_type_v:
        cmd.extend(["-ctv", profile.cache_type_v])

    if profile.load_mode:
        cmd.extend(["--load-mode", profile.load_mode])
    if profile.lazy_mode:
        cmd.extend(["--lazy-mode", "on"])

    for override in profile.tensor_overrides:
        cmd.extend(["-ot", override])

    if profile.spec_type:
        cmd.extend(["--spec-type", profile.spec_type])
    if profile.spec_draft_n_max is not None:
        cmd.extend(["--spec-draft-n-max", str(profile.spec_draft_n_max)])

    cmd.extend(profile.extra_args)
    return cmd


def resolve_vram_adapted_profile(
    profile: ModelProfile, free_vram_mb: int | None
) -> tuple[ModelProfile, list[str]]:
    """Adapt heavy Qwen4 launch flags gracefully when desktop apps leave tight GPU VRAM headroom."""
    notes: list[str] = []
    if free_vram_mb is None or profile.backend != "llama-server" or not profile.lazy_mode:
        return profile, notes

    updates: dict[str, object] = {}
    if free_vram_mb < 13400 and profile.mmproj_path and not profile.no_mmproj_offload:
        updates["no_mmproj_offload"] = True
        notes.append(f"free VRAM {free_vram_mb} MiB < 13400 MiB: keeping mmproj on CPU (~860 MiB saved)")
    if free_vram_mb < 12200 and profile.ctx_size > 8192:
        updates["ctx_size"] = 8192
        notes.append(f"free VRAM {free_vram_mb} MiB < 12200 MiB: capping ctx_size to 8192 (~500 MiB saved)")

    if not updates:
        return profile, notes
    return profile.model_copy(update=updates), notes


def _looks_like_vram_oom(log_tail: str) -> bool:
    low = log_tail.lower()
    return any(
        needle in low
        for needle in ("out of memory", "cudaerrormemoryallocation", "failed to allocate", "cudamalloc failed")
    )


class LocalServerManager:
    """Starts, health-checks, switches, and cleanly terminates local `llama-server.exe`."""

    def __init__(self, config: AppConfig, root: Path = PROJECT_ROOT) -> None:
        self.config = config
        self.root = root
        self._proc: subprocess.Popen[str] | None = None
        self._running_profile_id: str | None = None
        self._logs: deque[str] = deque(maxlen=250)
        self._log_thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._abort_startup = threading.Event()

    @property
    def running_profile_id(self) -> str | None:
        return self._running_profile_id

    @property
    def recent_logs(self) -> list[str]:
        return list(self._logs)

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def health_url(self) -> str:
        return f"http://{self.config.server_host}:{self.config.server_port}/health"

    def is_healthy(self, timeout_s: float = 1.5, *, backend: str | None = None) -> bool:
        target_backend = backend or self.config.current_profile.backend
        if target_backend == "ollama":
            try:
                resp = httpx.get(
                    self.config.ollama_base_url.rstrip("/") + "/models",
                    timeout=timeout_s,
                )
                return resp.status_code == 200
            except Exception:
                return False
        try:
            resp = httpx.get(self.health_url(), timeout=timeout_s)
            return resp.status_code == 200
        except Exception:
            return False

    def ensure_started(self, profile_id: str | None = None, startup_timeout_s: float = 120.0) -> None:
        """Start (or restart on profile switch) llama-server and wait until /health returns 200."""
        with self._lock:
            self._abort_startup.clear()
            target_id = profile_id or self.config.active_profile
            profile = self.config.profiles[target_id]

            if profile.backend == "ollama":
                self._stop_locked()
                if not self.is_healthy(timeout_s=2.0, backend="ollama"):
                    raise RuntimeError(
                        f"Ollama server not reachable at {self.config.ollama_base_url}. "
                        "Start Ollama or choose a llama-server profile."
                    )
                self.config.active_profile = target_id
                self._running_profile_id = target_id
                return

            if self.is_running() and self._running_profile_id == target_id and self.is_healthy(backend="llama-server"):
                self.config.active_profile = target_id
                return

            self._stop_locked()

            llama_bin = self.config.resolve_llama_server(self.root)
            if not llama_bin.exists():
                raise FileNotFoundError(
                    f"llama-server.exe not found at {llama_bin}. Run scripts/setup_runtime.ps1."
                )
            if not profile.is_installed(self.root):
                raise FileNotFoundError(
                    f"Model weights or mmproj missing for profile {target_id!r}. "
                    "Run scripts/setup_runtime.ps1 to download."
                )

            vram = query_gpu_vram_mb()
            free_vram_mb = (vram[1] - vram[0]) if vram is not None else None
            launch_profile, adapt_notes = resolve_vram_adapted_profile(profile, free_vram_mb)

            try:
                self._launch_and_wait_locked(
                    llama_bin,
                    launch_profile,
                    startup_timeout_s=startup_timeout_s,
                    notes=adapt_notes,
                )
            except RuntimeError as exc:
                # Automatic one-shot OOM fallback if VRAM spiked right as llama-server allocated
                if (
                    launch_profile.lazy_mode
                    and _looks_like_vram_oom(str(exc))
                    and (not launch_profile.no_mmproj_offload or launch_profile.ctx_size > 8192)
                    and not self._abort_startup.is_set()
                ):
                    fallback = launch_profile.model_copy(
                        update={
                            "no_mmproj_offload": bool(launch_profile.mmproj_path),
                            "ctx_size": min(launch_profile.ctx_size, 8192),
                        }
                    )
                    self._launch_and_wait_locked(
                        llama_bin,
                        fallback,
                        startup_timeout_s=startup_timeout_s,
                        notes=["Retrying after CUDA OOM with CPU mmproj + 8192 ctx"],
                    )
                else:
                    raise

            self.config.active_profile = target_id
            self._running_profile_id = target_id

    def _launch_and_wait_locked(
        self,
        llama_bin: Path,
        profile: ModelProfile,
        *,
        startup_timeout_s: float,
        notes: list[str],
    ) -> None:
        cmd = build_llama_server_command(
            llama_bin,
            profile,
            host=self.config.server_host,
            port=self.config.server_port,
            root=self.root,
        )
        self._logs.clear()
        for note in notes:
            self._logs.append(f"[LocalServerManager] VRAM-adaptive tuning: {note}")
        self._logs.append(f"[LocalServerManager] Launching: {' '.join(cmd)}")

        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(llama_bin.parent),
            creationflags=creation_flags,
        )
        self._log_thread = threading.Thread(
            target=self._drain_logs,
            args=(self._proc,),
            name="skydive-llama-logs",
            daemon=True,
        )
        self._log_thread.start()

        deadline = time.monotonic() + startup_timeout_s
        while time.monotonic() < deadline:
            if self._abort_startup.is_set():
                self._stop_locked()
                raise RuntimeError("llama-server startup aborted by shutdown")
            if self._proc is None or self._proc.poll() is not None:
                code = self._proc.returncode if self._proc is not None else -1
                tail = "\n".join(list(self._logs)[-25:])
                self._stop_locked()
                raise RuntimeError(
                    f"llama-server exited prematurely (code {code}):\n{tail}"
                )
            if self.is_healthy(timeout_s=1.0, backend="llama-server"):
                return
            self._abort_startup.wait(0.25)

        tail = "\n".join(list(self._logs)[-25:])
        self._stop_locked()
        raise TimeoutError(
            f"llama-server failed to become healthy within {startup_timeout_s:.0f}s:\n{tail}"
        )

    def stop(self) -> None:
        # Signal startup abort BEFORE acquiring _lock so shutdown never blocks on a 120s boot loop
        self._abort_startup.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        with self._lock:
            self._stop_locked()

    def _stop_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._running_profile_id = None
        if proc is None:
            return
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=3.0)
                except Exception:
                    pass

    def _drain_logs(self, proc: subprocess.Popen[str]) -> None:
        if proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                self._logs.append(line.rstrip())
        except Exception:
            pass


def query_gpu_vram_mb() -> tuple[int, int] | None:
    """Return (used_mb, total_mb) from nvidia-smi, or None if unavailable."""
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=2.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).strip()
        first_line = out.splitlines()[0]
        used_s, total_s = [p.strip() for p in first_line.split(",")]
        return int(used_s), int(total_s)
    except Exception:
        return None
