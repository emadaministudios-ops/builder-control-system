"""Validate the structure of generated OOXML Word documents in an isolated QA container."""
from __future__ import annotations

from pathlib import Path
import sys
import xml.etree.ElementTree as ET
import zipfile

WORD_NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
WORD_STYLE = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}val"
REQUIRED_PARTS = {
    "[Content_Types].xml",
    "_rels/.rels",
    "word/document.xml",
    "word/styles.xml",
}


def main() -> int:
    root = Path(sys.argv[1] if len(sys.argv) > 1 else "/workspace").resolve()
    files = sorted(path for path in root.rglob("*.docx") if path.is_file())
    if not files:
        print("FAIL: no .docx files were found", file=sys.stderr)
        return 1
    for path in files:
        try:
            with zipfile.ZipFile(path) as package:
                damaged = package.testzip()
                if damaged is not None:
                    raise ValueError(f"corrupt package member: {damaged}")
                names = set(package.namelist())
                missing = sorted(REQUIRED_PARTS - names)
                if missing:
                    raise ValueError("missing OOXML parts: " + ", ".join(missing))
                document = ET.fromstring(package.read("word/document.xml"))
                heading_found = False
                for paragraph in document.findall(".//w:p", WORD_NS):
                    style = paragraph.find("./w:pPr/w:pStyle", WORD_NS)
                    if style is None or style.attrib.get(WORD_STYLE) not in {"Heading1", "Title"}:
                        continue
                    text = "".join(
                        node.text or "" for node in paragraph.findall(".//w:t", WORD_NS)
                    ).strip()
                    if text:
                        heading_found = True
                        break
                if not heading_found:
                    raise ValueError("no non-empty Heading 1 or Title paragraph was found")
        except (OSError, zipfile.BadZipFile, KeyError, ET.ParseError, ValueError) as exc:
            print(f"FAIL: {path.name}: {exc}", file=sys.stderr)
            return 1
        print(f"PASS: {path.name} is a valid OOXML document with a styled heading")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

[executed on device: EMDstudios (0ce30ac0-cc98-4f18-84b9-5ab301d3df1d)]