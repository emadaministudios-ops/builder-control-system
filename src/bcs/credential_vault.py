"""Portable encrypted storage for BCS provider credentials.

The vault is encrypted with a user-held passphrase using scrypt + AES-256-GCM.
Only encrypted vault files are portable; local passphrase caches remain protected
by Windows DPAPI and must never be copied to another computer.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

MAGIC = b"BCSVLT1\0"
SALT_BYTES = 16
NONCE_BYTES = 12
KEY_BYTES = 32
PASSWORD_ENV = "BCS_CREDENTIAL_VAULT_PASSWORD"
_KEY_NAME = re.compile(r"^[A-Z_][A-Z0-9_]{0,127}$")


class CredentialVaultError(RuntimeError):
    """A safe, user-facing credential-vault error."""


def _derive_key(password: str, salt: bytes) -> bytes:
    if not isinstance(password, str) or len(password) < 16:
        raise CredentialVaultError("The vault passphrase must be at least 16 characters.")
    return Scrypt(salt=salt, length=KEY_BYTES, n=2**15, r=8, p=1).derive(
        password.encode("utf-8")
    )


def encrypt_credentials(credentials: dict[str, str], password: str) -> bytes:
    if not isinstance(credentials, dict) or not credentials:
        raise CredentialVaultError("No provider credentials were supplied for the vault.")
    clean: dict[str, str] = {}
    for name, value in credentials.items():
        if not isinstance(name, str) or not _KEY_NAME.fullmatch(name):
            raise CredentialVaultError("A credential environment-variable name is invalid.")
        if not isinstance(value, str) or not value.strip() or len(value) > 16384:
            raise CredentialVaultError(f"Credential {name} is empty or exceeds the size limit.")
        clean[name] = value
    salt = os.urandom(SALT_BYTES)
    nonce = os.urandom(NONCE_BYTES)
    key = _derive_key(password, salt)
    payload = json.dumps(
        {"version": 1, "credentials": clean},
        separators=(",", ":"), ensure_ascii=True,
    ).encode("utf-8")
    encrypted = AESGCM(key).encrypt(nonce, payload, MAGIC)
    return MAGIC + salt + nonce + encrypted


def decrypt_credentials(blob: bytes, password: str) -> dict[str, str]:
    minimum = len(MAGIC) + SALT_BYTES + NONCE_BYTES + 16
    if not isinstance(blob, bytes) or len(blob) < minimum or not blob.startswith(MAGIC):
        raise CredentialVaultError("The credential vault is invalid or damaged.")
    offset = len(MAGIC)
    salt = blob[offset:offset + SALT_BYTES]
    offset += SALT_BYTES
    nonce = blob[offset:offset + NONCE_BYTES]
    offset += NONCE_BYTES
    try:
        plaintext = AESGCM(_derive_key(password, salt)).decrypt(
            nonce, blob[offset:], MAGIC
        )
        payload = json.loads(plaintext.decode("utf-8"))
    except (InvalidTag, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        raise CredentialVaultError(
            "The vault passphrase is incorrect or the credential vault is damaged."
        ) from None
    if not isinstance(payload, dict) or payload.get("version") != 1:
        raise CredentialVaultError("The credential vault format is not supported.")
    credentials = payload.get("credentials")
    if not isinstance(credentials, dict) or not credentials:
        raise CredentialVaultError("The credential vault format is not supported.")
    for name, value in credentials.items():
        if not isinstance(name, str) or not _KEY_NAME.fullmatch(name):
            raise CredentialVaultError("The credential vault contains an invalid key name.")
        if not isinstance(value, str) or not value.strip() or len(value) > 16384:
            raise CredentialVaultError("The credential vault contains an invalid credential.")
    return credentials


def write_vault(path: str | Path, credentials: dict[str, str], password: str,
                *, overwrite: bool = False) -> Path:
    target = Path(path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and not overwrite:
        raise CredentialVaultError("A credential vault already exists; refusing to overwrite it.")
    blob = encrypt_credentials(credentials, password)
    temporary = target.with_name(target.name + ".tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(blob)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            temporary.unlink()
    return target


def load_vault(path: str | Path, password: str) -> tuple[str, ...]:
    try:
        blob = Path(path).read_bytes()
    except OSError:
        raise CredentialVaultError("The credential vault file could not be read.") from None
    credentials = decrypt_credentials(blob, password)
    for name, value in credentials.items():
        os.environ[name] = value
    return tuple(sorted(credentials))


def configured_credentials() -> dict[str, str]:
    """Collect only keys required by configured provider definitions."""
    from .providers import provider_configs_from_environment

    names = sorted({
        item.api_key_env for item in provider_configs_from_environment()
        if item.api_key_env
    })
    missing = [name for name in names if not os.environ.get(name)]
    if missing:
        raise CredentialVaultError(
            "Configured provider credentials are missing: " + ", ".join(missing)
        )
    credentials = {name: os.environ[name] for name in names}
    if not credentials:
        raise CredentialVaultError("No API-key-based providers are configured.")
    return credentials


def _password_from_environment() -> str:
    password = os.environ.get(PASSWORD_ENV)
    if not password:
        raise CredentialVaultError(
            f"{PASSWORD_ENV} must be supplied by the protected local launcher."
        )
    return password


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BCS encrypted provider credential vault")
    sub = parser.add_subparsers(dest="command", required=True)

    create = sub.add_parser("create", help="Create a portable encrypted vault from configured provider keys")
    create.add_argument("--vault", required=True)
    create.add_argument("--overwrite", action="store_true")

    verify = sub.add_parser("verify", help="Verify a vault without displaying credential values")
    verify.add_argument("--vault", required=True)

    export = sub.add_parser("export", help="Copy an encrypted vault to a backup location")
    export.add_argument("--vault", required=True)
    export.add_argument("--out", required=True)

    import_cmd = sub.add_parser("import", help="Verify and install an encrypted vault backup")
    import_cmd.add_argument("--source", required=True)
    import_cmd.add_argument("--vault", required=True)
    import_cmd.add_argument("--overwrite", action="store_true")

    run = sub.add_parser("run", help="Load vault keys and replace this process with a command")
    run.add_argument("--vault", required=True)
    run.add_argument("command_args", nargs=argparse.REMAINDER)

    args = parser.parse_args(argv)
    try:
        password = _password_from_environment()
        if args.command == "create":
            path = write_vault(
                args.vault, configured_credentials(), password,
                overwrite=args.overwrite,
            )
            print(f"Encrypted credential vault created: {path}")
            return 0
        if args.command == "verify":
            names = decrypt_credentials(Path(args.vault).read_bytes(), password)
            print("Vault verified. Credential names: " + ", ".join(sorted(names)))
            return 0
        if args.command == "export":
            source = Path(args.vault).resolve(strict=True)
            decrypt_credentials(source.read_bytes(), password)
            target = Path(args.out).expanduser().resolve()
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                raise CredentialVaultError("The backup destination already exists; refusing to overwrite it.")
            shutil.copy2(source, target)
            print(f"Encrypted vault backup exported: {target}")
            return 0
        if args.command == "import":
            credentials = decrypt_credentials(Path(args.source).read_bytes(), password)
            path = write_vault(args.vault, credentials, password, overwrite=args.overwrite)
            print(f"Encrypted credential vault imported: {path}")
            return 0
        if args.command == "run":
            command = args.command_args
            if command and command[0] == "--":
                command = command[1:]
            if not command:
                raise CredentialVaultError("A command is required after --.")
            load_vault(args.vault, password)
            os.environ.pop(PASSWORD_ENV, None)
            # Windows has no reliable exec replacement primitive. Keep this
            # wrapper as the tracked parent; the launcher stops its process tree.
            return subprocess.call([sys.executable, *command], env=os.environ)
    except (CredentialVaultError, OSError) as exc:
        print(f"BCS credential vault: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
