import io
from dataclasses import dataclass
from typing import Any

import pdfplumber
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from core.errors import InvalidUploadError
from screening.text import normalize_text

PDF_MAGIC = b"%PDF-"
_MIN_HIDDEN_CHARS = 5
_TINY_FONT_PT = 2.0


def validate_pdf(data: bytes, *, max_bytes: int, max_pages: int) -> int:
    """Cheap structural checks done at upload time. Returns the page count."""
    if not data:
        raise InvalidUploadError("File is empty")
    if len(data) > max_bytes:
        raise InvalidUploadError(f"File exceeds {max_bytes // (1024 * 1024)} MB limit")
    if not data.startswith(PDF_MAGIC):
        raise InvalidUploadError("File is not a PDF")
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise InvalidUploadError("Password-protected PDFs are not supported")
        pages = len(reader.pages)
    except InvalidUploadError:
        raise
    except (PdfReadError, ValueError, KeyError, TypeError, OSError) as exc:
        raise InvalidUploadError("PDF is corrupt or unreadable") from exc
    if pages == 0:
        raise InvalidUploadError("PDF has no pages")
    if pages > max_pages:
        raise InvalidUploadError(f"Resume has {pages} pages; limit is {max_pages}")
    return pages


@dataclass(frozen=True)
class Extraction:
    text: str
    hidden_text: str
    two_column_pages: int
    page_count: int


def _is_white(color: Any) -> bool:
    if not isinstance(color, (tuple, list)) or not color:
        return False
    if not all(isinstance(c, (int, float)) for c in color):
        return False
    if len(color) == 4:  # CMYK: white is all zeros
        return all(c <= 0.05 for c in color)
    return all(c >= 0.95 for c in color)  # gray or RGB


def _dark_backgrounds(page: Any) -> list[tuple[float, float, float, float]]:
    """Filled, non-white rectangles (e.g. a coloured header band). White text on these is visible."""
    return [
        (r["x0"], r["top"], r["x1"], r["bottom"])
        for r in page.rects
        if r.get("fill") and not _is_white(r.get("non_stroking_color"))
    ]


def _is_hidden_char(obj: dict[str, Any], backgrounds: list[tuple[float, float, float, float]]) -> bool:
    if obj.get("object_type") != "char":
        return False
    if float(obj.get("size") or 10) < _TINY_FONT_PT:
        return True
    if not _is_white(obj.get("non_stroking_color")):
        return False
    cx, cy = (obj["x0"] + obj["x1"]) / 2, (obj["top"] + obj["bottom"]) / 2
    return not any(x0 <= cx <= x1 and top <= cy <= bottom for x0, top, x1, bottom in backgrounds)


def _find_gutter(words: list[dict[str, Any]], width: float) -> tuple[float, float] | None:
    """Find a vertical gutter splitting a page into two text columns.

    Words crossing the gutter are allowed only in a header band at the top (name, contact line).
    Returns (gutter_x, header_bottom) or None for single-column pages.
    """
    if len(words) < 40:
        return None
    best: tuple[int, float, float] | None = None
    x = width * 0.3
    while x <= width * 0.7:
        crossing = [w for w in words if w["x0"] < x < w["x1"]]
        header_bottom = max((w["bottom"] for w in crossing), default=0.0)
        body = [w for w in words if w["top"] > header_bottom]
        left = sum(1 for w in body if w["x1"] <= x)
        right = sum(1 for w in body if w["x0"] >= x)
        in_band = any(w["x0"] < x + 4 and w["x1"] > x - 4 for w in body)
        balanced = min(left, right) >= 0.15 * max(len(body), 1)
        if not in_band and balanced and len(crossing) <= max(3, len(words) // 20):
            score = min(left, right)
            if best is None or score > best[0]:
                best = (score, x, header_bottom)
        x += 2
    return (best[1], best[2]) if best else None


def _page_text(page: Any) -> tuple[str, bool]:
    # Ruled tables have aligned column gaps that look like a gutter; splitting them would
    # separate each row's cells, so table pages are read row by row instead.
    words = page.extract_words()
    gutter = None if page.find_tables() else _find_gutter(words, page.width)
    if gutter is None:
        return page.extract_text() or "", False
    x, header_bottom = gutter
    parts = []
    if header_bottom > 0:
        parts.append(page.crop((0, 0, page.width, header_bottom)).extract_text() or "")
    parts.append(page.crop((0, header_bottom, x, page.height)).extract_text() or "")
    parts.append(page.crop((x, header_bottom, page.width, page.height)).extract_text() or "")
    return "\n".join(parts), True


def extract_text(data: bytes) -> Extraction:
    """Layout-aware text extraction. Runs in a worker thread (pdfplumber is synchronous).

    White or microscopic text is removed before anything reaches the LLM: it is invisible
    to a human reviewer, so it is the classic place to hide prompt injections.
    """
    texts: list[str] = []
    hidden: list[str] = []
    two_col = 0
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for page in pdf.pages:
            backgrounds = _dark_backgrounds(page)
            hidden.append("".join(c["text"] for c in page.chars if _is_hidden_char(c, backgrounds)))
            visible = page.filter(lambda obj, bg=backgrounds: not _is_hidden_char(obj, bg))
            text, is_two_col = _page_text(visible)
            texts.append(text)
            two_col += int(is_two_col)
        page_count = len(pdf.pages)
    hidden_text = normalize_text(" ".join(hidden))
    if len(hidden_text.replace(" ", "")) < _MIN_HIDDEN_CHARS:
        hidden_text = ""
    return Extraction(
        text=normalize_text("\n\n".join(texts)),
        hidden_text=hidden_text,
        two_column_pages=two_col,
        page_count=page_count,
    )
