$ErrorActionPreference = "Stop"

$BcsDocuments = Split-Path -Parent $PSScriptRoot
$BcsRoot = Join-Path $BcsDocuments "BCS-Updated-Source"
$BcsGeneratedRoot = Join-Path $BcsDocuments "BCS-Generated-Projects"
$BcsTokenFile = Join-Path $PSScriptRoot "bcs.local.token"

$BcsPython = [Environment]::GetEnvironmentVariable("BCS_PYTHON", "User")
if (!$BcsPython -or !(Test-Path -LiteralPath $BcsPython)) {
    $PythonCandidates = @(
        (Join-Path $env:LOCALAPPDATA "Python\pythoncore-3.14-64\python.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python314\python.exe")
    )
    $BcsPython = $PythonCandidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
}
if (!$BcsPython -or !(Test-Path -LiteralPath $BcsPython)) {
    throw "Python was not found. Set the Windows User environment variable BCS_PYTHON to your python.exe path."
}

$BcsOllama = [Environment]::GetEnvironmentVariable("BCS_OLLAMA_EXE", "User")
if (!$BcsOllama) {
    $OllamaCommand = Get-Command ollama.exe -ErrorAction SilentlyContinue
    if ($OllamaCommand) { $BcsOllama = $OllamaCommand.Source }
}

if (!(Test-Path -LiteralPath $BcsRoot)) { throw "BCS source folder not found: $BcsRoot" }

New-Item -ItemType Directory -Force -Path $BcsGeneratedRoot | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $BcsGeneratedRoot "repository") | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $BcsGeneratedRoot "worktrees") | Out-Null

if (!(Test-Path -LiteralPath $BcsTokenFile)) {
    $randomBytes = New-Object byte[] 32
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($randomBytes) } finally { $rng.Dispose() }
    $BcsToken = [Convert]::ToBase64String($randomBytes).TrimEnd("=").Replace("+", "-").Replace("/", "_")
    [IO.File]::WriteAllText($BcsTokenFile, $BcsToken)
} else {
    $BcsToken = (Get-Content -LiteralPath $BcsTokenFile -Raw).Trim()
}
if (!$BcsToken) { throw "The local BCS token file is empty." }

$sha = [Security.Cryptography.SHA256]::Create()
try {
    $digestBytes = $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($BcsToken))
    $BcsTokenHash = [BitConverter]::ToString($digestBytes).Replace("-", "").ToLowerInvariant()
} finally {
    $sha.Dispose()
}
$principal = @{
    token_sha256 = $BcsTokenHash
    actor_id = "local-owner"
    actor_type = "human"
    scopes = @(
        "tasks:create", "tasks:execute", "tasks:read",
        "approvals:read", "approvals:decide",
        "integrations:read", "integrations:promote", "qa:execute"
    )
}
$principalJson = $principal | ConvertTo-Json -Compress -Depth 5
$env:BCS_API_TOKEN_HASHES = "[$principalJson]"

$env:PATH = "C:\Program Files\Git\cmd;C:\Program Files\Git\bin;" + $env:PATH
$env:PYTHONPATH = Join-Path $BcsRoot "src"
$BcsDatabaseUrl = [Environment]::GetEnvironmentVariable("BCS_DATABASE_URL", "User")
if ($BcsDatabaseUrl) { $env:BCS_DATABASE_URL = $BcsDatabaseUrl }
else { $env:BCS_DATABASE_PATH = Join-Path $BcsGeneratedRoot "bcs.sqlite3" }
$env:BCS_GIT_REPOSITORY_ROOT = Join-Path $BcsGeneratedRoot "repository"
$env:BCS_GIT_WORKTREE_ROOT = Join-Path $BcsGeneratedRoot "worktrees"
# Use the existing user-scoped OpenAI credential; never store it in this file.
$BcsOpenAiKey = [Environment]::GetEnvironmentVariable("OPENAI_API_KEY", "User")
if ($BcsOpenAiKey) { $env:OPENAI_API_KEY = $BcsOpenAiKey }
$env:BCS_CLOUD_MODEL = "gpt-6.2-sol"
$env:BCS_CLOUD_BASE_URL = "https://api.openai.com/v1"
$env:BCS_CLOUD_API_KEY_ENV = "OPENAI_API_KEY"
$env:BCS_CLOUD_TIMEOUT_SECONDS = "20"
Remove-Item Env:BCS_OLLAMA_MODEL,Env:BCS_OLLAMA_BASE_URL,Env:BCS_OLLAMA_TIMEOUT_SECONDS,Env:BCS_OLLAMA_PLANNER_MODEL,Env:BCS_OLLAMA_PLANNER_TIMEOUT_SECONDS -ErrorAction SilentlyContinue
# Cloud-only provider routing; local Ollama is intentionally not registered.
$env:BCS_WORKER_MAX_TOKENS = "2048"
$env:BCS_MAX_CONCURRENCY = "1"
$env:BCS_DEFAULT_PROVIDER = "cloud"
$env:BCS_BACKUP_PROVIDERS = "[]"
$BcsGroqKeyFile = Join-Path $PSScriptRoot "groq.key.dpapi"
if (Test-Path -LiteralPath $BcsGroqKeyFile) {
    Add-Type -AssemblyName System.Security
    $BcsGroqCipher = (Get-Content -LiteralPath $BcsGroqKeyFile -Raw).Trim()
    if ($BcsGroqCipher.StartsWith("01000000") -and $BcsGroqCipher -match "^[0-9A-Fa-f]+$") {
        $BcsGroqEncryptedBytes = New-Object byte[] ($BcsGroqCipher.Length / 2)
        for ($i = 0; $i -lt $BcsGroqEncryptedBytes.Length; $i++) {
            $BcsGroqEncryptedBytes[$i] = [Convert]::ToByte($BcsGroqCipher.Substring($i * 2, 2), 16)
        }
    } else {
        $BcsGroqEncryptedBytes = [Convert]::FromBase64String($BcsGroqCipher)
    }
    $BcsGroqPlainBytes = [Security.Cryptography.ProtectedData]::Unprotect($BcsGroqEncryptedBytes, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser)
    try {
        $env:GROQ_API_KEY = [Text.Encoding]::UTF8.GetString($BcsGroqPlainBytes)
        $env:BCS_BACKUP_PROVIDERS = '[{"provider_id":"groq","base_url":"https://api.groq.com/openai/v1","model":"openai/gpt-oss-120b","api_key_env":"GROQ_API_KEY","timeout_seconds":25}]'
        $BcsGroqMigratedBytes = [Security.Cryptography.ProtectedData]::Protect($BcsGroqPlainBytes, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser)
        [IO.File]::WriteAllText($BcsGroqKeyFile, [Convert]::ToBase64String($BcsGroqMigratedBytes), [Text.Encoding]::ASCII)
        [Array]::Clear($BcsGroqMigratedBytes, 0, $BcsGroqMigratedBytes.Length)
    } finally {
        [Array]::Clear($BcsGroqPlainBytes, 0, $BcsGroqPlainBytes.Length)
    }
}
# Portable encrypted provider vault. The vault itself is passphrase-encrypted;
# this local cache only wraps the passphrase with Windows DPAPI for this account.
$BcsVaultFile = Join-Path $PSScriptRoot "credentials.vault"
$BcsVaultMasterFile = Join-Path $PSScriptRoot "vault.master.dpapi"
if (Test-Path -LiteralPath $BcsVaultFile) {
    Add-Type -AssemblyName System.Security
    if (Test-Path -LiteralPath $BcsVaultMasterFile) {
        $BcsVaultCipher = [Convert]::FromBase64String(
            (Get-Content -LiteralPath $BcsVaultMasterFile -Raw).Trim()
        )
        $BcsVaultPlain = [Security.Cryptography.ProtectedData]::Unprotect(
            $BcsVaultCipher, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser
        )
        try {
            $env:BCS_CREDENTIAL_VAULT_PASSWORD = [Text.Encoding]::UTF8.GetString($BcsVaultPlain)
        } finally {
            [Array]::Clear($BcsVaultPlain, 0, $BcsVaultPlain.Length)
            [Array]::Clear($BcsVaultCipher, 0, $BcsVaultCipher.Length)
        }
    } else {
        $BcsVaultSecure = Read-Host "Enter the BCS credential-vault master passphrase (first unlock on this PC)" -AsSecureString
        if ($BcsVaultSecure.Length -lt 16) { throw "The vault passphrase must contain at least 16 characters." }
        $BcsVaultPointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($BcsVaultSecure)
        $BcsVaultBytes = $null
        try {
            $BcsVaultPassword = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($BcsVaultPointer)
            $BcsVaultBytes = [Text.Encoding]::UTF8.GetBytes($BcsVaultPassword)
            $BcsVaultProtected = [Security.Cryptography.ProtectedData]::Protect(
                $BcsVaultBytes, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser
            )
            [IO.File]::WriteAllText(
                $BcsVaultMasterFile, [Convert]::ToBase64String($BcsVaultProtected), [Text.Encoding]::ASCII
            )
            $env:BCS_CREDENTIAL_VAULT_PASSWORD = $BcsVaultPassword
        } finally {
            [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($BcsVaultPointer)
            if ($BcsVaultBytes) { [Array]::Clear($BcsVaultBytes, 0, $BcsVaultBytes.Length) }
            if ($BcsVaultProtected) { [Array]::Clear($BcsVaultProtected, 0, $BcsVaultProtected.Length) }
            $BcsVaultPassword = $null
        }
    }
    $env:BCS_CREDENTIAL_VAULT_PATH = $BcsVaultFile
}
$env:BCS_PLANNER_MAX_STEPS = "10"
$env:BCS_PLANNER_MAX_TOKENS = "768"
$env:BCS_WORKER_MODE = "autonomous"
$env:BCS_MAX_ACTIVE_WORKTREES = "64"

# Local isolated executable QA (controller-owned Docker image and command allowlist).
$env:BCS_QA_DOCKER_IMAGE = "bcs-qa-python:3.14"
$env:BCS_QA_ALLOWED_IMAGES = "bcs-qa-python:3.14"
$env:BCS_QA_ALLOWED_EXECUTABLES = "python"
$env:BCS_QA_PROFILES_JSON = '{"python-unit-tests":[{"check_id":"python-unit-tests","name":"Python test suite (pytest)","argv":["python","-B","-m","pytest","-p","no:cacheprovider","-q"]}],"docx-integrity":[{"check_id":"docx-integrity","name":"DOCX package and heading integrity","argv":["python","/opt/bcs/qa_scripts/docx_integrity.py","/workspace"]}]}'
$env:BCS_QA_MODE = "autonomous"
$env:BCS_QA_REVIEW_MAX_TOKENS = "768"
$env:BCS_DOCKER_EXECUTABLE = "docker"


