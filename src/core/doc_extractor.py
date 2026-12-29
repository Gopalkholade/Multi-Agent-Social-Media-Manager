"""Extract plain text from uploaded campaign study documents with streaming size & bomb guards."""
from __future__ import annotations

import io
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from fastapi import HTTPException, UploadFile

SUPPORTED_DOC_EXTENSIONS = frozenset(
    {
        ".pdf",
        ".docx",
        ".txt",
        ".md",
        ".markdown",
        ".csv",
        ".tsv",
        ".json",
        ".log",
        ".yaml",
        ".yml",
    }
)

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_DOCX_XML_BYTES = 25 * 1024 * 1024


async def read_upload_limited(
    upload: UploadFile,
    max_bytes: int = MAX_UPLOAD_BYTES,
) -> bytes:
    """Stream an UploadFile in 64 KB chunks, failing fast before buffering oversized files."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Uploaded file exceeds {max_bytes // (1024 * 1024)} MB limit.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def validate_image_magic_bytes(ext: str, data: bytes) -> bool:
    """Verify binary image header matches declared extension (.png/.jpg/.webp/.gif)."""
    norm = ext.lower()
    if norm == ".png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if norm in {".jpg", ".jpeg"}:
        return data.startswith(b"\xff\xd8\xff")
    if norm == ".gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    if norm == ".webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    return False


def _extract_pdf_text(data: bytes) -> str:
    from pypdf import PdfReader

    if not data.lstrip().startswith(b"%PDF"):
        raise ValueError("Invalid .pdf file: missing %PDF header.")

    reader = PdfReader(io.BytesIO(data))
    pages: list[str] = []
    for page in reader.pages:
        txt = (page.extract_text() or "").strip()
        if txt:
            pages.append(txt)
    return "\n\n".join(pages).strip()


def _extract_docx_text(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        if "word/document.xml" not in zf.namelist():
            raise ValueError("Invalid .docx file: missing word/document.xml")
        info = zf.getinfo("word/document.xml")
        if info.file_size > MAX_DOCX_XML_BYTES:
            raise ValueError("DOCX document XML exceeds uncompressed size limit.")
        xml_bytes = zf.read("word/document.xml")

    if len(xml_bytes) > MAX_DOCX_XML_BYTES:
        raise ValueError("DOCX document XML exceeds uncompressed size limit.")
    if b"<!ENTITY" in xml_bytes or b"<!DOCTYPE" in xml_bytes:
        raise ValueError("Rejected .docx XML containing DOCTYPE/ENTITY declarations.")

    root = ElementTree.fromstring(xml_bytes)
    paragraphs: list[str] = []
    for elem in root.iter():
        if elem.tag.endswith("}p"):
            runs = [node.text for node in elem.iter() if node.tag.endswith("}t") and node.text]
            para = "".join(runs).strip()
            if para:
                paragraphs.append(para)
    return "\n\n".join(paragraphs).strip()


def extract_text_from_upload(
    filename: str,
    data: bytes,
    *,
    max_chars: int = 40000,
) -> str:
    """Parse a PDF, DOCX, or UTF-8 text/Markdown/CSV study document into clean text."""
    if not data:
        raise ValueError("Uploaded file is empty.")

    ext = Path(filename or "").suffix.lower()
    if ext not in SUPPORTED_DOC_EXTENSIONS:
        supported = ", ".join(sorted(SUPPORTED_DOC_EXTENSIONS))
        raise ValueError(f"Unsupported file type '{ext or 'unknown'}'. Supported: {supported}")

    if ext == ".pdf":
        text = _extract_pdf_text(data)
    elif ext == ".docx":
        text = _extract_docx_text(data)
    else:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("latin-1", errors="replace")

    cleaned = text.replace("\x00", "").strip()
    if not cleaned:
        raise ValueError(
            "No extractable text found in document (for scanned PDFs, export selectable text or paste excerpts)."
        )
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip() + "\n\n[Truncated at 40,000 characters]"
    return cleaned
