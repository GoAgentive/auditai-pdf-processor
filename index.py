"""AWS Lambda handler for PDF processing with PyMuPDF.

Thin entry point that orchestrates:
1. Early per-page check (fast word extraction; flags pages needing OCR)
2. Parallel markdown extraction (multiprocessing across 6 vCPUs)
3. Parallel S3 output (ThreadPoolExecutor for per-page writes)
"""

import json
import time
import boto3
import fitz
import logging
import os
from typing import Dict, Any

from models import DocumentInfo, PDFProcessingResponse
from quality_check import (
    OCR_REASON_MARKDOWN_DROPPED_TEXT,
    markdown_dropped_text,
    run_early_quality_check,
)
from extraction import (
    chunks_by_page,
    extract_markdown_parallel,
    extract_words,
    extract_graphics,
    build_structured_data,
    build_graphics_only_data,
)
from s3_output import should_use_s3_output, write_results_to_s3
from page_extract import PageExtractError, extract_pages_from_s3

# Configure logging — AWS Lambda pre-configures the root logger,
# so basicConfig() is a no-op. Explicitly set the level instead.
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
# Also ensure root logger level allows INFO through
logging.getLogger().setLevel(logging.INFO)

# Log library versions at module load time
import pymupdf4llm

print(f"PyMuPDF (fitz) version: {fitz.version}")
print(f"pymupdf4llm version: {pymupdf4llm.__version__}")

s3_client = boto3.client("s3")


def process_pdf_from_s3(
    bucket: str,
    key: str,
    graphics_mode: str = "none",
    output_bucket: str = None,
    request_id: str = None,
    max_words: int | None = None,
) -> Dict[str, Any]:
    """
    Download PDF from S3 to /tmp, process it, and return results.

    Pipeline:
    1. Download to /tmp
    2. Early per-page check (word extraction; renders sparse pages only)
    3. Return early only for TOO_MANY_WORDS or a zero-page document
    4. Parallel markdown extraction (multiprocessing)
    5. Word bounding boxes; per-page markdown check (dropped text -> plain text + flag)
    6. Optional graphics extraction
    7. S3 output for large docs, inline for small
    """
    local_path = f"/tmp/{os.path.basename(key)}"
    try:
        # Step 1: Download PDF to /tmp
        s3_client.download_file(bucket, key, local_path)
        file_size = os.path.getsize(local_path)
        logger.info("Downloaded %s (%d bytes) to %s", key, file_size, local_path)

        # A PDF that needs a user password can't be read at all (neither by
        # us nor by OCR); say so instead of failing on the first page read.
        # An owner-password-only PDF opens normally and is processed.
        with fitz.open(local_path) as probe:
            if probe.needs_pass:
                return {
                    "success": False,
                    "error": "File may be password protected: the PDF requires a password to open",
                    "error_type": "EncryptedPdf",
                }

        # Step 2: Early quality check (fast — no pymupdf4llm)
        if graphics_mode != "graphics_only":
            passed, stats = run_early_quality_check(local_path, max_words=max_words)
            logger.info(
                "Quality check: passed=%s, stats=%s",
                passed,
                {k: v for k, v in stats.items() if k != "page_flags"},
            )

            # Only whole-file verdicts fail here: the word ceiling and a
            # document with no pages. Content problems are per-page flags.
            if not passed:
                failure = {
                    "success": False,
                    "error": stats.get("failure_reason", "Quality check failed"),
                    "error_type": "QualityCheckFailed",
                    "word_count": stats.get("word_count", 0),
                    "page_count": stats.get("page_count", 0),
                }
                # Structured verdicts (e.g. TOO_MANY_WORDS) the app maps to a
                # terminal status.
                if stats.get("error_code"):
                    failure["error_code"] = stats["error_code"]
                    failure["word_limit"] = stats.get("word_limit")
                return failure

        # Open document for processing
        pdf_document = fitz.open(local_path)
        try:
            page_count = len(pdf_document)
            metadata = pdf_document.metadata

            document_info = DocumentInfo(
                page_count=int(page_count),
                file_size=int(file_size),
                title=str(metadata.get("title", "") or ""),
                author=str(metadata.get("author", "") or ""),
                subject=str(metadata.get("subject", "") or ""),
                creator=str(metadata.get("creator", "") or ""),
            )

            # Graphics-only mode: skip text extraction entirely
            pages_needing_ocr = None
            if graphics_mode == "graphics_only":
                per_page_graphics = extract_graphics(pdf_document)
                structured_data = build_graphics_only_data(per_page_graphics)
                word_bounding_boxes = []
            else:
                # Step 3: Parallel markdown extraction
                page_chunks = chunks_by_page(
                    extract_markdown_parallel(local_path, page_count), page_count
                )

                # Step 4: Word bounding boxes (fast, ~0.3s)
                word_bounding_boxes = extract_words(pdf_document)

                # Step 4b: Per-page markdown check. A page whose markdown
                # dropped its words (or has no chunk) returns plain text.
                page_flags = dict(stats.get("page_flags", {}))
                words_by_page: Dict[int, list] = {}
                for wb in word_bounding_boxes:
                    words_by_page.setdefault(wb.page, []).append(wb.text)
                plain_text = {}
                for number in range(1, page_count + 1):
                    chunk = page_chunks.get(number)
                    markdown = (chunk.get("text") or "") if chunk else ""
                    dropped = markdown_dropped_text(markdown, words_by_page.get(number, []))
                    if chunk is None or dropped:
                        plain_text[number] = pdf_document[number - 1].get_text("text").strip()
                    if dropped:
                        page_flags.setdefault(number, OCR_REASON_MARKDOWN_DROPPED_TEXT)
                page_flags = dict(sorted(page_flags.items()))
                pages_needing_ocr = [
                    {"page": number, "reason": reason} for number, reason in page_flags.items()
                ]
                logger.info(
                    "Pages needing OCR: %d of %d (%s); missing chunks: %d",
                    len(pages_needing_ocr),
                    page_count,
                    pages_needing_ocr[:20],
                    page_count - len(page_chunks),
                )

                # Step 5: Optional graphics
                per_page_graphics = None
                if graphics_mode == "full":
                    per_page_graphics = extract_graphics(pdf_document)

                structured_data = build_structured_data(
                    page_count,
                    page_chunks,
                    graphics_mode,
                    per_page_graphics,
                    plain_text=plain_text,
                    page_flags=page_flags,
                )

            logger.info(
                "Extraction complete: pages=%d, words=%d, structured_pages=%d",
                page_count,
                len(word_bounding_boxes),
                len(structured_data),
            )

            # Step 6: Output
            if should_use_s3_output(page_count, output_bucket, request_id):
                manifest_key = write_results_to_s3(
                    s3_client,
                    output_bucket,
                    request_id,
                    key,
                    word_bounding_boxes,
                    structured_data,
                    document_info.to_dict(),
                    pages_needing_ocr=pages_needing_ocr,
                )
                result = {
                    "success": True,
                    "output_mode": "s3",
                    "manifest_key": manifest_key,
                    "output_bucket": output_bucket,
                    "document_info": document_info.to_dict(),
                    "page_count": int(page_count),
                    "word_count": int(len(word_bounding_boxes)),
                }
                if pages_needing_ocr is not None:
                    result["pages_needing_ocr"] = pages_needing_ocr
                return result

            # Inline response for small documents
            response = PDFProcessingResponse(
                success=True,
                document_info=document_info,
                word_bounding_boxes=word_bounding_boxes,
                word_count=int(len(word_bounding_boxes)),
                structured_data=structured_data,
                pages_needing_ocr=pages_needing_ocr,
            )
            return response.to_dict()

        finally:
            pdf_document.close()

    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        logger.error("Error processing PDF: %s\n%s", str(e), tb)
        return {
            "success": False,
            "error": f"{str(e)} | traceback: {tb[-500:]}",
            "error_type": type(e).__name__,
        }
    finally:
        if os.path.exists(local_path):
            os.remove(local_path)


def lambda_handler(event, context):
    """
    AWS Lambda handler for PDF processing.

    Expected event format:
    {
        "s3_path": "s3://bucket-name/path/to/file.pdf",
        "graphics_mode": "none" | "full" | "graphics_only"  (optional, default: "none"),
        "output_bucket": "bucket-name"  (optional, enables per-page S3 output for large docs),
        "request_id": "unique-id"  (optional, used for S3 output key prefix),
        "max_words": 500000  (optional, per-file word ceiling; 0 disables; defaults to OCR_MAX_WORDS_PER_FILE)
    }

    Or, for on-demand OCR (page_extract.py):
    {
        "operation": "extract_pages",
        "s3_path": "s3://bucket-name/path/to/file.pdf",
        "pages": [3, 7],
        "output_bucket": "bucket-name",
        "request_id": "unique-id"
    }
    → {"success": true, "output_bucket": ..., "pages": {"3": "<key>", "7": "<key>"}}

    Graphics modes:
    - "none": Extract text/markdown only, no graphics (default)
    - "full": Extract text/markdown + graphics
    - "graphics_only": Extract only graphics, skip text/markdown/bboxes
    """
    try:
        if "body" in event:
            body = json.loads(event["body"])
        else:
            body = event

        s3_path = body.get("s3_path")
        graphics_mode = body.get("graphics_mode", "none")
        output_bucket = body.get("output_bucket")
        request_id = body.get("request_id")
        # Validated in quality_check.parse_word_ceiling (non-negative int;
        # bool/float/negative/inf/junk fall back to the env default with a
        # warning rather than raising or silently disabling the guard).
        max_words = body.get("max_words")
        logger.info(
            "Received s3_path: %s, graphics_mode: %s, output_bucket: %s",
            s3_path, graphics_mode, output_bucket,
        )

        if not s3_path:
            return {
                "statusCode": 400,
                "body": json.dumps({
                    "error": "Missing s3_path parameter",
                    "expected_format": "s3://bucket-name/path/to/file.pdf",
                }),
            }

        if graphics_mode not in ["none", "full", "graphics_only"]:
            return {
                "statusCode": 400,
                "body": json.dumps({
                    "error": "Invalid graphics_mode parameter",
                    "valid_values": ["none", "full", "graphics_only"],
                }),
            }

        if not s3_path.startswith("s3://"):
            return {
                "statusCode": 400,
                "body": json.dumps({
                    "error": "Invalid S3 path format",
                    "expected_format": "s3://bucket-name/path/to/file.pdf",
                }),
            }

        path_parts = s3_path[5:].split("/", 1)
        if len(path_parts) != 2:
            return {
                "statusCode": 400,
                "body": json.dumps({
                    "error": "Invalid S3 path format",
                    "expected_format": "s3://bucket-name/path/to/file.pdf",
                }),
            }

        bucket, key = path_parts

        # On-demand OCR: the pages asked for, each as a PDF of its own in the output bucket.
        if body.get("operation") == "extract_pages":
            if not output_bucket or not request_id:
                return {
                    "statusCode": 400,
                    "body": json.dumps({"error": "extract_pages needs output_bucket and request_id"}),
                }
            try:
                # Stop cutting 45 s before the Lambda's own timeout: in-flight uploads finish and
                # the pages done are handed back (the rest go by link).
                remaining_ms = context.get_remaining_time_in_millis() if context and hasattr(context, "get_remaining_time_in_millis") else None
                deadline = time.monotonic() + remaining_ms / 1000 - 45 if remaining_ms else None
                result = extract_pages_from_s3(
                    s3_client, bucket, key, body.get("pages"), output_bucket, request_id, deadline
                )
            except PageExtractError as e:
                return {"statusCode": 400, "body": json.dumps({"success": False, "error": str(e), "error_type": e.error_type})}
            return {
                "statusCode": 200 if result.get("success") else 422,
                "headers": {"Content-Type": "application/json"},
                "body": json.dumps(result),
            }

        result = process_pdf_from_s3(bucket, key, graphics_mode, output_bucket, request_id, max_words)

        status_code = 200 if result.get("success") else 500
        return {
            "statusCode": status_code,
            "headers": {
                "Content-Type": "application/json",
                "Access-Control-Allow-Origin": "*",
            },
            "body": json.dumps(result),
        }

    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        return {
            "statusCode": 500,
            "body": json.dumps({
                "success": False,
                "error": f"{str(e)} | traceback: {tb[-500:]}",
                "error_type": type(e).__name__,
            }),
        }
