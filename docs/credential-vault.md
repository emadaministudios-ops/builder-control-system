# BCS Portable Credential Vault

BCS can store configured provider API keys in a portable encrypted vault. Provider keys are not embedded in source code, executables, ordinary configuration files, or GitHub.

## Encryption and local unlock

- Vault encryption uses scrypt key derivation and AES-256-GCM authenticated encryption.
- The vault passphrase must be at least 16 characters. Use a long, unique passphrase and keep a separate recovery copy.
- The encrypted file is `credentials.vault`. It contains only keys referenced by the configured provider definitions.
- On Windows, `vault.master.dpapi` caches the passphrase encrypted for the current Windows account. It is device/account-specific and is not portable.
- The launcher decrypts provider keys into the BCS process environment at startup, removes the passphrase from the child environment, and never writes decrypted keys to disk.
- The vault and DPAPI cache are excluded from Git by `.gitignore`.

If the master passphrase is lost, the encrypted vault cannot be recovered. The API keys themselves remain controlled by their providers and are still subject to account access, billing, quotas and revocation.

## First-time setup on the current PC

Run PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File "E:\Documents\BCS-Launcher\Initialize-BCSCredentialVault.ps1"
```

The script loads the configured provider credentials, prompts for a new passphrase twice, creates the encrypted vault and stores a local DPAPI-wrapped passphrase cache. It does not display or write provider key values.

## Export an encrypted backup

```powershell
powershell -ExecutionPolicy Bypass -File "E:\Documents\BCS-Launcher\Export-BCSCredentialVault.ps1" -Destination "F:\BCS-Backups\credentials.vault"
```

Only the encrypted vault is exported. Keep the master passphrase separately; do not copy `vault.master.dpapi` to another computer.

## Restore on a new PC

1. Install the BCS Python requirements, including the `cryptography` package.
2. Clone this repository and copy `scripts/windows/*` into a sibling `BCS-Launcher` folder beside the source checkout.
3. Set the Windows User environment variable `BCS_PYTHON` to the installed `python.exe` path if the default Python locations are not detected.
4. Copy the encrypted `credentials.vault` backup into the new launcher folder.
5. Run:

```powershell
powershell -ExecutionPolicy Bypass -File "E:\Documents\BCS-Launcher\Import-BCSCredentialVault.ps1" -Source "F:\BCS-Backups\credentials.vault"
```

6. Enter the same master passphrase. BCS verifies the vault and creates a new DPAPI cache for that Windows account.
7. Start BCS normally with `start.ps1`.

The new PC does not need newly generated API keys. It does need access to the same provider accounts and a valid, unrevoked vault passphrase.

## Safe handling

- Never commit `credentials.vault`, `vault.master.dpapi`, `.token`, or key files.
- Never paste provider keys or the vault passphrase into chat, logs, tickets or source code.
- Store the encrypted backup and master passphrase separately.
- To replace a vault intentionally, use the setup/import script's `-Force` switch only after confirming the backup and passphrase.
