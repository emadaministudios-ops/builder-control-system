param([Parameter(Mandatory=$true)][string]$Destination)
$ErrorActionPreference = "Stop"
$VaultPath = Join-Path $PSScriptRoot "credentials.vault"
if (!(Test-Path -LiteralPath $VaultPath)) { throw "No BCS credential vault exists to export." }
$Target = [IO.Path]::GetFullPath($Destination)
if (Test-Path -LiteralPath $Target) { throw "The backup destination already exists; choose a new filename." }
$Parent = Split-Path -Parent $Target
if ($Parent) { New-Item -ItemType Directory -Force -Path $Parent | Out-Null }
Copy-Item -LiteralPath $VaultPath -Destination $Target
Write-Host "Encrypted BCS vault backup exported to: $Target"
Write-Host "This file is encrypted. Keep the master passphrase separately; never copy vault.master.dpapi to another PC."
