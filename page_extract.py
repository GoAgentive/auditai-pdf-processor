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
    garbage=3 then writes only what's left. Annotations are baked too: their appearance streams
    have resources of their own, which may point at the shared dictionary; once baked they are
    page content and get cleaned like it. An annotation or field not shown on screen (Hidden or
    NoView) stays out, as it does in the original. As a last check, a page still carrying an
    image it doesn't draw is refused rather than sent.

    A page that shows only part of what it holds (a CropBox smaller than the content: pages
    split from a 2-up scan share one content stream and differ only by CropBox) is refused:
    the cut would still hold the other half. See `_content_outside_crop`.
    """
    single = fitz.open()
    try:
        single.insert_pdf(doc, from_page=page - 1, to_page=page - 1, links=False, annots=True)
        reason = _content_outside_crop(single[0])
        if reason:
            raise PageExtractError(f"Pages not cut out: page {page} {reason}", "NotCuttable")
        for xref in [x[0] for x in single[0].annot_xrefs()]:
            kind, flags = single.xref_get_key(xref, "F")
            flags = int(flags) if kind == "int" else 0
            if flags & 32 and not flags & 2:  # NoView: hide it, so bake leaves it out
                single.xref_set_key(xref, "F", str(flags | 2))
        single.bake(annots=True, widgets=True)
        single[0].clean_contents(sanitize=True)
        data = single.tobytes(garbage=3, deflate=True)
    finally:
        single.close()
    if _undrawn_images(data):
        raise PageExtractError(
            f"Pages not cut out: page {page} would carry images it doesn't draw", "NotCuttable"
        )
    return data


# Content this far past the visible area (in points) counts as another page's.
_CROP_SLACK = 2.0


def _content_outside_crop(page: "fitz.Page") -> str | None:
    """Why `page` (a disposable copy) holds content it doesn't show, or None. Checked only when
    its CropBox is smaller than its MediaBox (otherwise nothing can lie outside what's shown).
    MuPDF clips text, images and drawings to the CropBox, so the page is inspected with its
    CropBox opened to the whole MediaBox, then put back."""
    cropbox = fitz.Rect(page.cropbox)
    if cropbox.contains(fitz.Rect(page.mediabox)):
        return None
    page.set_cropbox(page.mediabox)
    try:
        return _content_outside(page, cropbox)
    finally:
        page.set_cropbox(cropbox)


def _content_outside(page: "fitz.Page", cropbox: "fitz.Rect") -> str | None:
    shown = fitz.Rect(
        cropbox.x0 - _CROP_SLACK, cropbox.y0 - _CROP_SLACK, cropbox.x1 + _CROP_SLACK, cropbox.y1 + _CROP_SLACK
    )
    # Text, images and drawings come back in unrotated coordinates, the CropBox's space
    # (measured on rotated pages too).
    for word in page.get_text("words"):
        box = fitz.Rect(word[:4])
        if not shown.contains(fitz.Point((box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2)):
            return "holds text outside the part of it that is shown"
    for info in page.get_image_info():
        box = fitz.Rect(info["bbox"])
        if box.get_area() and (box & shown).get_area() < 0.9 * box.get_area():
            return "holds an image extending outside the part of it that is shown"
    for drawing in page.get_drawings():
        box = fitz.Rect(drawing["rect"])
        if not box.is_empty and not box.intersects(shown):
            return "holds drawings outside the part of it that is shown"
    return None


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
            # A page that can't be cut safely is left out (the app reads it by link); the
            # others are still cut.
            try:
                yield page, page_pdf_bytes(doc, page)
            except PageExtractError as e:
                if e.error_type != "NotCuttable":
                    raise
                logger.info("Page %d left out: %s", page, e)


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
                    # Stop cutting as soon as an upload has failed.
                    failed = next((f for _, f in uploads if f.done() and f.exception()), None)
                    if failed:
                        failed.result()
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
