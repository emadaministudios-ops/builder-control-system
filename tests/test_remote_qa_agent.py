import sys
import tempfile
import unittest
import zipfile
import stat
from pathlib import Path
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from bcs_remote_qa_agent import safe_extract_archive, validate_command, run_check


class RemoteQAAgentSafetyTests(unittest.TestCase):
    def test_safe_archive_extracts_workspace_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            archive = root / "source.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("src/main.py", "print('ok')")
            output = root / "workspace"
            safe_extract_archive(archive, output)
            self.assertEqual((output / "src" / "main.py").read_text(), "print('ok')")

    def test_archive_rejects_parent_traversal(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            archive = root / "unsafe.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("../escape.txt", "bad")
            with self.assertRaises(RuntimeError):
                safe_extract_archive(archive, root / "workspace")

    def test_archive_rejects_symbolic_links(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            archive = root / "link.zip"
            info = zipfile.ZipInfo("link")
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr(info, "target")
            with self.assertRaises(RuntimeError):
                safe_extract_archive(archive, root / "workspace")

    def test_docker_execution_is_networkless_and_read_only(self):
        completed = Mock(returncode=0, stdout="passed", stderr="")
        with tempfile.TemporaryDirectory() as folder, patch("bcs_remote_qa_agent.subprocess.run", return_value=completed) as run:
            run_check("docker", "bcs-qa-python:3.14", Path(folder), ["python", "-m", "pytest"], 30)
            command = run.call_args.args[0]
            self.assertIn("--network", command)
            self.assertIn("none", command)
            self.assertIn("--read-only", command)
            self.assertIn("--cap-drop", command)
            self.assertIn("ALL", command)
            self.assertIn("--security-opt", command)
            self.assertTrue(any(str(item).endswith("readonly") for item in command))
            self.assertFalse(run.call_args.kwargs.get("shell", True))

    def test_command_requires_local_allowlisted_executable(self):
        self.assertEqual(validate_command(["python", "-m", "pytest"], {"python"}), ["python", "-m", "pytest"])
        with self.assertRaises(RuntimeError):
            validate_command(["sh", "-c", "id"], {"python"})
        with self.assertRaises(RuntimeError):
            validate_command(["python", "-c", "import os"], {"python"})


if __name__ == "__main__":
    unittest.main()
