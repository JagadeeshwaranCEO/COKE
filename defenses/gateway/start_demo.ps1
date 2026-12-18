$ErrorActionPreference = "Stop"
Set-Location -LiteralPath (Join-Path $PSScriptRoot "../..")
$model = "qwen2.5:3b-instruct-q4_K_M"
$models = ollama list
if ($LASTEXITCODE -ne 0 -or -not ($models -match [regex]::Escape($model))) {
    throw "Start Ollama and install $model before the demo."
}
Write-Host "Warming up $model on the local Ollama server..."
$payload = @{model=$model; keep_alive="30m"; stream=$false} | ConvertTo-Json
Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/generate" -Method Post -Body $payload -ContentType "application/json" -TimeoutSec 150 | Out-Null
Write-Host "Open http://127.0.0.1:8768 when the server is ready. Press Ctrl+C to stop."
python -m defenses.gateway.live_demo
