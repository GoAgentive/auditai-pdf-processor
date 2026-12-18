"""Cut chosen pages out of a PDF, one small PDF per page, for on-demand OCR.

The app OCRs only the pages it flagged. Sending Azure a presigned link to the whole file
hands it every page; sending each flagged page as its own PDF hands it only that page.
Each page is copied with its own resources (fonts, images, size, rotation) and nothing else:
the other pages' text and images are not in its bytes.
"""

import hashlib
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Iterator, List, Tuple

import fitz

logger = logging.getLogger(__name__)

# At most this many pages per call (on-demand OCR runs a file's flagged pages in one job).
MAX_PAGES = 500


class PageExtractError(ValueError):
    """A request this module refuses: says why, never with the document's content."""

    def __init__(self, message: str, error_type: str = "InvalidPages"):
        super().__init__(message)
        self.error_type = error_type


def document_level_rendering(doc: "fitz.Document") -> str | None:
    """Why a page of `doc` would look different cut out on its own, or None.

    A page's own objects travel with it (inherited rotation, size and resources are copied
    onto it), but two settings that change how a page LOOKS live in the document catalog and
    don't: optional content (layers), whose default on/off state is the document's, so a
    hidden layer shows once cut out; and a form that asks the viewer to draw its fields
    (AcroForm /NeedAppearances), whose fields would come out blank. Such a file is OCR'd
    whole, as before.
    """
    catalog = doc.pdf_catalog()
    if catalog <= 0:
        return None
    if doc.xref_get_key(catalog, "OCProperties")[0] != "null":
        return "the PDF has layers (optional content) whose visibility is set for the whole document"
    if doc.xref_get_key(catalog, "AcroForm/NeedAppearances") == ("bool", "true"):
        return "the PDF's form fields are drawn by the viewer (NeedAppearances)"
    return None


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
    """One page of `doc` (1-based) as a PDF of its own, holding nothing of the other pages.

    Copying a page copies its whole /Resources, and many files share one Resources dictionary
    across pages (or inherit it from the page tree): every page's scan would travel with each
    page. clean_contents(sanitize=True) rewrites the page's resources to what it actually
    draws. A form field's /Parent chain reaches its sibling fields on other pages, values
    included; bake() turns the page's fields into their drawn appearance and drops the chain.
    garbage=3 then writes only what's left. As a last check, a page still carrying an image it
    doesn't draw is refused rather than sent.
    """
    single = fitz.open()
    try:
        single.insert_pdf(doc, from_page=page - 1, to_page=page - 1, links=False, annots=True)
        single.bake(annots=False, widgets=True)
        single[0].clean_contents(sanitize=True)
        data = single.tobytes(garbage=3, deflate=True)
    finally:
        single.close()
    if _undrawn_images(data):
        raise PageExtractError(
            f"Pages not cut out: page {page} would carry images it doesn't draw", "NotCuttable"
        )
    return data


def _undrawn_images(data: bytes) -> set:
    with fitz.open("pdf", data) as cut:
        listed = {img[0] for img in cut.get_page_images(0, full=True)}
        drawn = {info["xref"] for info in cut[0].get_image_info(xrefs=True)}
    return listed - drawn


def iter_pages(local_path: str, pages: Any) -> Iterator[Tuple[int, bytes]]:
    """`(page, pdf_bytes)` for each page asked for, one at a time (a long run never holds every
    page in memory). Raises PageExtractError for a request the document can't answer (a
    password, a page past its end, a page that would look different or carry others' content);
    the document-wide checks run before the first page is yielded."""
    with fitz.open(local_path) as doc:
        if doc.needs_pass:
            raise PageExtractError(
                "File may be password protected: the PDF requires a password to open", "EncryptedPdf"
            )
        wanted = validate_pages(pages, doc.page_count)
        reason = document_level_rendering(doc)
        if reason:
            raise PageExtractError(f"Pages not cut out: {reason}", "NotCuttable")
        for page in wanted:
            yield page, page_pdf_bytes(doc, page)


def extract_pages(local_path: str, pages: Any) -> Dict[int, bytes]:
    """`{page: pdf_bytes}` for each page asked for (see `iter_pages`)."""
    return dict(iter_pages(local_path, pages))


# Uploads in flight at once: S3 puts overlap while the next page is cut.
UPLOAD_WORKERS = 8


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
        prefix = f"_lambda_results/{request_id}/{hashlib.md5(key.encode()).hexdigest()[:12]}/pages"
        written: Dict[str, str] = {}
        uploads = []

        def put(page_key: str, data: bytes) -> None:
            s3_client.put_object(Bucket=output_bucket, Key=page_key, Body=data, ContentType="application/pdf")

        try:
            with ThreadPoolExecutor(max_workers=UPLOAD_WORKERS) as pool:
                for page, data in iter_pages(local_path, pages):
                    page_key = f"{prefix}/page_{page}.pdf"
                    uploads.append((page_key, pool.submit(put, page_key, data)))
                    written[str(page)] = page_key
                    # Bound memory: wait for the oldest uploads before cutting further ahead.
                    while sum(not f.done() for _, f in uploads) >= UPLOAD_WORKERS * 2:
                        next(f for _, f in uploads if not f.done()).result()
                for _, future in uploads:
                    future.result()
        except Exception as e:
            # Nothing is handed back, so nothing written may stay behind: a cut page is a copy of
            # the client's page.
            _delete_keys(s3_client, output_bucket, [k for k, f in uploads if f.done() and not f.exception()])
            if isinstance(e, PageExtractError):
                return {"success": False, "error": str(e), "error_type": e.error_type}
            raise
        logger.info("Extracted %d page(s) of %s to %s", len(written), key, prefix)
        return {"success": True, "output_bucket": output_bucket, "pages": written}
    finally:
        if os.path.exists(local_path):
            os.remove(local_path)


def _delete_keys(s3_client, bucket: str, keys: List[str]) -> None:
    for i in range(0, len(keys), 1000):
        batch = keys[i : i + 1000]
        try:
            resp = s3_client.delete_objects(Bucket=bucket, Delete={"Objects": [{"Key": k} for k in batch], "Quiet": True})
            if resp.get("Errors"):
                logger.warning("Cut pages not deleted after a failed extract: %d in %s", len(resp["Errors"]), bucket)
        except Exception:
            logger.exception("Cut pages not deleted after a failed extract (%d in %s)", len(batch), bucket)
