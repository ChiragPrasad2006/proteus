param(
    [string]$ModelName = "qwen3.5:9b",
    [string]$ModelsDir = "D:\models",
    [int]$NumCtx = 4096
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path $ModelsDir)) {
    throw "Models directory not found: $ModelsDir"
}

$preferred = Join-Path $ModelsDir "Qwen3.5-9B-Q4_K_M.gguf"
if (Test-Path $preferred) {
    $ggufPath = (Resolve-Path $preferred).Path
} else {
    $match = Get-ChildItem -Path $ModelsDir -Filter "*.gguf" -File |
        Where-Object { $_.Name -imatch "qwen3\.?5.*9b" } |
        Select-Object -First 1
    if (-not $match) {
        throw "Could not find a Qwen 3.5 9B .gguf file in $ModelsDir"
    }
    $ggufPath = $match.FullName
}

$ollamaUrl = "http://127.0.0.1:11434"
$serverUp = $false
try {
    $null = Invoke-RestMethod -Uri "$ollamaUrl/api/tags" -TimeoutSec 2
    $serverUp = $true
} catch {
    $serverUp = $false
}

if (-not $serverUp) {
    Write-Host "Starting Ollama server..."
    Start-Process -FilePath "ollama" -ArgumentList "serve" -WindowStyle Hidden
    $deadline = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Seconds 1
        try {
            $null = Invoke-RestMethod -Uri "$ollamaUrl/api/tags" -TimeoutSec 2
            $serverUp = $true
            break
        } catch { }
    }
    if (-not $serverUp) {
        throw "Ollama server did not respond at $ollamaUrl within 30s."
    }
}

$existing = ollama list 2>$null
if ($LASTEXITCODE -eq 0 -and ($existing -split "`r?`n" | Where-Object { $_ -match "^$([regex]::Escape($ModelName))(\s|$)" })) {
    Write-Host "Model '$ModelName' is already registered in Ollama."
    ollama list
    exit 0
}

$modelfilePath = Join-Path $env:TEMP "proteus-qwen3.5-9b.Modelfile"
$modelfileContent = "FROM $ggufPath`nPARAMETER num_ctx $NumCtx`n"
[System.IO.File]::WriteAllText($modelfilePath, $modelfileContent, [System.Text.UTF8Encoding]::new($false))

try {
    Write-Host "Registering '$ModelName' from $ggufPath (num_ctx=$NumCtx)..."
    ollama create $ModelName -f $modelfilePath
    if ($LASTEXITCODE -ne 0) {
        throw "ollama create failed with exit code $LASTEXITCODE"
    }
} finally {
    Remove-Item -Path $modelfilePath -Force -ErrorAction SilentlyContinue
}

Write-Host "Registered '$ModelName'. Current Ollama models:"
ollama list
