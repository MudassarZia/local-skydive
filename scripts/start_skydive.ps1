<#
.SYNOPSIS
  Launch Local Skydive on Windows 11.
#>
param(
  [string]$Profile = "",
  [ValidateSet("act", "guide")]
  [string]$Mode = "act",
  [switch]$NoVoice,
  [switch]$NoTts
)

$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
$Python = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) {
  throw "Virtual environment not found at $Python. Run 'uv sync' first."
}

$argsList = @("-m", "local_skydive", "--mode", $Mode)
if ($Profile) { $argsList += @("--profile", $Profile) }
if ($NoVoice) { $argsList += "--no-voice" }
if ($NoTts) { $argsList += "--no-tts" }

& $Python @argsList
