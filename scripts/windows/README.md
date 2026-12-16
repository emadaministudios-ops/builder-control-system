# Windows launcher bundle

These scripts are the source-controlled templates for the local Windows launcher. Copy this folder to a sibling folder named `BCS-Launcher` beside the `BCS-Updated-Source` checkout.

The configuration expects this layout:

- `<parent>/BCS-Launcher/` — launcher scripts and local runtime files
- `<parent>/BCS-Updated-Source/` — this repository checkout
- `<parent>/BCS-Generated-Projects/` — local database, project repository and worktrees

Set the Windows User environment variable `BCS_PYTHON` to the full path of the Python executable if it is not installed in one of the standard paths detected by `config.ps1`. Optionally set `BCS_OLLAMA_EXE` if Ollama is installed outside PATH.

## First run

1. Install Python and dependencies with `python -m pip install -r requirements.txt`.
2. Add provider API keys to Windows User environment variables. Do not put key values in this repository.
3. Run `Initialize-BCSCredentialVault.ps1` to create the encrypted portable vault.
4. Run `start.ps1` to start BCS.

## Moving to another PC

1. Clone/copy the BCS source checkout and this launcher folder to the sibling paths above.
2. Install Python dependencies and configure `BCS_PYTHON`.
3. Copy the encrypted `credentials.vault` backup into the launcher folder.
4. Run `Import-BCSCredentialVault.ps1 -Source <backup-path>` and enter the same vault passphrase.
5. Run `start.ps1`.

Copy only `credentials.vault`. Do not copy `vault.master.dpapi`, `bcs.local.token`, logs, or other local runtime files. The import script creates a new DPAPI cache and local API token on the new PC.

The local vault and runtime files are ignored by Git. Keep the encrypted vault backup and master passphrase separately.
