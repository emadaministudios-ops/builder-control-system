import os
import sys
import tempfile
import subprocess
import unittest
import io
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bcs.credential_vault import (
    CredentialVaultError, decrypt_credentials, encrypt_credentials,
    load_vault, write_vault, main,
)


class CredentialVaultTests(unittest.TestCase):
    def setUp(self):
        self.password = "a-long-test-passphrase-never-used-in-production"
        self.credentials = {
            "OPENAI_API_KEY": "test-openai-secret",
            "GROQ_API_KEY": "test-groq-secret",
        }

    def test_vault_round_trip_never_stores_plaintext(self):
        blob = encrypt_credentials(self.credentials, self.password)
        self.assertTrue(blob.startswith(b"BCSVLT1\0"))
        self.assertNotIn(b"test-openai-secret", blob)
        self.assertNotIn(b"test-groq-secret", blob)
        self.assertEqual(decrypt_credentials(blob, self.password), self.credentials)

    def test_wrong_password_and_tampering_are_rejected(self):
        blob = encrypt_credentials(self.credentials, self.password)
        with self.assertRaises(CredentialVaultError):
            decrypt_credentials(blob, "a-different-long-passphrase")
        damaged = blob[:-1] + bytes([blob[-1] ^ 1])
        with self.assertRaises(CredentialVaultError):
            decrypt_credentials(damaged, self.password)

    def test_password_and_credential_validation(self):
        with self.assertRaises(CredentialVaultError):
            encrypt_credentials(self.credentials, "too-short")
        with self.assertRaises(CredentialVaultError):
            encrypt_credentials({"bad-name!": "secret"}, self.password)
        with self.assertRaises(CredentialVaultError):
            encrypt_credentials({"OPENAI_API_KEY": ""}, self.password)

    def test_vault_file_refuses_overwrite_and_loads_only_after_authentication(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "credentials.vault"
            write_vault(path, self.credentials, self.password)
            with self.assertRaises(CredentialVaultError):
                write_vault(path, self.credentials, self.password)
            with patch.dict(os.environ, {}, clear=True):
                names = load_vault(path, self.password)
                self.assertEqual(names, ("GROQ_API_KEY", "OPENAI_API_KEY"))
                self.assertEqual(os.environ["OPENAI_API_KEY"], "test-openai-secret")
                self.assertEqual(os.environ["GROQ_API_KEY"], "test-groq-secret")

    def test_vault_runner_loads_credentials_then_replaces_itself(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "credentials.vault"
            write_vault(path, self.credentials, self.password)
            env = os.environ.copy()
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
            env["BCS_CREDENTIAL_VAULT_PASSWORD"] = self.password
            command = [
                sys.executable, "-m", "bcs.credential_vault", "run",
                "--vault", str(path), "--", "-c",
                "import os; print('OK' if os.environ.get('OPENAI_API_KEY') == 'test-openai-secret' and 'BCS_CREDENTIAL_VAULT_PASSWORD' not in os.environ else 'BAD')",
            ]
            result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "OK")

    def test_cli_create_export_import_and_verify(self):
        with tempfile.TemporaryDirectory() as folder:
            vault = Path(folder) / "credentials.vault"
            backup = Path(folder) / "backup.vault"
            restored = Path(folder) / "restored.vault"
            values = {
                "BCS_CLOUD_MODEL": "test-model",
                "BCS_CLOUD_BASE_URL": "https://api.example.com/v1",
                "BCS_CLOUD_API_KEY_ENV": "OPENAI_API_KEY",
                "OPENAI_API_KEY": "test-openai-secret",
                "BCS_CREDENTIAL_VAULT_PASSWORD": self.password,
            }
            with patch.dict(os.environ, values, clear=True), redirect_stdout(io.StringIO()):
                self.assertEqual(main(["create", "--vault", str(vault)]), 0)
                self.assertEqual(main(["verify", "--vault", str(vault)]), 0)
                self.assertEqual(main(["export", "--vault", str(vault), "--out", str(backup)]), 0)
                self.assertEqual(main(["import", "--source", str(backup), "--vault", str(restored)]), 0)
                self.assertEqual(
                    decrypt_credentials(restored.read_bytes(), self.password),
                    {"OPENAI_API_KEY": "test-openai-secret"},
                )

    def test_invalid_vault_header_is_rejected(self):
        with self.assertRaises(CredentialVaultError):
            decrypt_credentials(b"not-a-vault", self.password)


if __name__ == "__main__":
    unittest.main()
