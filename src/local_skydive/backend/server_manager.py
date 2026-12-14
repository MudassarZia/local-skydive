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

    def is_healthy(self, timeout_s: float = 1.5) -> bool:
        if self.config.current_profile.backend == "ollama":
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
            target_id = profile_id or self.config.active_profile
            profile = self.config.profiles[target_id]
            self.config.active_profile = target_id

            if profile.backend == "ollama":
                self._stop_locked()
                if not self.is_healthy(timeout_s=2.0):
                    raise RuntimeError(
                        f"Ollama server not reachable at {self.config.ollama_base_url}. "
                        "Start Ollama or choose a llama-server profile."
                    )
                self._running_profile_id = target_id
                return

            if self.is_running() and self._running_profile_id == target_id and self.is_healthy():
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

            cmd = build_llama_server_command(
                llama_bin,
                profile,
                host=self.config.server_host,
                port=self.config.server_port,
                root=self.root,
            )
            self._logs.clear()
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
                if self._proc.poll() is not None:
                    tail = "\n".join(list(self._logs)[-25:])
                    raise RuntimeError(
                        f"llama-server exited prematurely (code {self._proc.returncode}):\n{tail}"
                    )
                if self.is_healthy(timeout_s=1.0):
                    self._running_profile_id = target_id
                    return
                time.sleep(0.35)

            tail = "\n".join(list(self._logs)[-25:])
            self._stop_locked()
            raise TimeoutError(
                f"llama-server failed to become healthy within {startup_timeout_s:.0f}s:\n{tail}"
            )

    def stop(self) -> None:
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
