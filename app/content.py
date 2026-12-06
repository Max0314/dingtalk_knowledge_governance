"""Ephemeral document-body extraction for reviews.

Hard rules (AGENTS.md): the body exists only in worker memory for the
duration of one review — never written to disk, database, logs or error
messages. Everything returned to callers is plain extracted text; callers
persist only derived, structured results.

Office formats are unpacked with the standard library (a .docx/.xlsx/.pptx
is a zip of XML); legacy .xls is parsed in memory with xlrd, while legacy
.doc uses antiword with a short-lived /tmp file. PDF uses pypdf when
available, and plain-text families are decoded directly. DingTalk native
.adoc documents use the official async DOCX-export API and are extracted from
the in-memory export. Unknown formats return empty text and the review is
skipped.
"""
from __future__ import annotations

import io
import multiprocessing
import os
import re
import subprocess
import tempfile
import zipfile

from defusedxml import ElementTree
import xlrd

from .config import Settings
from .db import Document
from .integrations import DingtalkClient, IntegrationError

MAX_CHARS = 60000
MAX_OFFICE_MEMBER_BYTES = 16 * 1024 * 1024
MAX_OFFICE_XML_BYTES = 32 * 1024 * 1024
PLAIN_TEXT_EXTENSIONS = {"txt", "md", "markdown", "csv", "html", "htm", "json", "xml", "log"}
OFFICE_EXTENSIONS = {"doc", "docx", "xls", "xlsx", "pptx"}
EXTRACTABLE_EXTENSIONS = PLAIN_TEXT_EXTENSIONS | OFFICE_EXTENSIONS | {"pdf"}
LEGACY_DOC_TIMEOUT_SECONDS = 15
MAX_XLS_CELLS = 200_000


def _decode(data: bytes) -> str:
    for encoding in ("utf-8", "gb18030", "utf-16"):
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, ValueError):
            continue
    return data.decode("utf-8", errors="ignore")


def _strip_tags(xml_text: str) -> str:
    return re.sub(r"<[^>]+>", "", xml_text)


def _read_office_member(archive: zipfile.ZipFile, name: str, remaining: int) -> bytes:
    """Read one OOXML member with both declared and actual size bounds.

    The outer download limit constrains compressed bytes only. These limits
    prevent a highly compressed DOCX/XLSX/PPTX member from expanding without
    bound inside the worker.
    """
    info = archive.getinfo(name)
    allowed = min(MAX_OFFICE_MEMBER_BYTES, remaining)
    if allowed <= 0 or info.file_size > allowed:
        raise ValueError("office_xml_too_large")
    with archive.open(info) as handle:
        data = handle.read(allowed + 1)
    if len(data) > allowed:
        raise ValueError("office_xml_too_large")
    return data


def _docx_text(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        xml_text = _read_office_member(
            archive, "word/document.xml", MAX_OFFICE_XML_BYTES
        ).decode("utf-8", errors="ignore")
    # Paragraph ends become newlines so structure checks (headings, paragraph
    # length) see the document the way a reader does.
    xml_text = xml_text.replace("</w:p>", "</w:p>\n")
    return _strip_tags(xml_text)


def _doc_text(data: bytes) -> str:
    """Extract a legacy binary Word document without retaining it on disk.

    antiword accepts paths only. Production containers mount /tmp as tmpfs;
    the input is unlinked in ``finally`` immediately after extraction. The
    command receives no user-controlled arguments and stdout is never logged
    or persisted.
    """
    path = ""
    try:
        temp_dir = "/tmp" if os.path.isdir("/tmp") else None
        with tempfile.NamedTemporaryFile(mode="wb", suffix=".doc", dir=temp_dir,
                                         delete=False) as handle:
            handle.write(data)
            path = handle.name
        result = subprocess.run(
            ["antiword", "-m", "UTF-8.txt", path],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=LEGACY_DOC_TIMEOUT_SECONDS,
            check=False,
        )
        return _decode(result.stdout) if result.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""
    finally:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass


def _xlsx_text(data: bytes, strict: bool = False) -> str:
    parts: list[str] = []
    remaining = MAX_OFFICE_XML_BYTES
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = set(archive.namelist())
        shared = []
        if "xl/sharedStrings.xml" in names:
            xml = _read_office_member(archive, "xl/sharedStrings.xml", remaining)
            remaining -= len(xml)
            root = ElementTree.fromstring(xml)
            if strict:
                shared = ["".join(n.text or "" for n in item.iter() if n.tag.endswith("}t")) for item in root]
            else:
                for node in root.iter():
                    if node.tag.endswith("}t") and node.text:
                        parts.append(node.text)
        for name in sorted(names):
            if name.startswith("xl/worksheets/sheet") and name.endswith(".xml"):
                xml = _read_office_member(archive, name, remaining)
                remaining -= len(xml)
                root = ElementTree.fromstring(xml)
                if strict:
                    for row in (item for item in root.iter() if item.tag.endswith("}row")):
                        cells = []
                        for cell in row:
                            if not cell.tag.endswith("}c"):
                                continue
                            value = "".join(n.text or "" for n in cell.iter() if n.tag.endswith(("}v", "}t")))
                            if cell.get("t") == "s" and value:
                                value = shared[int(value)]
                            if value:
                                cells.append(f'{cell.get("r", "")} {value}')
                        if cells:
                            parts.append(" | ".join(cells))
                else:
                    for node in root.iter():
                        if node.tag.endswith("}t") and node.text:
                            parts.append(node.text)
    return "\n".join(parts)


def _xls_text(data: bytes) -> str:
    """Extract legacy workbook cell values in memory with bounded traversal."""
    parts: list[str] = []
    remaining = MAX_CHARS
    cells_seen = 0
    book = None
    try:
        book = xlrd.open_workbook(file_contents=data, on_demand=True)
        for sheet in book.sheets():
            for row_index in range(sheet.nrows):
                for column_index in range(sheet.ncols):
                    cells_seen += 1
                    if cells_seen > MAX_XLS_CELLS or remaining <= 0:
                        return "\n".join(parts)
                    value = sheet.cell_value(row_index, column_index)
                    if value in (None, ""):
                        continue
                    text = str(value).strip()
                    if not text:
                        continue
                    parts.append(text[:remaining])
                    remaining -= len(parts[-1]) + 1
        return "\n".join(parts)
    except (OSError, ValueError, xlrd.XLRDError):
        return ""
    finally:
        if book is not None:
            book.release_resources()


def _pptx_text(data: bytes) -> str:
    parts: list[str] = []
    remaining = MAX_OFFICE_XML_BYTES
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for name in sorted(archive.namelist()):
            if name.startswith("ppt/slides/slide") and name.endswith(".xml"):
                xml = _read_office_member(archive, name, remaining)
                remaining -= len(xml)
                root = ElementTree.fromstring(xml)
                for node in root.iter():
                    if node.tag.endswith("}t") and node.text:
                        parts.append(node.text)
                parts.append("")
    return "\n".join(parts)


def _pdf_parse(data: bytes, strict: bool = False) -> str:
    try:
        from pypdf import PdfReader
    except ImportError:
        return ""
    try:
        reader = PdfReader(io.BytesIO(data))
        if strict and len(reader.pages) > 100:
            return ""
        pages = []
        remaining = MAX_CHARS
        for page in reader.pages[:100]:
            text = page.extract_text() or ""
            if strict and (not text.strip() or len(text) >= remaining):
                return ""
            text = text[:remaining]
            pages.append(text)
            remaining -= len(text) + 1
            if remaining <= 0:
                break
        return "\n".join(pages)
    except Exception:
        return ""  # encrypted/corrupt/scanned PDFs are skipped by the body gate


def _pdf_child(data: bytes, connection, strict=False):
    try:
        if os.name == "posix":
            import resource
            resource.setrlimit(resource.RLIMIT_CPU, (15, 15))
            resource.setrlimit(resource.RLIMIT_AS, (384 * 1024 * 1024, 384 * 1024 * 1024))
        connection.send(_pdf_parse(data, strict)[:MAX_CHARS])
    except Exception:
        pass
    finally:
        connection.close()


def _pdf_text(data: bytes, strict: bool = False) -> str:
    # Input bytes alone do not bound parser CPU/expansion. No body on disk.
    context = multiprocessing.get_context("spawn")
    receive, send = context.Pipe(duplex=False)
    process = context.Process(target=_pdf_child, args=(data, send, strict), daemon=True)
    try:
        process.start()
        send.close()
        if receive.poll(20):
            return receive.recv()
        return ""
    except (EOFError, OSError, RuntimeError):
        return ""
    finally:
        receive.close()
        send.close()
        if process.pid:
            if process.is_alive():
                process.terminate()
            process.join(2)
            if process.is_alive():
                process.kill()
                process.join(2)


def extract_text(extension: str, data: bytes) -> str:
    ext = (extension or "").lower()
    try:
        if ext in PLAIN_TEXT_EXTENSIONS:
            text = _decode(data)
        elif ext == "doc":
            text = _doc_text(data)
        elif ext == "docx":
            text = _docx_text(data)
        elif ext == "xls":
            text = _xls_text(data)
        elif ext == "xlsx":
            text = _xlsx_text(data)
        elif ext == "pptx":
            text = _pptx_text(data)
        elif ext == "pdf":
            text = _pdf_text(data)
        else:
            return ""
    except Exception:
        return ""  # malformed archives return no body; the review is skipped
    return text[:MAX_CHARS].strip()


PILOT_EXTENSIONS = frozenset({"adoc", "docx", "xlsx", "pptx", "pdf", "txt", "md", "markdown", "csv"})


def extract_complete_text(extension: str, data: bytes) -> str:
    try:
        if extension == "pdf":
            text = _pdf_text(data, strict=True)
        elif extension == "xlsx":
            text = _xlsx_text(data, strict=True)
        elif extension in ("docx", "pptx"):
            text = (_docx_text if extension == "docx" else _pptx_text)(data)
        elif extension in PILOT_EXTENSIONS - {"adoc"}:
            if data.startswith((b"\xff\xfe", b"\xfe\xff")):
                text = data.decode("utf-16")
            else:
                try:
                    text = data.decode("utf-8-sig")
                except UnicodeDecodeError:
                    text = data.decode("gb18030")
            if "\x00" in text:
                return ""
        else:
            return ""
    except (ValueError, OSError, KeyError, IndexError, zipfile.BadZipFile, ElementTree.ParseError):
        return ""
    return text.strip() if len(text) < MAX_CHARS else ""


async def fetch_document_content(settings: Settings, doc: Document, *, complete=False) -> tuple[str, str]:
    """Return (text, source). Source names the channel for the review record;
    the text itself is the caller's ephemeral copy and must not be persisted."""
    if getattr(settings, "metadata_only", False):
        return "", "metadata_only"
    extension = (doc.extension or "").lower()
    if complete and extension not in PILOT_EXTENSIONS:
        return "", "unsupported"
    if doc.is_folder:
        return "", "unsupported"
    if not settings.content_extract_enabled:
        return "", "disabled"
    client = DingtalkClient(settings)
    if extension == "adoc":
        data = await client.export_native_document_docx(doc.node_id, settings.content_max_bytes)
        if not data:
            return "", "empty_download"
        text = (extract_complete_text if complete else extract_text)("docx", data)
        return text, ("dingtalk_adoc_export" if text else "extract_incomplete" if complete else "extract_empty")
    if extension not in EXTRACTABLE_EXTENSIONS:
        return "", "unsupported"
    if not settings.wiki_storage_space_id:
        return "", "disabled"
    if not doc.storage_dentry_id:
        # The numeric key arrives with the file's audit event; stock files
        # that predate the trail remain unreviewed unless a new body event occurs.
        return "", "no_numeric_id"
    if doc.size and doc.size > settings.content_max_bytes:
        return "", "too_large"
    data = await client.download_file_bytes(
        settings.wiki_storage_space_id, doc.storage_dentry_id, settings.content_max_bytes
    )
    if not data:
        return "", "empty_download"
    text = (extract_complete_text if complete else extract_text)(extension, data)
    return text, ("storage_download" if text else "extract_incomplete" if complete else "extract_empty")
