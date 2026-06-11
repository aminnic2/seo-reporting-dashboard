"""Tiny dependency-free PDF writer for simple text documents.

Generates a valid PDF 1.4 with Helvetica text — enough for the "Audit Setup" sheet
without adding WeasyPrint/ReportLab to the deployment.
"""
from typing import Any

_PAGE_W, _PAGE_H = 595, 842  # A4 in points
_MARGIN = 50
_LEAD = 15
_LINES_PER_PAGE = int((_PAGE_H - 2 * _MARGIN - 40) / _LEAD)


def _esc(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _latin(text: Any) -> str:
    return str(text if text is not None else "").encode("latin-1", errors="replace").decode("latin-1")


def _wrap(text: str, width: int = 92) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for w in words:
        if len(cur) + len(w) + 1 > width:
            lines.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    lines.append(cur)
    return lines or [""]


def simple_pdf(title: str, subtitle: str, rows: list[tuple[str, Any]]) -> bytes:
    """Build a one-column 'label: value' PDF. rows = [(label, value), ...]."""
    # Flatten rows into (is_label_line, text) lines with wrapping for long values.
    lines: list[tuple[str, str]] = []
    for label, value in rows:
        value_s = _latin(value) if str(value or "").strip() else "Not set"
        wrapped = _wrap(value_s)
        lines.append(("b", _latin(label)))
        for w in wrapped:
            lines.append(("n", "   " + w))
        lines.append(("n", ""))

    pages: list[list[tuple[str, str]]] = [lines[i:i + _LINES_PER_PAGE] for i in range(0, len(lines), _LINES_PER_PAGE)] or [[]]

    def content_stream(page_lines: list[tuple[str, str]], first: bool) -> bytes:
        parts = [f"BT {_LEAD} TL /F2 16 Tf {_MARGIN} {_PAGE_H - _MARGIN} Td"]
        if first:
            parts.append(f"({_esc(_latin(title))}) Tj")
            parts.append("/F1 9 Tf T*")
            parts.append(f"({_esc(_latin(subtitle))}) Tj")
            parts.append("T* T*")
        else:
            parts.append("/F1 10 Tf")
        for kind, text in page_lines:
            parts.append("/F2 10 Tf" if kind == "b" else "/F1 10 Tf")
            parts.append(f"({_esc(text)}) Tj T*")
        parts.append("ET")
        return "\n".join(parts).encode("latin-1", errors="replace")

    # Assemble objects: 1 catalog, 2 pages-root, fonts 3+4, then per page: page obj + content obj.
    objects: list[bytes] = []
    n_pages = len(pages)
    page_obj_ids = [5 + 2 * i for i in range(n_pages)]
    kids = " ".join(f"{oid} 0 R" for oid in page_obj_ids)
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {n_pages} >>".encode())
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")
    for i, page_lines in enumerate(pages):
        stream = content_stream(page_lines, first=(i == 0))
        page = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {_PAGE_W} {_PAGE_H}] "
            f"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> /Contents {6 + 2 * i} 0 R >>"
        ).encode()
        objects.append(page)
        objects.append(b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream")

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for idx, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{idx} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref_pos = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for off in offsets[1:]:
        out += f"{off:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n"
    ).encode()
    return bytes(out)
