<#
.SYNOPSIS
  Sets up Local Skydive runtime (llama.cpp CUDA 13.5 x64) and downloads curated Qwen4 / Qwen3.5 GGUFs.
#>
param(
  [ValidateSet("all", "qwen3.5", "qwen4", "runtime-only")]
  [string]$Target = "all",
  [string]$LlamaRelease = "b13269"
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$RuntimeDir = Join-Path $Root ".runtime\llama-cpp"
$TmpDir = Join-Path $Root ".runtime\downloads"

New-Item -ItemType Directory -Force -Path $RuntimeDir, $TmpDir | Out-Null

function Get-ResumableFile([string]$Url, [string]$OutPath) {
  $dir = Split-Path -Parent $OutPath
  New-Item -ItemType Directory -Force -Path $dir | Out-Null
  $name = Split-Path -Leaf $OutPath
  Write-Host "[$(Get-Date -Format 'HH:mm:ss')] Downloading $name ..." -ForegroundColor Cyan
  & curl.exe -fL --retry 5 --retry-delay 3 -C - --progress-bar -o $OutPath $Url
  if ($LASTEXITCODE -ne 0) { throw "Failed downloading $Url" }
}

if (-not (Test-Path (Join-Path $RuntimeDir "llama-server.exe"))) {
  $assets = @(
    @{ url = "https://github.com/ggml-org/llama.cpp/releases/download/$LlamaRelease/llama-$LlamaRelease-bin-win-cuda-13.5-x64.zip"; out = "$TmpDir\llama-$LlamaRelease-cuda135.zip" },
    @{ url = "https://github.com/ggml-org/llama.cpp/releases/download/$LlamaRelease/cudart-llama-bin-win-cuda-13.5-x64.zip"; out = "$TmpDir\cudart-cuda135.zip" }
  )
  foreach ($a in $assets) {
    Get-ResumableFile $a.url $a.out
    Expand-Archive -Path $a.out -DestinationPath $RuntimeDir -Force
  }
  Remove-Item -Path $TmpDir -Recurse -Force -ErrorAction SilentlyContinue
  Write-Host "llama.cpp $LlamaRelease (CUDA 13.5) installed in $RuntimeDir" -ForegroundColor Green
} else {
  Write-Host "llama-server.exe already installed in $RuntimeDir" -ForegroundColor Green
}

if ($Target -in @("all", "qwen3.5")) {
  $q35Dir = Join-Path $Root "models\qwen3.5-9b-ud-q4-k-xl"
  Get-ResumableFile "https://huggingface.co/unsloth/Qwen3.5-9B-GGUF/resolve/main/Qwen3.5-9B-UD-Q4_K_XL.gguf" "$q35Dir\Qwen3.5-9B-UD-Q4_K_XL.gguf"
  Get-ResumableFile "https://huggingface.co/unsloth/Qwen3.5-9B-GGUF/resolve/main/mmproj-BF16.gguf" "$q35Dir\mmproj-BF16.gguf"
}

if ($Target -in @("all", "qwen4")) {
  $q4Dir = Join-Path $Root "models\qwen4-35b-a3b-ud-iq2-xxs"
  Get-ResumableFile "https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/resolve/main/mmproj-BF16.gguf" "$q4Dir\mmproj-BF16.gguf"
  Get-ResumableFile "https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/resolve/main/UD-IQ2_XXS/Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf" "$q4Dir\Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf"
  Get-ResumableFile "https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/resolve/main/UD-IQ2_XXS/Qwen4-35B-A3B-UD-IQ2_XXS-00002-of-00002.gguf" "$q4Dir\Qwen4-35B-A3B-UD-IQ2_XXS-00002-of-00002.gguf"
}

Write-Host "Setup complete!" -ForegroundColor Green
