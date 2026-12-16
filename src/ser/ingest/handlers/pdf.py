import uuid
from pathlib import Path

import pymupdf
from liteparse import LiteParse, models

from ser.ingest.models import Document


def extract_pdf_file(path: Path) -> Document:
    """Extract digital, scanned, and mixed PDFs with local OCRia-nano OCR and layout."""
    resolved = path.resolve()
    url = resolved.as_uri()
    title = resolved.stem.replace("_", " ").replace("-", " ").title()
    with pymupdf.open(resolved) as pdf:
        page_count = len(pdf)
        meta_title = (pdf.metadata or {}).get("title")
        if meta_title and len(meta_title.strip()) > 3:
            title = meta_title.strip()

    if not any(model.name == "ocria-nano" and model.complete for model in models.list()):
        models.pull("ocria-nano")

    # LiteParse's default 1,000-page limit would silently truncate longer books.
    result = LiteParse(
        ocr_backend="ocria-nano", output_format="markdown",
        max_pages=page_count, quiet=True,
    ).parse(resolved)
    if result.num_pages != page_count:
        raise RuntimeError(f"PDF extraction returned {result.num_pages} of {page_count} pages: {resolved}")
    markdown_text = result.text
    if not markdown_text.strip():
        raise ValueError(f"No readable text found in PDF: {resolved}")
    if not markdown_text.lstrip().startswith("#"):
        markdown_text = f"# {title}\n\n{markdown_text}"

    return Document(
        page_id=str(uuid.uuid5(uuid.NAMESPACE_URL, url)),
        title=title,
        url=url,
        text=markdown_text,
        source_type="pdf",
    )
