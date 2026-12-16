$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "config.ps1")

$logDir = Join-Path $PSScriptRoot "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$pidFile = Join-Path $PSScriptRoot "bcs-api.pid"
$outLog = Join-Path $logDir "bcs.out.log"
$errLog = Join-Path $PSScriptRoot "logs\bcs.err.log"

if (Test-Path -LiteralPath $pidFile) {
    $existingPid = 0
    [void][int]::TryParse((Get-Content -LiteralPath $pidFile -Raw).Trim(), [ref]$existingPid)
    if ($existingPid -gt 0 -and (Get-Process -Id $existingPid -ErrorAction SilentlyContinue)) {
        try {
            $health = Invoke-RestMethod -Uri "http://127.0.0.1:8000/health" -TimeoutSec 3
            Write-Output "BCS is already running. Health: $($health.status)"
            Write-Output "Dashboard: http://127.0.0.1:8000/dashboard/"
            return
        } catch {}
    }
    Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
}

# Ollama is optional. BCS must start even if the local model is unavailable.
if (!(Get-Process -Name "ollama" -ErrorAction SilentlyContinue)) {
    if ($BcsOllama -and (Test-Path -LiteralPath $BcsOllama)) {
        try {
            Start-Process -FilePath $BcsOllama -ArgumentList "serve" `
                -WindowStyle Hidden `
                -RedirectStandardOutput (Join-Path $logDir "ollama.out.log") `
                -RedirectStandardError (Join-Path $logDir "ollama.err.log") |
                Out-Null
            Write-Output "Ollama startup requested as an optional fallback."
        }
        catch {
            Write-Warning "Ollama could not start. Continuing without local fallback."
        }
    }
    else {
        Write-Warning "Ollama executable unavailable. Continuing without local fallback."
    }
}

$serverArguments = @("-m", "uvicorn", "bcs.api:create_app", "--factory", "--host", "127.0.0.1", "--port", "8000")
if ($env:BCS_CREDENTIAL_VAULT_PATH -and (Test-Path -LiteralPath $env:BCS_CREDENTIAL_VAULT_PATH)) {
    # The vault runner decrypts provider keys in memory, removes the passphrase
    # from its environment, then replaces itself with the API process.
    $arguments = @("-m", "bcs.credential_vault", "run", "--vault", $env:BCS_CREDENTIAL_VAULT_PATH, "--") + $serverArguments
} else {
    $arguments = $serverArguments
}
$process = Start-Process -FilePath $BcsPython -ArgumentList $arguments -WorkingDirectory $BcsRoot -WindowStyle Hidden -RedirectStandardOutput $outLog -RedirectStandardError $errLog -PassThru
$env:BCS_CREDENTIAL_VAULT_PASSWORD = $null
Set-Content -LiteralPath $pidFile -Value $process.Id -NoNewline

$health = $null
for ($attempt = 0; $attempt -lt 30; $attempt++) {
    if (-not (Get-Process -Id $process.Id -ErrorAction SilentlyContinue)) { break }
    try {
        $health = Invoke-RestMethod -Uri "http://127.0.0.1:8000/health" -TimeoutSec 2
        break
    } catch {
        Start-Sleep -Seconds 1
    }
}
if ($null -eq $health) {
    Write-Output "BCS did not become healthy within 30 seconds. Recent error log:"
    if (Test-Path -LiteralPath $errLog) { Get-Content -LiteralPath $errLog -Tail 40 }
    throw "BCS API process did not become healthy."
}
Write-Output "BCS started. Health: $($health.status)"
Write-Output "Providers: $($health.model_provider_ids -join ', ')"
Write-Output "Workspaces: $($health.project_workspaces)"
Write-Output "Build execution: $($health.build_execution)"
Write-Output "Executable QA: $($health.executable_qa)"
Write-Output "Dashboard: http://127.0.0.1:8000/dashboard/"
Write-Output "Local bearer token is stored in: $BcsTokenFile"

