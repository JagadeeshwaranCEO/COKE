"""Start the local Google OpenAI-compatible proxy on 127.0.0.1:8787."""

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$keyFile = Join-Path $PSScriptRoot ".google-api-key"
if (-not $env:GOOGLE_API_KEY -and -not (Test-Path $keyFile)) {
    throw "Missing test/.google-api-key (or GOOGLE_API_KEY). The key file is git-ignored."
}
python -u (Join-Path $PSScriptRoot "model_proxy.py") @args
