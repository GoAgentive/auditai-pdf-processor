# PDF Processor Lambda

This Lambda function processes PDF documents from S3 using PyMuPDF and returns both markdown-formatted text and word-level bounding boxes.

## Features

- Downloads PDF documents from S3
- Extracts text in markdown format
- Provides word-level bounding boxes with normalized coordinates
- Handles memory-efficient processing for large documents
- Returns structured JSON response

## API Usage

### Request Format

```json
{
  "s3_path": "s3://bucket-name/path/to/document.pdf"
}
```

### Response Format

```json
{
  "success": true,
  "document_info": {
    "page_count": 5,
    "file_size": 245760,
    "title": "Document Title",
    "author": "Author Name",
    "subject": "Subject",
    "creator": "PDF Creator"
  },
  "markdown_text": "## Page 1\n\nDocument content here...",
  "word_bounding_boxes": [
    {
      "page": 1,
      "text": "Document",
      "bbox": {
        "x0": 0.1,
        "y0": 0.2,
        "x1": 0.25,
        "y1": 0.23
      },
      "absolute_bbox": {
        "x0": 72.0,
        "y0": 144.0,
        "x1": 180.0,
        "y1": 165.6
      },
      "page_dimensions": {
        "width": 720.0,
        "height": 720.0
      },
      "block_no": 0,
      "line_no": 0,
      "word_no": 0
    }
  ],
  "word_count": 1234
}
```

### Per-page OCR flags

The function always returns the text it extracted. It does not fail a file
because some pages look scanned. Instead it flags those pages so the caller
can OCR only those pages, when it needs their text:

```json
{
  "success": true,
  "pages_needing_ocr": [{"page": 3, "reason": "scanned_image"}],
  "structured_data": [
    {"page_number": 1, "needs_ocr": false, "ocr_reason": null, "text": "...", "metadata": {"page_number": 1}},
    {"page_number": 3, "needs_ocr": true, "ocr_reason": "scanned_image", "text": "", "metadata": {"page_number": 3}}
  ]
}
```

Pages are 1-based, and every page has a `structured_data` entry. Each `reason` is one of:

- `scanned_image`: a page with fewer than 75 words that is covered by a large raster image with printed marks the words don't account for. Ink is judged against the image's own paper, so scans on grey or off-white paper, photographed pages and uneven lighting count. On pages with 75 or more words, check up to two inset images covering 10% to under 50% of the page for at least four lines of unaccounted print. Skip this extra check above eight million total image pixels per page.
- `no_text_layer`: a page with no words that has printed-looking ink, such as text drawn as vector outlines, or a smaller pasted image with two or more lines of text.
- `sparse_text`: the same as `no_text_layer`, but the page has a few words.
- `garbled_text`: the page's text is corrupted, for example binary "words", encoding failures or fragmented text.
- `markdown_dropped_text`: the markdown kept less than 75% of the page's words. The page returns plain `get_text` text instead of its markdown.

Blank pages and short digital pages, such as a cover or a signature page, are
not flagged. In S3 output mode, `manifest.json` and the response carry
`pages_needing_ocr`, and each `page_N.json` carries the per-page fields in its
`structured_data`.

The function returns `success: false` only for:

- `error_code: "TOO_MANY_WORDS"` (`error_type: "QualityCheckFailed"`)
- a PDF that needs a user password (`error_type: "EncryptedPdf"`; the message says "password protected")
- a PDF that can't be opened or has no pages
- unexpected exceptions

## Testing

Run the tests in a container with the pinned dependencies:

```bash
docker run --rm -v "$PWD":/w -w /w python:3.12 sh -c \
  "pip install -q -r requirements.txt pytest && python -m pytest -q tests"
```

## Building and Deployment

### Local Development

1. Install dependencies:
```bash
pip install -r requirements.txt
```

2. Test locally:
```bash
python test_lambda.py
```

### Building for AWS Lambda

1. Build the deployment package:
```bash
./build.sh
```

2. Deploy using Pulumi:
```bash
pulumi up
```

### Using Docker (Alternative)

1. Build the Docker image:
```bash
docker build -t pdf-processor .
```

2. Test with Docker:
```bash
docker run -p 9000:8080 pdf-processor
```

## Configuration

The Lambda function is configured through Pulumi with the following settings:

- **Runtime**: Python 3.11
- **Memory**: 1024 MB
- **Timeout**: 300 seconds (5 minutes)
- **Permissions**: S3 read access, CloudWatch Logs

## Error Handling

The function handles various error conditions:

- Invalid S3 paths
- Missing S3 objects
- Corrupted PDF files
- Memory limitations
- Processing timeouts

## Bounding Box Coordinates

The function returns both normalized (0-1) and absolute pixel coordinates:

- **Normalized coordinates**: `bbox` field with values between 0 and 1
- **Absolute coordinates**: `absolute_bbox` field with pixel values
- **Page dimensions**: Original page width and height in pixels

## Performance Considerations

- Large PDFs are processed page by page to manage memory
- PyMuPDF is efficient for text extraction
- Consider using streaming for very large documents
- Monitor Lambda memory usage and adjust as needed

## Integration with Elixir Router

The Lambda is integrated with the Elixir application via the `PDFProcessorController`:

```elixir
# Route definition
post "/pdf/process", PDFProcessorController, :process_pdf
```

## Testing

Regression suite (runs the same extraction + quality-gate code paths the Lambda uses):

```bash
pip install -r requirements.txt pytest
pytest tests/
```

Local end-to-end harness — process any PDF through the Lambda's extraction logic
and print the resulting markdown (no AWS needed):

```bash
python scripts/test_pdf_processor.py path/to/document.pdf
```

Legacy S3-based smoke script (needs real AWS credentials + an S3 path):

```bash
python test_lambda.py
```

## Bumping PyMuPDF / pymupdf4llm

The two pins must version-match and exist in **three places**: `requirements.txt`,
`build-layer.sh`, and `build-layer-no-docker.sh`.

pymupdf4llm has a history of silently *losing* text rather than failing loudly
(0.0.18–0.2.9 dropped whole header blocks on Chrome/Skia-generated PDFs; 1.28.0
drops table cells including dollar amounts). Never bump on changelog trust alone —
verify with the token-coverage sweep:

```bash
# one venv per candidate version
python -m venv /tmp/bump-check && /tmp/bump-check/bin/pip install -r requirements.txt pytest
/tmp/bump-check/bin/pytest tests/                                  # all cases must pass, including table cells and citation geometry
/tmp/bump-check/bin/python scripts/compare_extraction_versions.py  # must print OK per file
# optionally sweep a broader corpus:
/tmp/bump-check/bin/python scripts/compare_extraction_versions.py path/to/more/*.pdf
```

`compare_extraction_versions.py` diffs raw PyMuPDF text (ground truth) against the
pymupdf4llm markdown the Lambda ships and exits non-zero if any token was lost.
Ligature collapse (e.g. "Office" → "Offce" in table cells) is reported separately
and tolerated — it is cosmetic and present in all 1.27.x/1.28.x releases.
## In-cluster HTTP service (Kubernetes / AKS)

The same code also runs as a long-lived HTTP service (`server.py`, image `Dockerfile.server`) for
clusters without Lambda. Azure Functions can't stand in: HTTP responses there are capped at 230 s and
Flex Consumption tops out at 4 GB, while this processor needs up to 300 s and 10 GB.

- `POST /invoke` takes the Lambda event, with `input_url` (a presigned GET URL the app minted) in
  place of `s3_path`, and answers with the Lambda result's status code and JSON body.
- `GET /healthz` for readiness.
- One document per process at a time (extraction already uses every core); scale with replicas.
- Manifest-mode page writes (`output_bucket`, documents over 20 pages) go to the store named by
  `STORAGE_PROVIDER`: `s3` (boto3, default) or `azure_blob` (Blob REST with the pod's Workload
  Identity; `AZURE_STORAGE_ACCOUNT`, optional `AZURE_STORAGE_BLOB_ENDPOINT`). The manifest key is then
  `azblob://<container>/<key>`.

```bash
docker build -f Dockerfile.server -t pdf-processor-server .
docker run --rm -p 8080:8080 pdf-processor-server
python -m pytest tests/test_server.py
```
