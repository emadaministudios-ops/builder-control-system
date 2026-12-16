param(
    [Parameter(Mandatory=$true)][string]$Source,
    [switch]$Force
)
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "config.ps1")
$VaultPath = Join-Path $PSScriptRoot "credentials.vault"
$MasterCachePath = Join-Path $PSScriptRoot "vault.master.dpapi"
if ((Test-Path -LiteralPath $VaultPath) -and -not $Force) {
    throw "A credential vault already exists. Use -Force only if you intend to replace it."
}
if (!(Test-Path -LiteralPath $Source)) { throw "The encrypted vault backup was not found." }

$SecurePassword = Read-Host "Enter the portable BCS vault master passphrase" -AsSecureString
if ($SecurePassword.Length -lt 16) { throw "The master passphrase must contain at least 16 characters." }
$Pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($SecurePassword)
$PasswordBytes = $null
$ProtectedBytes = $null
try {
    $Password = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($Pointer)
    $env:BCS_CREDENTIAL_VAULT_PASSWORD = $Password
    $Arguments = @("-m", "bcs.credential_vault", "import", "--source", [IO.Path]::GetFullPath($Source), "--vault", $VaultPath)
    if ($Force) { $Arguments += "--overwrite" }
    & $BcsPython @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Vault import failed. Check the master passphrase and source file." }

    Add-Type -AssemblyName System.Security
    $PasswordBytes = [Text.Encoding]::UTF8.GetBytes($Password)
    $ProtectedBytes = [Security.Cryptography.ProtectedData]::Protect(
        $PasswordBytes, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser
    )
    [IO.File]::WriteAllText(
        $MasterCachePath, [Convert]::ToBase64String($ProtectedBytes), [Text.Encoding]::ASCII
    )
    Write-Host "Encrypted BCS vault imported and verified."
    Write-Host "The passphrase is now cached locally using Windows DPAPI for this account."
}
finally {
    $env:BCS_CREDENTIAL_VAULT_PASSWORD = $null
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($Pointer)
    if ($PasswordBytes) { [Array]::Clear($PasswordBytes, 0, $PasswordBytes.Length) }
    if ($ProtectedBytes) { [Array]::Clear($ProtectedBytes, 0, $ProtectedBytes.Length) }
    $Password = $null
}
