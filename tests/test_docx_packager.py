"""Safety and packaging tests for the trusted DOCX normalizer."""
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

repo_root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(repo_root / "qa_scripts"))
sys.path.insert(0, str(repo_root / "src"))
from docx_packager import package_raw_document
from bcs.api import _package_docx_workspace


class DocxPackagerTests(unittest.TestCase):
    def test_raw_wordprocessingml_is_packaged_as_valid_docx(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "report.docx"
            path.write_text(
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:body><w:p><w:r><w:t>BCS report</w:t></w:r></w:p></w:body></w:document>',
                encoding="utf-8",
            )
            self.assertTrue(package_raw_document(path))
            with zipfile.ZipFile(path) as package:
                self.assertIsNone(package.testzip())
                self.assertIn("word/document.xml", package.namelist())
                self.assertIn("[Content_Types].xml", package.namelist())

    def test_api_runs_trusted_docx_packager_without_docker(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "report.docx"
            path.write_text(
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:body><w:p><w:r><w:t>Cloud packaging</w:t></w:r></w:p></w:body></w:document>',
                encoding="utf-8",
            )
            output = _package_docx_workspace(root)
            self.assertIn("PACKAGED: report.docx", output)
            with zipfile.ZipFile(path) as package:
                self.assertIsNone(package.testzip())

    def test_valid_docx_is_left_unchanged(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "valid.docx"
            with zipfile.ZipFile(path, "w") as package:
                package.writestr("word/document.xml", "<document/>")
            before = path.read_bytes()
            self.assertFalse(package_raw_document(path))
            self.assertEqual(path.read_bytes(), before)

    def test_oversized_document_is_rejected_before_parsing(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "large.docx"
            path.write_bytes(b"x" * (10 * 1024 * 1024 + 1))
            with self.assertRaisesRegex(ValueError, "10 MiB"):
                package_raw_document(path)

    def test_symlink_document_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            target = root / "target.xml"
            target.write_text("<document/>", encoding="utf-8")
            link = root / "linked.docx"
            try:
                link.symlink_to(target)
            except (OSError, NotImplementedError):
                self.skipTest("Symlinks are not available on this host.")
            with self.assertRaisesRegex(ValueError, "non-symlink"):
                package_raw_document(link)


if __name__ == "__main__":
    unittest.main()
