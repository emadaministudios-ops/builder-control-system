"""Package model-authored raw WordprocessingML document parts into valid .docx files."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile

MAX_DOCX_BYTES = 10 * 1024 * 1024
MAX_PACKAGE_ENTRIES = 256
MAX_PACKAGE_EXPANDED_BYTES = 50 * 1024 * 1024

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
DOC_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
CONTENT = "http://schemas.openxmlformats.org/package/2006/content-types"
ET.register_namespace("w", W)
ET.register_namespace("", CONTENT)


def q(local: str) -> str:
    return f"{{{W}}}{local}"


def package_raw_document(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        raise ValueError("document path must be a regular, non-symlink file")
    if path.stat().st_size > MAX_DOCX_BYTES:
        raise ValueError("document input exceeds the 10 MiB size limit")
    try:
        with zipfile.ZipFile(path) as existing:
            entries = existing.infolist()
            if (len(entries) > MAX_PACKAGE_ENTRIES
                or sum(item.file_size for item in entries) > MAX_PACKAGE_EXPANDED_BYTES):
                raise ValueError("existing DOCX package exceeds safety limits")
            if existing.testzip() is None and "word/document.xml" in existing.namelist():
                return False
    except zipfile.BadZipFile:
        pass

    raw = path.read_bytes()
    document = ET.fromstring(raw)
    if document.tag != q("document"):
        raise ValueError("file is not a raw WordprocessingML document part")
    body = document.find(q("body"))
    if body is None:
        raise ValueError("WordprocessingML document has no body")
    paragraphs = body.findall(q("p"))
    if not paragraphs:
        raise ValueError("WordprocessingML document has no paragraphs")

    first = paragraphs[0]
    properties = first.find(q("pPr"))
    if properties is None:
        properties = ET.Element(q("pPr"))
        first.insert(0, properties)
    style = properties.find(q("pStyle"))
    if style is None:
        style = ET.SubElement(properties, q("pStyle"))
    style.set(q("val"), "Heading1")
    if body.find(q("sectPr")) is None:
        body.append(ET.Element(q("sectPr")))

    document_xml = ET.tostring(
        document, encoding="UTF-8", xml_declaration=True, short_empty_elements=True
    )
    content_types = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<Types xmlns="{CONTENT}">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
        '</Types>'
    )
    root_rels = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<Relationships xmlns="{PKG_REL}">'
        f'<Relationship Id="rId1" Type="{DOC_REL}/officeDocument" Target="word/document.xml"/>'
        '</Relationships>'
    )
    document_rels = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<Relationships xmlns="{PKG_REL}">'
        f'<Relationship Id="rId1" Type="{DOC_REL}/styles" Target="styles.xml"/>'
        '</Relationships>'
    )
    styles = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:styles xmlns:w="{W}">'
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal">'
        '<w:name w:val="Normal"/></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading1">'
        '<w:name w:val="heading 1"/><w:basedOn w:val="Normal"/>'
        '<w:qFormat/><w:pPr><w:outlineLvl w:val="0"/></w:pPr>'
        '</w:style></w:styles>'
    )

    with tempfile.NamedTemporaryFile(
        prefix=path.stem + ".", suffix=".tmp", dir=path.parent, delete=False
    ) as temporary:
        temporary_path = Path(temporary.name)
    try:
        with zipfile.ZipFile(temporary_path, "w", zipfile.ZIP_DEFLATED) as package:
            package.writestr("[Content_Types].xml", content_types)
            package.writestr("_rels/.rels", root_rels)
            package.writestr("word/document.xml", document_xml)
            package.writestr("word/_rels/document.xml.rels", document_rels)
            package.writestr("word/styles.xml", styles)
        with zipfile.ZipFile(temporary_path) as package:
            damaged = package.testzip()
            if damaged is not None:
                raise ValueError(f"generated package contains a damaged part: {damaged}")
        temporary_path.replace(path)
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise
    return True


def main() -> int:
    root = Path(sys.argv[1] if len(sys.argv) > 1 else "/workspace").resolve()
    if not root.is_dir():
        print("FAIL: workspace root is not a directory", file=sys.stderr)
        return 1
    files = []
    for path in root.rglob("*.docx"):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            path.resolve(strict=True).relative_to(root)
        except (OSError, ValueError):
            print(f"FAIL: {path.name}: document path escaped workspace", file=sys.stderr)
            return 1
        files.append(path)
    files.sort()
    if not files:
        print("FAIL: no .docx files were found", file=sys.stderr)
        return 1
    for path in files:
        try:
            changed = package_raw_document(path)
        except (OSError, ET.ParseError, ValueError, zipfile.BadZipFile) as exc:
            print(f"FAIL: {path.name}: {exc}", file=sys.stderr)
            return 1
        print(f"PACKAGED: {path.name}" if changed else f"ALREADY VALID: {path.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())