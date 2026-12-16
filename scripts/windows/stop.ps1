$ErrorActionPreference = "Stop"
$pidFile = Join-Path $PSScriptRoot "bcs-api.pid"
if (!(Test-Path -LiteralPath $pidFile)) {
    Write-Output "BCS API has no saved PID file."
    exit 0
}
$processId = 0
[void][int]::TryParse((Get-Content -LiteralPath $pidFile -Raw).Trim(), [ref]$processId)
if ($processId -gt 0 -and (Get-Process -Id $processId -ErrorAction SilentlyContinue)) {
    # The encrypted-vault launcher supervises Uvicorn as a child process.
    & "$env:SystemRoot\System32\taskkill.exe" /PID $processId /T /F | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Stop-Process -Id $processId -Force -ErrorAction SilentlyContinue
    }
    Write-Output "Stopped BCS API process tree $processId."
} else {
    Write-Output "BCS API process is not running."
}
Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
