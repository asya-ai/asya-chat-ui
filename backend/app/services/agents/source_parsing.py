from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from pypdf import PdfReader

MAX_EXTRACTED_CHARS = 1_000_000

TEXT_EXTENSIONS = {
    ".txt",
    ".md",
    ".markdown",
    ".csv",
    ".json",
    ".xml",
    ".html",
    ".htm",
    ".yaml",
    ".yml",
    ".log",
    ".ini",
    ".cfg",
}


def _trim_text(value: str) -> str:
    cleaned = re.sub(r"\r\n?", "\n", value)
    cleaned = cleaned.replace("\x00", "")
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    if len(cleaned) > MAX_EXTRACTED_CHARS:
        return cleaned[:MAX_EXTRACTED_CHARS]
    return cleaned


def _decode_text_bytes(raw: bytes) -> str:
    for encoding in ("utf-8", "utf-16", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError("Could not decode text content")


# pypdf's default (2M) rejects legitimate dense pages such as CAD drawings and map exports.
PDF_STREAM_PARSING_BUDGET = 20_000_000


def _extract_pdf(raw: bytes) -> str:
    from pypdf._configuration import CURRENT_CONFIGURATION
    from pypdf.errors import PyPdfError

    token = CURRENT_CONFIGURATION.set(
        CURRENT_CONFIGURATION.get().with_overwrites(
            stream_parsing_work_maximum_count=PDF_STREAM_PARSING_BUDGET
        )
    )
    try:
        reader = PdfReader(io.BytesIO(raw))
        pages: list[str] = []
        skipped: list[int] = []
        for index, page in enumerate(reader.pages, start=1):
            try:
                pages.append(page.extract_text() or "")
            except PyPdfError:
                # One oversized or malformed page shouldn't lose the rest of the document.
                skipped.append(index)
                pages.append(f"[Page {index}: text could not be extracted]")
    finally:
        CURRENT_CONFIGURATION.reset(token)
    if skipped and len(skipped) == len(pages):
        raise ValueError(
            "Could not extract text from this PDF: its pages are too complex to parse "
            "(e.g. drawings or scanned images). Try exporting it as a text-based PDF."
        )
    return "\n\n".join(pages)


def _extract_docx(raw: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        with archive.open("word/document.xml") as handle:
            root = ET.fromstring(handle.read())
    texts = [node.text or "" for node in root.iter() if node.tag.endswith("}t")]
    return "\n".join(part for part in texts if part.strip())


def _extract_doc(raw: bytes) -> str:
    """Extract text from a legacy Word 97-2003 (.doc) file via its piece table."""
    import struct

    import olefile

    if not olefile.isOleFile(io.BytesIO(raw)):
        # Some ".doc" files are actually RTF, HTML or docx renamed.
        if raw[:4] == b"PK\x03\x04":
            return _extract_docx(raw)
        if raw[:5] == b"{\\rtf":
            return _extract_rtf(raw)
        return _decode_text_bytes(raw)

    with olefile.OleFileIO(io.BytesIO(raw)) as ole:
        if not ole.exists("WordDocument"):
            raise ValueError("File is not a Word document.")
        word = ole.openstream("WordDocument").read()
        flags = struct.unpack_from("<H", word, 0x0A)[0]
        if flags & 0x0100:
            raise ValueError("Encrypted .doc files are not supported.")
        table_name = "1Table" if flags & 0x0200 else "0Table"
        if not ole.exists(table_name):
            raise ValueError("Corrupt .doc file: table stream missing.")
        table = ole.openstream(table_name).read()

    # FibRgFcLcb97: fcClx at index 33 (8 bytes per pair) after the FibRgLw block.
    csw = struct.unpack_from("<H", word, 32)[0]
    pos = 34 + csw * 2
    cslw = struct.unpack_from("<H", word, pos)[0]
    pos += 2 + cslw * 4 + 2  # skip FibRgLw and cbRgFcLcb
    fc_clx, lcb_clx = struct.unpack_from("<II", word, pos + 33 * 8)
    clx = table[fc_clx : fc_clx + lcb_clx]

    i = 0
    while i < len(clx) and clx[i] == 0x01:  # skip Prc entries
        i += 3 + struct.unpack_from("<H", clx, i + 1)[0]
    if i >= len(clx) or clx[i] != 0x02:
        raise ValueError("Corrupt .doc file: piece table missing.")
    lcb = struct.unpack_from("<I", clx, i + 1)[0]
    plc = clx[i + 5 : i + 5 + lcb]
    n = (lcb - 4) // 12
    cps = struct.unpack_from(f"<{n + 1}I", plc, 0)
    parts: list[str] = []
    for k in range(n):
        fc = struct.unpack_from("<I", plc, (n + 1) * 4 + k * 8 + 2)[0]
        count = cps[k + 1] - cps[k]
        if fc & 0x40000000:
            start = (fc & 0x3FFFFFFF) // 2
            parts.append(word[start : start + count].decode("cp1252", errors="replace"))
        else:
            parts.append(word[fc : fc + count * 2].decode("utf-16-le", errors="replace"))
    text = "".join(parts)
    # Drop field codes (\x13 code \x14 result \x15 -> result) and normalise control chars.
    text = re.sub(r"\x13[^\x13\x14\x15]*\x14", "", text)
    text = re.sub(r"\x13[^\x13\x15]*\x15", "", text)
    text = text.translate({0x0D: "\n", 0x0B: "\n", 0x0C: "\n", 0x07: "\t", 0x15: None, 0x14: None})
    text = re.sub(r"[\x00-\x08\x0e-\x1f]", "", text)
    return "\n".join(line.rstrip() for line in text.splitlines() if line.strip())


_RTF_SKIP_DESTINATIONS = {
    "fonttbl", "colortbl", "stylesheet", "info", "pict", "object", "header", "footer",
    "headerl", "headerr", "footerl", "footerr", "listtable", "listoverridetable",
    "themedata", "colorschememapping", "latentstyles", "datastore", "xmlnstbl",
    "rsidtbl", "generator", "filetbl", "revtbl", "pgdsctbl", "fldinst",
}


def _extract_rtf(raw: bytes) -> str:
    """Minimal RTF to plain-text converter (handles groups, escapes and unicode)."""
    src = raw.decode("latin-1", errors="ignore")
    out: list[str] = []
    stack: list[tuple[bool, int]] = []
    skip = False
    uc = 1
    pending_skip = 0
    codepage = "cp1252"
    i, n = 0, len(src)
    token = re.compile(r"\\([a-zA-Z]+)(-?\d+)? ?|\\'([0-9a-fA-F]{2})|\\(.)|([{}])|([^\\{}\r\n]+)|[\r\n]+", re.S)
    while i < n:
        m = token.match(src, i)
        if not m:
            i += 1
            continue
        i = m.end()
        word, arg, hexc, sym, brace, plain = m.groups()
        if brace == "{":
            stack.append((skip, uc))
            continue
        if brace == "}":
            if stack:
                skip, uc = stack.pop()
            continue
        if pending_skip and (hexc or plain):
            if plain:
                drop = min(pending_skip, len(plain))
                plain = plain[drop:]
                pending_skip -= drop
            else:
                pending_skip -= 1
                continue
        if sym is not None:
            if sym == "*":
                skip = True
            elif not skip:
                if sym in "\\{}":
                    out.append(sym)
                elif sym == "~":
                    out.append(" ")
                elif sym == "-":
                    pass
                elif sym == "_":
                    out.append("-")
            continue
        if word:
            if word in _RTF_SKIP_DESTINATIONS:
                skip = True
            elif word == "ansicpg" and arg:
                codepage = f"cp{arg}"
            elif word == "uc" and arg:
                uc = int(arg)
            elif skip:
                pass
            elif word == "u" and arg:
                code = int(arg)
                out.append(chr(code + 65536 if code < 0 else code))
                pending_skip = uc
            elif word in {"par", "line", "row", "sect", "page"}:
                out.append("\n")
            elif word in {"tab", "cell"}:
                out.append("\t")
            continue
        if skip:
            continue
        if hexc:
            try:
                out.append(bytes([int(hexc, 16)]).decode(codepage, errors="replace"))
            except LookupError:
                out.append(bytes([int(hexc, 16)]).decode("cp1252", errors="replace"))
        elif plain:
            out.append(plain)
    text = "".join(out)
    return "\n".join(line.rstrip() for line in text.splitlines() if line.strip())


def _extract_ppt(raw: bytes) -> str:
    """Extract text from a legacy PowerPoint 97-2003 (.ppt) file."""
    import struct

    import olefile

    if raw[:4] == b"PK\x03\x04":
        return _extract_pptx(raw)
    if not olefile.isOleFile(io.BytesIO(raw)):
        raise ValueError("File is not a PowerPoint document.")
    with olefile.OleFileIO(io.BytesIO(raw)) as ole:
        if not ole.exists("PowerPoint Document"):
            raise ValueError("File is not a PowerPoint document.")
        stream = ole.openstream("PowerPoint Document").read()

    parts: list[str] = []
    seen_slide_marker = False

    def walk(start: int, end: int) -> None:
        nonlocal seen_slide_marker
        pos = start
        while pos + 8 <= end:
            ver_inst, rec_type, rec_len = struct.unpack_from("<HHI", stream, pos)
            body = pos + 8
            if body + rec_len > end:
                break
            if (ver_inst & 0x000F) == 0x000F:  # container
                if rec_type in {0x03EE, 0x03F0}:  # Slide / Notes container: new block
                    parts.append("")
                walk(body, body + rec_len)
            elif rec_type == 0x0FA0:  # TextCharsAtom
                parts.append(stream[body : body + rec_len].decode("utf-16-le", errors="replace"))
            elif rec_type == 0x0FA8:  # TextBytesAtom
                parts.append(stream[body : body + rec_len].decode("cp1252", errors="replace"))
            elif rec_type == 0x0FBA:  # CString (e.g. names); skip
                pass
            pos = body + rec_len

    walk(0, len(stream))
    text = "\n".join(parts).replace("\r", "\n").replace("\x0b", "\n")
    text = re.sub(r"[\x00-\x08\x0e-\x1f]", "", text)
    lines: list[str] = []
    for line in text.splitlines():
        if line.strip() and (not lines or lines[-1] != line.rstrip()):
            lines.append(line.rstrip())
    return "\n".join(lines)


def _extract_pptx(raw: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        slide_names = sorted(
            [name for name in archive.namelist() if name.startswith("ppt/slides/slide") and name.endswith(".xml")]
        )
        chunks: list[str] = []
        for name in slide_names:
            with archive.open(name) as handle:
                root = ET.fromstring(handle.read())
            texts = [node.text or "" for node in root.iter() if node.tag.endswith("}t")]
            slide_text = "\n".join(part for part in texts if part.strip())
            if slide_text:
                chunks.append(slide_text)
    return "\n\n".join(chunks)


def _extract_xlsx(raw: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in archive.namelist():
            root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
            shared_strings = [node.text or "" for node in root.iter() if node.tag.endswith("}t")]

        sheet_names = sorted(
            [name for name in archive.namelist() if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")]
        )
        lines: list[str] = []
        for sheet_name in sheet_names:
            root = ET.fromstring(archive.read(sheet_name))
            for row in [node for node in root.iter() if node.tag.endswith("}row")]:
                values: list[str] = []
                for cell in [node for node in row if node.tag.endswith("}c")]:
                    value_node = next((n for n in cell if n.tag.endswith("}v")), None)
                    if value_node is None or value_node.text is None:
                        inline_node = next((n for n in cell.iter() if n.tag.endswith("}t")), None)
                        values.append((inline_node.text or "") if inline_node is not None else "")
                        continue
                    raw_value = value_node.text
                    if cell.attrib.get("t") == "s":
                        try:
                            idx = int(raw_value)
                            values.append(shared_strings[idx] if 0 <= idx < len(shared_strings) else "")
                        except ValueError:
                            values.append(raw_value)
                    else:
                        values.append(raw_value)
                if any(item.strip() for item in values):
                    lines.append("\t".join(values))
    return "\n".join(lines)


def _extract_xls(raw: bytes) -> str:
    try:
        import xlrd  # type: ignore
    except Exception as exc:
        raise ValueError("XLS support requires xlrd dependency") from exc
    workbook = xlrd.open_workbook(file_contents=raw)
    lines: list[str] = []
    for sheet in workbook.sheets():
        for row_idx in range(sheet.nrows):
            values = [str(sheet.cell_value(row_idx, col_idx)) for col_idx in range(sheet.ncols)]
            if any(value.strip() for value in values):
                lines.append("\t".join(values))
    return "\n".join(lines)


def _extract_odf(raw: bytes) -> str:
    """Extract text from Open Document Format files (.odt, .ods, .odp, etc.)."""
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        if "content.xml" not in archive.namelist():
            raise ValueError("Invalid ODF file: missing content.xml")
        root = ET.fromstring(archive.read("content.xml"))
        texts: list[str] = []
        for elem in root.iter():
            if elem.text and elem.text.strip():
                texts.append(elem.text.strip())
            if elem.tail and elem.tail.strip():
                texts.append(elem.tail.strip())
    return "\n".join(texts)


SIGNED_CONTAINER_EXTENSIONS = {".edoc", ".asice", ".sce", ".bdoc", ".asics", ".scs"}

_XML_NS = {
    "ds": "http://www.w3.org/2000/09/xmldsig#",
    "xades": "http://uri.etsi.org/01903/v1.3.2#",
}


def _describe_signer_cert(b64_cert: str) -> dict[str, str]:
    import base64

    from cryptography import x509
    from cryptography.x509.oid import NameOID

    cert = x509.load_der_x509_certificate(base64.b64decode("".join(b64_cert.split())))

    def _attr(name: x509.Name, oid: x509.ObjectIdentifier) -> str:
        values = name.get_attributes_for_oid(oid)
        return str(values[0].value) if values else ""

    subject = cert.subject
    given = _attr(subject, NameOID.GIVEN_NAME)
    surname = _attr(subject, NameOID.SURNAME)
    full_name = " ".join(p for p in (given, surname) if p) or _attr(subject, NameOID.COMMON_NAME)
    return {
        "name": full_name,
        "organization": _attr(subject, NameOID.ORGANIZATION_NAME),
        "serial_number": _attr(subject, NameOID.SERIAL_NUMBER),
        "issuer": _attr(cert.issuer, NameOID.COMMON_NAME) or _attr(cert.issuer, NameOID.ORGANIZATION_NAME),
        "valid_until": cert.not_valid_after_utc.date().isoformat(),
    }


def _describe_signature(xml_bytes: bytes) -> list[str]:
    """Summarize XAdES signatures (who, when, what) from a META-INF signature file."""
    root = ET.fromstring(xml_bytes)
    signatures = root.findall(".//ds:Signature", _XML_NS)
    if root.tag == f"{{{_XML_NS['ds']}}}Signature":
        signatures = [root]
    lines: list[str] = []
    for sig in signatures:
        info: dict[str, str] = {}
        cert_el = sig.find(".//ds:KeyInfo//ds:X509Certificate", _XML_NS)
        if cert_el is not None and (cert_el.text or "").strip():
            try:
                info.update(_describe_signer_cert(cert_el.text or ""))
            except Exception:  # noqa: BLE001 - malformed cert shouldn't block text extraction
                pass
        time_el = sig.find(".//xades:SigningTime", _XML_NS)
        if time_el is not None and time_el.text:
            info["signed_at"] = time_el.text.strip()
        role_el = sig.find(".//xades:ClaimedRole", _XML_NS)
        if role_el is not None and role_el.text:
            info["role"] = role_el.text.strip()
        place_el = sig.find(".//xades:SignatureProductionPlace", _XML_NS)
        if place_el is not None:
            place = ", ".join(t.strip() for t in place_el.itertext() if t.strip())
            if place:
                info["place"] = place
        signed_files = [
            ref.get("URI", "").split("/")[-1]
            for ref in sig.findall("./ds:SignedInfo/ds:Reference", _XML_NS)
            if ref.get("URI") and not ref.get("URI", "").startswith("#")
        ]
        parts = [f"Signer: {info.get('name') or 'unknown'}"]
        if info.get("serial_number"):
            parts.append(f"ID: {info['serial_number']}")
        if info.get("organization"):
            parts.append(f"Organization: {info['organization']}")
        if info.get("role"):
            parts.append(f"Role: {info['role']}")
        parts.append(f"Signed at: {info.get('signed_at') or 'unknown'}")
        if info.get("place"):
            parts.append(f"Place: {info['place']}")
        if info.get("issuer"):
            parts.append(f"Certificate issuer: {info['issuer']}")
        if info.get("valid_until"):
            parts.append(f"Certificate valid until: {info['valid_until']}")
        if signed_files:
            parts.append(f"Signed files: {', '.join(signed_files)}")
        lines.append("- " + "; ".join(parts))
    return lines


def _extract_signed_container(raw: bytes, *, depth: int = 0) -> str:
    """ASiC/eDoc e-signature containers: zip holding signed files plus META-INF signatures."""
    if depth > 2:
        return ""
    parts: list[str] = []
    signature_lines: list[str] = []
    errors: list[str] = []
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        for info in archive.infolist():
            name = info.filename
            if info.is_dir() or name == "mimetype":
                continue
            if name.upper().startswith("META-INF/"):
                if "signature" in name.lower() and name.lower().endswith(".xml"):
                    try:
                        signature_lines.extend(_describe_signature(archive.read(info)))
                    except ET.ParseError:
                        signature_lines.append(f"- {Path(name).name}: unreadable signature file")
                continue
            inner = archive.read(info)
            try:
                if Path(name.lower()).suffix in SIGNED_CONTAINER_EXTENSIONS:
                    text = _extract_signed_container(inner, depth=depth + 1)
                else:
                    text = extract_text_from_file(file_name=name, content_type=None, data=inner)
            except ValueError as exc:
                errors.append(f"{name}: {exc}")
                continue
            if text.strip():
                parts.append(f"=== {Path(name).name} ===\n{text.strip()}")
    if not parts and not signature_lines:
        detail = "; ".join(errors) or "no signed documents found"
        raise ValueError(f"Could not extract text from signed container ({detail}).")
    header = "=== Signatures ===\n" + ("\n".join(signature_lines) or "- none found")
    return "\n\n".join([header, *parts])


def extract_text_from_file(
    *,
    file_name: str | None,
    content_type: str | None,
    data: bytes,
) -> str:
    ext = Path((file_name or "").lower()).suffix
    mime = (content_type or "").lower()

    if ext in TEXT_EXTENSIONS or mime.startswith("text/"):
        return _trim_text(_decode_text_bytes(data))
    if ext == ".pdf" or "pdf" in mime:
        return _trim_text(_extract_pdf(data))
    if ext == ".docx":
        return _trim_text(_extract_docx(data))
    if ext in {".xlsx", ".xls"}:
        # Trust the file signature over the extension: renamed workbooks are common.
        if data[:4] == b"PK\x03\x04":
            return _trim_text(_extract_xlsx(data))
        if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
            return _trim_text(_extract_xls(data))
        if ext == ".xlsx":
            return _trim_text(_extract_xlsx(data))
        return _trim_text(_extract_xls(data))
    if ext == ".pptx":
        return _trim_text(_extract_pptx(data))
    if ext in {".odt", ".ods", ".odp", ".odg", ".odf"}:
        return _trim_text(_extract_odf(data))
    if ext in SIGNED_CONTAINER_EXTENSIONS or "asic" in mime:
        return _trim_text(_extract_signed_container(data))
    if ext in {".doc", ".dot"} or mime == "application/msword":
        return _trim_text(_extract_doc(data))
    if ext in {".ppt", ".pps", ".pot"} or mime == "application/vnd.ms-powerpoint":
        return _trim_text(_extract_ppt(data))
    if ext == ".rtf" or mime in {"application/rtf", "text/rtf"} or data[:5] == b"{\\rtf":
        return _trim_text(_extract_rtf(data))

    if mime.startswith(("image/", "audio/", "video/")):
        raise ValueError(
            f"Files with content type '{content_type}' cannot be indexed as text. "
            "Upload a text-based document instead."
        )

    # Unknown file types are only safe to accept when they are valid UTF-8 text.
    try:
        return _trim_text(data.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise ValueError("Unsupported binary file format. Upload a text-based document instead.") from exc
