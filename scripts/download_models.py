"""Fast resumable HuggingFace (hf_xet) model downloader for Local Skydive profiles."""

from __future__ import annotations

import argparse
import shutil
import time
from pathlib import Path

from huggingface_hub import hf_hub_download

from local_skydive.config import PROJECT_ROOT

MODEL_SPECS: dict[str, list[tuple[str, str, str]]] = {
    "qwen3.5-9b": [
        (
            "unsloth/Qwen3.5-9B-GGUF",
            "Qwen3.5-9B-UD-Q4_K_XL.gguf",
            "models/qwen3.5-9b-ud-q4-k-xl/Qwen3.5-9B-UD-Q4_K_XL.gguf",
        ),
        (
            "unsloth/Qwen3.5-9B-GGUF",
            "mmproj-BF16.gguf",
            "models/qwen3.5-9b-ud-q4-k-xl/mmproj-BF16.gguf",
        ),
    ],
    "qwen4-35b-a3b": [
        (
            "unsloth/Qwen4-35B-A3B-GGUF",
            "mmproj-BF16.gguf",
            "models/qwen4-35b-a3b-ud-iq2-xxs/mmproj-BF16.gguf",
        ),
        (
            "unsloth/Qwen4-35B-A3B-GGUF",
            "UD-IQ2_XXS/Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf",
            "models/qwen4-35b-a3b-ud-iq2-xxs/Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf",
        ),
        (
            "unsloth/Qwen4-35B-A3B-GGUF",
            "UD-IQ2_XXS/Qwen4-35B-A3B-UD-IQ2_XXS-00002-of-00002.gguf",
            "models/qwen4-35b-a3b-ud-iq2-xxs/Qwen4-35B-A3B-UD-IQ2_XXS-00002-of-00002.gguf",
        ),
    ],
}


def download_group(group_name: str, root: Path = PROJECT_ROOT) -> None:
    specs = MODEL_SPECS[group_name]
    for repo_id, filename, rel_dest in specs:
        dest = root / rel_dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        t0 = time.perf_counter()
        print(f"[{group_name}] Downloading {repo_id}/{filename} ...", flush=True)
        local_dir = dest.parent
        # Download directly into target dir without duplicating large GGUFs
        downloaded = Path(
            hf_hub_download(
                repo_id=repo_id,
                filename=filename,
                local_dir=str(local_dir),
            )
        )
        if downloaded.resolve() != dest.resolve():
            shutil.move(str(downloaded), str(dest))
            # Remove empty intermediate subfolder (e.g. UD-IQ2_XXS/) if created
            try:
                if downloaded.parent != local_dir and not any(downloaded.parent.iterdir()):
                    downloaded.parent.rmdir()
            except OSError:
                pass
        gb = dest.stat().st_size / (1024**3)
        dt = time.perf_counter() - t0
        mbps = (dest.stat().st_size / (1024**2)) / max(0.1, dt)
        print(f"[{group_name}] Ready {dest.name} ({gb:.2f} GB in {dt:.1f}s, {mbps:.1f} MB/s)", flush=True)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Download Local Skydive GGUF models via HuggingFace Xet.")
    p.add_argument(
        "targets",
        nargs="*",
        default=["qwen3.5-9b", "qwen4-35b-a3b"],
        choices=list(MODEL_SPECS.keys()),
    )
    args = p.parse_args(argv)
    for t in args.targets:
        download_group(t)
    print("ALL REQUESTED MODELS READY!", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
