"""Cut chosen pages out of a PDF, one small PDF per page, for on-demand OCR.

The app OCRs only the pages it flagged. Sending Azure a presigned link to the whole file
hands it every page; sending each flagged page as its own PDF hands it only that page.
Each page is copied with its own resources (fonts, images, size, rotation) and nothing else:
the other pages' text and images are not in its bytes.
"""

import hashlib
import logging
import os
from typing import Any, Dict, List

import fitz

logger = logging.getLogger(__name__)

# At most this many pages per call (on-demand OCR runs a file's flagged pages in one job).
MAX_PAGES = 500


class PageExtractError(ValueError):
    """A request this module refuses: says why, never with the document's content."""


def validate_pages(pages: Any, page_count: int | None = None) -> List[int]:
    """1-based page numbers, each once, in order. Refuses anything else."""
    if not isinstance(pages, list) or not pages:
        raise PageExtractError("pages must be a non-empty list of page numbers")
    if len(pages) > MAX_PAGES:
        raise PageExtractError(f"at most {MAX_PAGES} pages per call")
    out: List[int] = []
    for page in pages:
        # bool is an int in Python; True is not page 1.
        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            raise PageExtractError(f"invalid page number: {page!r}")
        if page_count is not None and page > page_count:
            raise PageExtractError(f"page {page} is past the document's {page_count} pages")
        if page not in out:
            out.append(page)
    return out


def page_pdf_bytes(doc: "fitz.Document", page: int) -> bytes:
    """One page of `doc` (1-based) as a PDF of its own."""
    single = fitz.open()
    try:
        single.insert_pdf(doc, from_page=page - 1, to_page=page - 1, links=False, annots=True)
        # garbage=3 drops objects no page uses and merges duplicates, so only this page's
        # resources are written.
        return single.tobytes(garbage=3, deflate=True)
    finally:
        single.close()


def extract_pages(local_path: str, pages: Any) -> Dict[int, bytes]:
    """`{page: pdf_bytes}` for each page asked for. Raises PageExtractError for a request
    the document can't answer (a password, a page past its end)."""
    with fitz.open(local_path) as doc:
        if doc.needs_pass:
            raise PageExtractError("File may be password protected: the PDF requires a password to open")
        wanted = validate_pages(pages, doc.page_count)
        return {page: page_pdf_bytes(doc, page) for page in wanted}


def extract_pages_from_s3(
    s3_client,
    bucket: str,
    key: str,
    pages: Any,
    output_bucket: str,
    request_id: str,
) -> Dict[str, Any]:
    """Downloads the PDF, writes each page asked for to
    `_lambda_results/<request_id>/<hash>/pages/page_<n>.pdf` in `output_bucket`, and returns
    `{"success": True, "output_bucket", "pages": {"<n>": key}}`, or `{"success": False,
    "error", "error_type"}`. The app reads each page's bytes, sends them to OCR, then deletes them."""
    validate_pages(pages)
    local_path = f"/tmp/extract-{hashlib.md5(f'{request_id}/{key}'.encode()).hexdigest()[:12]}.pdf"
    try:
        s3_client.download_file(bucket, key, local_path)
        try:
            extracted = extract_pages(local_path, pages)
        except PageExtractError as e:
            error_type = "EncryptedPdf" if "password" in str(e) else "InvalidPages"
            return {"success": False, "error": str(e), "error_type": error_type}
        prefix = f"_lambda_results/{request_id}/{hashlib.md5(key.encode()).hexdigest()[:12]}/pages"
        written: Dict[str, str] = {}
        for page, data in extracted.items():
            page_key = f"{prefix}/page_{page}.pdf"
            s3_client.put_object(Bucket=output_bucket, Key=page_key, Body=data, ContentType="application/pdf")
            written[str(page)] = page_key
        logger.info("Extracted %d page(s) of %s to %s", len(written), key, prefix)
        return {"success": True, "output_bucket": output_bucket, "pages": written}
    finally:
        if os.path.exists(local_path):
            os.remove(local_path)
