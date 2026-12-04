"""PDF -> Markdown conversion (MarkItDown) run before any agent reads the RFP."""

from __future__ import annotations

import re
from pathlib import Path

# pdfminer emits "(cid:N)" for glyphs without a unicode mapping, e.g. bullets.
_CID = re.compile(r"\(cid:\d+\)")
_BLANK_RUNS = re.compile(r"\n{3,}")


class ConversionError(RuntimeError):
    pass


def clean_markdown(text: str) -> str:
    cleaned = _CID.sub("-", text.replace("\r\n", "\n"))
    cleaned = "\n".join(line.rstrip() for line in cleaned.split("\n"))
    return _BLANK_RUNS.sub("\n\n", cleaned).strip()


def pdf_to_markdown(pdf_path: str | Path) -> str:
    from markitdown import MarkItDown

    path = Path(pdf_path)
    if not path.is_file():
        raise ConversionError(f"PDF not found at {path}")
    try:
        result = MarkItDown(enable_plugins=False).convert(str(path))
    except Exception as exc:  # MarkItDown wraps parser errors in several types
        raise ConversionError(f"MarkItDown could not convert the PDF ({type(exc).__name__})") from exc
    markdown = clean_markdown(result.text_content or "")
    if not markdown:
        raise ConversionError("The PDF has no extractable text (scanned image PDFs are not supported yet).")
    return markdown
