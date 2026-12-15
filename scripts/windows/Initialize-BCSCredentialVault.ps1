param([switch]$Force)
$ErrorActionPreference = "Stop"

. (Join-Path $PSScriptRoot "config.ps1")
$VaultPath = Join-Path $PSScriptRoot "credentials.vault"
$MasterCachePath = Join-Path $PSScriptRoot "vault.master.dpapi"
if ((Test-Path -LiteralPath $VaultPath) -and -not $Force) {
    throw "A credential vault already exists. Use -Force only if you intend to replace it."
}

$First = Read-Host "Choose a portable BCS vault master passphrase (16+ characters)" -AsSecureString
$Second = Read-Host "Confirm the BCS vault master passphrase" -AsSecureString
if ($First.Length -lt 16) { throw "The master passphrase must contain at least 16 characters." }

$FirstPointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($First)
$SecondPointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($Second)
$PasswordBytes = $null
$ProtectedBytes = $null
try {
    $Password = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($FirstPointer)
    $Confirmation = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($SecondPointer)
    if ($Password -cne $Confirmation) { throw "The passphrases did not match. Nothing was saved." }

    $env:BCS_CREDENTIAL_VAULT_PASSWORD = $Password
    $Arguments = @("-m", "bcs.credential_vault", "create", "--vault", $VaultPath)
    if ($Force) { $Arguments += "--overwrite" }
    & $BcsPython @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Credential vault creation failed. No plaintext key file was created." }

    Add-Type -AssemblyName System.Security
    $PasswordBytes = [Text.Encoding]::UTF8.GetBytes($Password)
    $ProtectedBytes = [Security.Cryptography.ProtectedData]::Protect(
        $PasswordBytes, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser
    )
    [IO.File]::WriteAllText(
        $MasterCachePath, [Convert]::ToBase64String($ProtectedBytes), [Text.Encoding]::ASCII
    )
    Write-Host "BCS credential vault initialized."
    Write-Host "Portable encrypted vault: $VaultPath"
    Write-Host "Local DPAPI passphrase cache created for this Windows account."
    Write-Host "For a new PC, copy only credentials.vault and use the same master passphrase once."
}
finally {
    $env:BCS_CREDENTIAL_VAULT_PASSWORD = $null
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($FirstPointer)
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($SecondPointer)
    if ($PasswordBytes) { [Array]::Clear($PasswordBytes, 0, $PasswordBytes.Length) }
    if ($ProtectedBytes) { [Array]::Clear($ProtectedBytes, 0, $ProtectedBytes.Length) }
    $Password = $null
    $Confirmation = $null
}
