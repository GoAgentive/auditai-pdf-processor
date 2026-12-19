"""Per-page OCR checks using fast word extraction (no pymupdf4llm dependency).

The only whole-file refusals left are the word ceiling (TOO_MANY_WORDS) and
a document with no pages. Every other content verdict is made page by page
and returned as a flag: the Lambda always returns the text it extracted, and
the app runs OCR on the flagged pages only when something needs their text.

This is the single source of truth for OCR quality checks — the Elixir-side
quality checks (ocr_quality_check.ex) defer to the Lambda for all content
quality decisions.
"""

import logging
import math
import os
import re
from typing import Dict, Any, List, Tuple

import fitz

logger = logging.getLogger(__name__)

# A page with fewer embedded words than this is "sparse": it is inspected
# for visible content (a scan, outlined text) its text layer does not cover.
MIN_WORDS_PER_PAGE = 75
MAX_WORD_LENGTH = 200  # Detect binary/corrupted content

# Per-page OCR reasons (the `ocr_reason` / `pages_needing_ocr[].reason` values).
OCR_REASON_SCANNED_IMAGE = "scanned_image"
OCR_REASON_NO_TEXT_LAYER = "no_text_layer"
OCR_REASON_SPARSE_TEXT = "sparse_text"
OCR_REASON_GARBLED_TEXT = "garbled_text"
OCR_REASON_MARKDOWN_DROPPED_TEXT = "markdown_dropped_text"

# Unread-ink check for sparse pages the raster check does not settle: render
# the page (longest side this many pixels), blank out the embedded words,
# keep only the ink inside raster images and filled glyph-like vector paths
# (stroked lines, rectangle-like fills, thin rules and fills taller than a
# headline glyph are dropped: table rules, empty forms, shaded rows, rounded
# panels and seals are digital layout, not unread text), then
# count pairs of adjoining rows that each hold 6+ separate ink runs — the
# signature of printed lines. A full scan or outlined (vector) page scores
# ~90-100; a half-page pasted scan ~25; a drawn or pasted signature, a logo,
# a chart, a border, a solid cover, a ruled schedule or an empty ruled grid
# 0-11. Measured on synthetic pages (tests/test_page_flags.py).
UNREAD_INK_RENDER_SIDE = 512
MIN_UNREAD_TEXT_ROW_PAIRS = 20
# A filled path only counts as possible outlined text when its box is at
# most this tall: outlined glyphs measure 6pt (8pt text) to 36pt (48pt
# headline); panels, seals and chart shapes are taller.
MAX_GLYPH_PATH_HEIGHT = 40
# A straight-edged filled path covering at least this share of its box is
# a rectangle-like shape (shading, rule, panel), not a glyph.
RECT_LIKE_FILL_RATIO = 0.85
# A filled path taller than a glyph can still be outlined text when it is a
# compound path of many glyph subpaths (a paragraph drawn as one path).
MIN_COMPOUND_GLYPH_SUBPATHS = 10
# Rendering decodes every source image at full resolution; past this many
# source pixels, don't render — treat the page as needing OCR.
MAX_RENDER_SOURCE_PIXELS = 20_000_000

# Per-file word ceiling, mirrored from the app's OCR_MAX_WORDS_PER_FILE. A
# document above it is refused HERE, in the cheap word pass, before the
# parallel markdown extraction and bounding-box pass — a multi-million-word PDF would
# otherwise run the function into its timeout and produce a response far
# beyond the 6 MB payload limit. The app records the verdict as the terminal
# TOO_LARGE status (downloadable, not searchable). 0 disables the check.
DEFAULT_MAX_TOTAL_WORDS = 500000
TOO_MANY_WORDS_ERROR_CODE = "TOO_MANY_WORDS"

# The plain-text preflight tokenises with `\S+`, which splits differently
# from PyMuPDF's word extraction on some Unicode whitespace. It is therefore
# only allowed to refuse a page outright when its estimate is far past the
# remaining budget; anything closer falls through to the authoritative
# `get_text("words")` count so a document near the ceiling is never refused
# on an approximation.
PREFLIGHT_SAFETY_FACTOR = 4


def parse_word_ceiling(value, default: int) -> int:
    """Non-negative integer ceiling from an env/event value; anything else
    (None, bool, float, negative, non-numeric, inf) falls back to `default`
    with a warning instead of raising or silently disabling the guard."""
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError, OverflowError):
        logger.warning("Ignoring invalid word ceiling %r; using %d", value, default)
        return default
    if parsed < 0:
        logger.warning("Ignoring negative word ceiling %r; using %d", value, default)
        return default
    return parsed


MAX_TOTAL_WORDS = parse_word_ceiling(os.environ.get("OCR_MAX_WORDS_PER_FILE"), DEFAULT_MAX_TOTAL_WORDS)
MIN_CONTENT_LENGTH = 50  # Minimum page text length for the gibberish checks
# A page's markdown must retain at least this fraction of its embedded words.
# pymupdf4llm legitimately reduces word count by ~10-20% (formatting,
# deduplication), but anything below this threshold indicates dropped
# text content which is unacceptable for audit evidence: the page returns
# its plain `get_text` text instead and is flagged.
MIN_MARKDOWN_WORD_RATIO = 0.75
# Below this many embedded words the ratio is too noisy to judge; such a
# page is only flagged when its markdown kept none of them.
MIN_MARKDOWN_JUDGED_WORDS = 10
# Fraction of a page's characters that must belong to 21+ char runs of a
# single repeated letter/digit for the page to be flagged as gibberish.
# Punctuation runs (ToC leader dots, "====" banners, "____" signature lines)
# are ignored: on a single page they can dominate legitimately.
MAX_REPEATED_CHAR_RATIO = 0.3

_ALNUM_RE = re.compile(r"[^\W_]")
_MARKDOWN_TOKEN_SPLIT_RE = re.compile(r"[\s|]+")


_TOKEN_RE = re.compile(r"\S+")


def _too_many_words_stats(total_words: int, page_count: int, pages_scanned: int, limit: int) -> Dict[str, Any]:
    return {
        "word_count": total_words,
        "page_count": page_count,
        "words_per_page": round(total_words / pages_scanned, 1),
        "pages_scanned": pages_scanned,
        "error_code": TOO_MANY_WORDS_ERROR_CODE,
        "word_limit": limit,
        "failure_reason": (
            f"Too many words ({total_words:,} counted on the first {pages_scanned} "
            f"of {page_count} pages, limit {limit:,})"
        ),
    }


# In an ink mask (see _ink_mask) ink is 0 and paper 255; a run of ink bytes
# is one stroke crossing a row.
_INK_RUN = re.compile(rb"[\x00-\xdf]+")

# Paper is judged against each tile's own background, not an absolute white,
# so scans on grey or off-white paper, photographed pages and lighting
# gradients read like scans on white paper. The background of a tile is a
# high percentile of its pixels (print leaves most of a tile as paper);
# ink is a pixel at least INK_CONTRAST levels darker than that, and never
# lighter than 223 (on white paper this is exactly the old absolute cut-off).
# Both rendering checks also still apply the old absolute test (paper >= 224,
# ink <= 223, words blanked white) and flag when either test does, so no
# page the absolute test flagged goes unflagged (faint anti-aliased strokes
# on off-white paper can sit under INK_CONTRAST from their tile's paper).
INK_TILE = 32
PAPER_PERCENTILE = 0.9
INK_CONTRAST = 16
_INK_TABLES = [
    bytes(0 if value <= min(0xDF, background - INK_CONTRAST) else 255 for value in range(256))
    for background in range(256)
]

# Raster images that the whole-page ink count misses (a few lines of a
# pasted table, a scan shrunk to a quarter page)
# are rendered again on their own at up to this scale (216 dpi), never
# beyond the image's own resolution, and flagged when they hold
# MIN_IMAGE_TEXT_LINES separate lines of printed-looking ink. A narrow
# single line needs more distinct strokes to rule out barcodes and logos.
# A photo is mostly ink against its own paper (MAX_INK_SHARE). Grid rules
# separate its lines rather than join them.
IMAGE_REGION_RENDER_SCALE = 3.0
MAX_IMAGE_REGION_RENDER_PIXELS = 1_000_000
MIN_IMAGE_REGION_AREA = 1_500  # pt²: about 1.5 x 1 inch; smaller is an icon
# The per-image pass decodes each image again. When a page's candidate
# images hold more source pixels than this together, they are not rendered
# again and the page is flagged instead, as MAX_RENDER_SOURCE_PIXELS does
# for the first pass.
MAX_IMAGE_REGION_SOURCE_PIXELS = 8_000_000
MIN_IMAGE_TEXT_LINES = 2
# Printed pages are mostly paper. A raster region with more ink than this
# against its own paper is a photo, a solid panel or a pattern, not print.
MAX_INK_SHARE = 0.3
MIN_TEXT_LINE_ROWS = 2


def _ink_mask(pix: fitz.Pixmap) -> fitz.Pixmap:
    """Binary copy of a grey pixmap: 0 where a pixel is ink against its own
    tile's paper, 255 elsewhere. Keeps the pixmap's origin."""
    width, height, stride = pix.width, pix.height, pix.stride
    samples = pix.samples
    columns = range(0, width, INK_TILE)
    tables = []
    for top in range(0, height, INK_TILE):
        row_tables = []
        for left in columns:
            right = min(left + INK_TILE, width)
            values = bytearray()
            for y in range(top, min(top + INK_TILE, height), 2):
                values += samples[y * stride + left:y * stride + right:2]
            values = sorted(values)
            row_tables.append(_INK_TABLES[values[int(len(values) * PAPER_PERCENTILE)]])
        tables.append(row_tables)
    out = bytearray(width * height)
    for y in range(height):
        row_tables = tables[y // INK_TILE]
        source, target = y * stride, y * width
        for index, left in enumerate(columns):
            right = min(left + INK_TILE, width)
            out[target + left:target + right] = samples[source + left:source + right].translate(row_tables[index])
    mask = fitz.Pixmap(fitz.csGRAY, width, height, bytes(out), False)
    mask.set_origin(pix.x, pix.y)
    return mask


def _blank_words(pix: fitz.Pixmap, page: fitz.Page, matrix: fitz.Matrix, white: bool = False) -> None:
    """Paint each embedded word's box with the paper around it (or white),
    so the words neither count as ink nor leave white holes in grey paper."""
    rotation = page.rotation_matrix
    for word in page.get_text("words"):
        box = fitz.Rect(word[:4]) * rotation * matrix
        mask = (box + (-1, -1, 1, 1)).irect & pix.irect
        if not mask.is_empty:
            pix.set_rect(mask, (255 if white else _surrounding_paper(pix, mask),))


def _has_adjoining_ink_rows(pix: fitz.Pixmap) -> bool:
    rows = _rows_with_ink_runs(pix)
    return any(above and below for above, below in zip(rows, rows[1:]))


def _count_adjoining_ink_rows(pix: fitz.Pixmap) -> int:
    rows = _rows_with_ink_runs(pix)
    return sum(1 for above, below in zip(rows, rows[1:]) if above and below)


def _surrounding_paper(pix: fitz.Pixmap, box: fitz.IRect) -> int:
    """The brightest of a few pixels just outside `box` (255 if none)."""
    xs = (box.x0 - 2, (box.x0 + box.x1) // 2, box.x1 + 1)
    ys = (box.y0 - 2, (box.y0 + box.y1) // 2, box.y1 + 1)
    level = -1
    for x in xs:
        for y in ys:
            if x == xs[1] and y == ys[1]:
                continue
            if pix.x <= x < pix.x + pix.width and pix.y <= y < pix.y + pix.height:
                level = max(level, pix.pixel(x - pix.x, y - pix.y)[0])
    return 255 if level < 0 else level


def _rows_with_ink_runs(mask: fitz.Pixmap, *, skip_repeats: bool = False) -> List[bool]:
    """Per row: does it cross 6+ separate ink runs (a line of print does)."""
    samples, stride, width = mask.samples, mask.stride, mask.width
    rows = []
    previous = None
    for y in range(mask.height):
        row = samples[y * stride:y * stride + width]
        # A ruled grid repeats the same vertical strokes between horizontal rules.
        rows.append((not skip_repeats or row != previous) and len(_INK_RUN.findall(row)) >= 6)
        previous = row
    return rows


def _has_unread_raster(page: fitz.Page) -> bool:
    """Check sparse pages for substantial visible image content outside their text layer."""
    # Image and word boxes use unrotated page coordinates. Rendering clips in
    # display coordinates, including on a cropped or quarter-turned page.
    rotation = page.rotation_matrix
    images = page.get_image_info()
    boxes = [fitz.Rect(image["bbox"]) * rotation & page.rect for image in images]
    region = fitz.Rect()
    for box in boxes:
        region |= box
    half_page = page.rect.get_area() / 2
    # Scanners may encode one sheet as adjoining image strips.
    if region.is_empty or region.get_area() < half_page or sum(box.get_area() for box in boxes) < half_page:
        return False

    # Rendering even a thumbnail can decode overlapping source images at full
    # resolution. Hand unusually large candidates to the existing OCR provider.
    pixels = sum(image["width"] * image["height"] for image, box in zip(images, boxes)
                 if box.intersects(region))
    if pixels > MAX_RENDER_SOURCE_PIXELS:
        return True

    scale = min(1, 384 / max(region.width, region.height))
    matrix = fitz.Matrix(scale, scale)
    sample = page.get_pixmap(matrix=matrix, clip=region, colorspace=fitz.csGRAY, alpha=False, annots=False)

    # Printed forms have short runs of ink separated by paper. A solid
    # background, a blank raster or a border by itself is poor evidence for OCR.
    # The absolute test: light paper (>= 224) and ink <= 223 on it.
    absolute = fitz.Pixmap(sample, 0)  # a copy without alpha
    _blank_words(absolute, page, matrix, white=True)
    samples = absolute.samples
    if sum(pixel >= 224 for pixel in samples) >= len(samples) * 0.7 and _has_adjoining_ink_rows(absolute):
        return True

    # The relative test: ink against the paper around it.
    _blank_words(sample, page, matrix)
    mask = _ink_mask(sample)
    if _ink_share(mask, mask.irect) > MAX_INK_SHARE:
        return False
    return _has_adjoining_ink_rows(mask)


def run_early_quality_check(pdf_path: str, max_words: int | None = None) -> Tuple[bool, Dict[str, Any]]:
    """
    Fast per-page check using only word extraction (no pymupdf4llm).

    Refuses the whole file (passed=False) only when:
    1. The word ceiling is crossed (`error_code` TOO_MANY_WORDS), or
    2. The document has no pages.

    Otherwise passes and flags individual pages in `stats["page_flags"]`
    ({1-based page number: reason}). Reasons, in order of precedence:
    - scanned_image: a dense page with a substantial pasted scan, or a sparse page whose visible raster (incl. adjoining
      strips) carries printed marks outside the word boxes (#14's check).
    - garbled_text: long binary "words", repeated-letter runs, excessive
      special characters, encoding corruption or fragmented text.
    - no_text_layer / sparse_text: a sparse page (none / few embedded words)
      with substantial printed-looking ink its words don't cover (outlined
      text, a smaller pasted scan, or a strip of printed text).
    Ink is judged against the paper around it (see _ink_mask), so grey or
    off-white paper and uneven lighting don't hide a scan.
    Blank pages and short digital pages (cover, signature) are not flagged.

    Returns:
        (passed, stats) where stats contains word_count, page_count,
        words_per_page, page_flags, and failure_reason / error_code (if failed).
    """
    # The app passes its own OCR_MAX_WORDS_PER_FILE with every invocation so the
    # two sides can never disagree; the env default only covers direct calls.
    limit = MAX_TOTAL_WORDS if max_words is None else parse_word_ceiling(max_words, MAX_TOTAL_WORDS)

    doc = fitz.open(pdf_path)
    try:
        page_count = len(doc)
        total_words = 0
        sparse_pages = []
        dense_pages = []
        garbled_pages = set()

        for i in range(page_count):
            page = doc[i]

            # Cheap pre-flight for a hostile single page: `get_text("words")`
            # materialises one tuple per word, so a page carrying millions of
            # words can exhaust the function's memory before the ceiling is
            # ever consulted. Estimate the page's word count from its plain
            # text with a non-allocating token scan first; if that alone would
            # cross the ceiling, refuse without building the word tuples.
            if limit > 0:
                remaining = max(limit - total_words, 0)
                # Refuse from the estimate only when it is unambiguously over:
                # the estimate may over-count relative to PyMuPDF's words.
                hard_stop = remaining * PREFLIGHT_SAFETY_FACTOR + PREFLIGHT_SAFETY_FACTOR
                approx = 0
                for _ in _TOKEN_RE.finditer(page.get_text("text")):
                    approx += 1
                    if approx > hard_stop:
                        return False, _too_many_words_stats(
                            total_words + approx, page_count, i + 1, limit
                        )

            words = page.get_text("words")
            word_count = len(words)
            total_words += word_count

            # Bail as soon as the running total crosses the ceiling: no more
            # pages are read and no page is rendered.
            if limit > 0 and total_words > limit:
                return False, _too_many_words_stats(total_words, page_count, i + 1, limit)

            if word_count < MIN_WORDS_PER_PAGE:
                sparse_pages.append(i)
            else:
                dense_pages.append(i)

            if _is_garbled([str(w[4]) for w in words]):
                garbled_pages.add(i)

        stats = {
            "word_count": total_words,
            "page_count": page_count,
            "words_per_page": round(total_words / page_count, 1) if page_count else 0,
        }

        if page_count == 0:
            stats["failure_reason"] = "No pages found"
            return False, stats

        # Rendering checks run only after the whole-file word ceiling passed,
        # so a TOO_MANY_WORDS verdict never pays for them.
        page_flags: Dict[int, str] = {}
        for index in sparse_pages:
            page = doc[index]
            try:
                if _has_unread_raster(page):
                    page_flags[index + 1] = OCR_REASON_SCANNED_IMAGE
                    continue
            except (RuntimeError, ValueError) as exc:
                logger.warning("Could not inspect raster content on page %d: %s", index + 1, exc)
                page_flags[index + 1] = OCR_REASON_SCANNED_IMAGE
                continue
            if index in garbled_pages:
                continue  # flagged below
            try:
                unread_ink = _has_unread_text_ink(page)
            except (RuntimeError, ValueError) as exc:
                logger.warning("Could not inspect ink on page %d: %s", index + 1, exc)
                unread_ink = True
            if unread_ink:
                has_words = bool(page.get_text("words"))
                page_flags[index + 1] = OCR_REASON_SPARSE_TEXT if has_words else OCR_REASON_NO_TEXT_LAYER

        for index in dense_pages:
            if index in garbled_pages:
                continue
            try:
                if _has_pasted_scan(doc[index]):
                    page_flags[index + 1] = OCR_REASON_SCANNED_IMAGE
            except (RuntimeError, ValueError) as exc:
                logger.warning("Could not inspect pasted images on page %d: %s", index + 1, exc)
                page_flags[index + 1] = OCR_REASON_SCANNED_IMAGE

        for index in garbled_pages:
            page_flags.setdefault(index + 1, OCR_REASON_GARBLED_TEXT)

        stats["sparse_pages"] = len(sparse_pages)
        stats["page_flags"] = dict(sorted(page_flags.items()))
        return True, stats

    finally:
        doc.close()


def _has_unread_text_ink(page: fitz.Page) -> bool:
    """Check a sparse page for printed-looking ink outside its embedded words.

    Catches what the raster check leaves: text drawn as vector outlines, and
    scans pasted smaller than half the page (the smallest ones through
    _image_has_text_lines). Blank pages, solid covers, borders, logos,
    charts, photos, signatures and ruled tables/forms score far below the
    threshold.
    """
    images = page.get_image_info()
    if sum(image["width"] * image["height"] for image in images) > MAX_RENDER_SOURCE_PIXELS:
        return True
    rotation = page.rotation_matrix
    scale = min(1, UNREAD_INK_RENDER_SIDE / max(page.rect.width, page.rect.height))
    matrix = fitz.Matrix(scale, scale)
    rendered = page.get_pixmap(matrix=matrix, colorspace=fitz.csGRAY, alpha=False, annots=False)
    absolute = fitz.Pixmap(rendered, 0)  # copy; the absolute test: words white, ink <= 223
    _blank_words(absolute, page, matrix, white=True)
    _blank_words(rendered, page, matrix)
    mask = _ink_mask(rendered)  # the relative test: ink against its paper

    # Keep only ink that can be unread text: raster images (for the relative
    # test, only those that are mostly paper, not photos), and filled vector
    # paths that are not just rectangles or thin rules (outlined glyphs).
    # Everything else (stroked rules, cell borders, form boxes, shading)
    # stays white.
    absolute_sample = fitz.Pixmap(fitz.csGRAY, rendered.irect, False)
    absolute_sample.clear_with(255)
    sample = fitz.Pixmap(fitz.csGRAY, rendered.irect, False)
    sample.clear_with(255)
    for image in images:
        box = ((fitz.Rect(image["bbox"]) * rotation * matrix) + (-1, -1, 1, 1)).irect & rendered.irect
        if not box.is_empty:
            absolute_sample.copy(absolute, box)
            if _ink_share(mask, box) <= MAX_INK_SHARE:
                sample.copy(mask, box)
    for path in page.get_drawings():
        for region in _glyph_regions(path):
            box = ((region * rotation * matrix) + (-1, -1, 1, 1)).irect & rendered.irect
            if not box.is_empty:
                absolute_sample.copy(absolute, box)
                sample.copy(mask, box)

    if _count_adjoining_ink_rows(absolute_sample) >= MIN_UNREAD_TEXT_ROW_PAIRS:
        return True
    if _count_adjoining_ink_rows(sample) >= MIN_UNREAD_TEXT_ROW_PAIRS:
        return True
    return _image_has_text_lines(page, images, scale)


def _has_pasted_scan(page: fitz.Page) -> bool:
    """Dense pages skip _has_unread_raster, so inspect large images here too."""
    images = page.get_image_info()  # includes inline images
    if not images:
        return False

    # A pasted adjustment can be only a few printed lines, even on a
    # dense page. Cap the relative threshold at two square inches so
    # that a larger sheet does not hide the very same legible schedule.
    min_area = min(page.rect.get_area() / 10, 2 * 72 * 72)
    rotation = page.rotation_matrix
    candidates = [
        image for image in images
        if min_area <= (fitz.Rect(image["bbox"]) * rotation & page.rect).get_area()
    ]
    if not candidates:
        return False
    # A single dense scan (e.g. a 300 dpi A4 sheet) only needs one pass.
    # Even a clipped render can decode overlapping images in full.
    budget = MAX_RENDER_SOURCE_PIXELS if len(candidates) == 1 else MAX_IMAGE_REGION_SOURCE_PIXELS
    if sum(i["width"] * i["height"] for i in images) > budget:
        return True
    # Bound extra renders per dense page and require stronger evidence than
    # on sparse pages. Existing word boxes are masked before counting lines.
    candidates.sort(key=lambda i: fitz.Rect(i["bbox"]).get_area(), reverse=True)
    return _image_has_text_lines(page, candidates[:2], 0.0, dense=True)


def _image_has_text_lines(page: fitz.Page, images: list, page_scale: float, *, dense: bool = False) -> bool:
    """Mask native words before looking for additional lines inside each image.
    Only sparse pages have already had their large images checked.
    """
    rotation = page.rotation_matrix
    half_page = page.rect.get_area() / 2
    candidates = []
    for image in images:
        box = fitz.Rect(image["bbox"]) * rotation & page.rect
        if not box.is_empty and box.get_area() >= MIN_IMAGE_REGION_AREA and (dense or box.get_area() < half_page):
            candidates.append((box, image["width"] * image["height"]))
    # Dense pages already passed a budget check including overlapping images.
    if not dense and sum(source_pixels for _, source_pixels in candidates) > MAX_IMAGE_REGION_SOURCE_PIXELS:
        return True

    for box, source_pixels in candidates:
        area = box.get_area()
        native = math.sqrt(source_pixels / area)
        scale = max(page_scale, min(IMAGE_REGION_RENDER_SCALE, native,
                                    math.sqrt(MAX_IMAGE_REGION_RENDER_PIXELS / area)))
        matrix = fitz.Matrix(scale, scale)
        sample = page.get_pixmap(matrix=matrix, clip=box, colorspace=fitz.csGRAY, alpha=False, annots=False)
        _blank_words(sample, page, matrix)
        mask = _ink_mask(sample)
        if _ink_share(mask, mask.irect) > MAX_INK_SHARE:
            continue
        min_lines = 4 if dense else MIN_IMAGE_TEXT_LINES
        if _count_text_lines(_rows_with_ink_runs(mask, skip_repeats=dense)) >= min_lines:
            return True
        if not dense and box.width >= 3 * box.height and _has_printed_strip(mask):
            return True
    return False


def _has_printed_strip(mask: fitz.Pixmap) -> bool:
    """One pasted line can be the only evidence. Require twice the usual
    stroke count and changing contours across several rows. Repeated bars
    and the few varying endpoints of a signature are weak evidence.
    """
    samples, stride, width = mask.samples, mask.stride, mask.width
    previous = samples[:width]
    hits = 0
    for y in range(1, mask.height):
        row = samples[y * stride:y * stride + width]
        if row != previous and len(_INK_RUN.findall(row)) >= 12:
            if sum(a != b for a, b in zip(previous, row)) >= 12:
                hits += 1
                if hits >= 4:
                    return True
        previous = row
    return False


def _ink_share(mask: fitz.Pixmap, box: fitz.IRect) -> float:
    """Share of the pixels of an ink mask inside `box` that are ink."""
    crop = fitz.Pixmap(fitz.csGRAY, box, False)
    crop.copy(mask, box)
    samples = crop.samples
    return samples.count(0) / len(samples) if samples else 0.0


def _count_text_lines(rows: List[bool]) -> int:
    """Bands of MIN_TEXT_LINE_ROWS+ consecutive rows that each cross 6+ ink
    runs, separated by rows that don't: lines of print."""
    lines = 0
    band = 0
    for has_ink_runs in rows + [False]:
        if has_ink_runs:
            band += 1
            continue
        if band >= MIN_TEXT_LINE_ROWS:
            lines += 1
        band = 0
    return lines


def _glyph_regions(path: dict) -> List[fitz.Rect]:
    """Boxes of a filled vector path that could be outlined text.

    A path up to a headline glyph's height counts whole unless it is a thin
    rule or rectangle-like (cell shading, rules, small panels). A taller
    path counts only as a compound path of glyphs — a paragraph drawn as
    one path: 10+ subpaths, 80%+ of them glyph-height and 30%+ curved —
    and then only its glyph-height subpaths. Rounded background panels,
    circles and seal shapes (one large subpath each) and compound shading
    (straight-edged bands) don't qualify.
    """
    if path.get("fill") is None:
        return []
    rect = path["rect"]
    if rect.height <= MAX_GLYPH_PATH_HEIGHT:
        if min(rect.width, rect.height) <= 2 or _is_rect_like(path["items"], rect):
            return []
        return [rect]

    subpaths = _subpaths(path["items"])
    if len(subpaths) < MIN_COMPOUND_GLYPH_SUBPATHS:
        return []
    boxes = [box for box, _ in subpaths if box.height <= MAX_GLYPH_PATH_HEIGHT]
    curved = sum(1 for _, has_curve in subpaths if has_curve)
    if len(boxes) < 0.8 * len(subpaths) or curved < 0.3 * len(subpaths):
        return []
    return boxes


def _subpaths(items: list) -> List[Tuple[fitz.Rect, bool]]:
    """Split a path's items into subpaths: (bounding box, has curves).

    get_drawings() has no move-to items; a subpath starts wherever an item
    doesn't begin at the previous item's end point. Rects and quads are
    subpaths of their own.
    """
    result = []
    points: list = []
    has_curve = False
    last = None
    for item in items:
        op = item[0]
        if op in ("re", "qu"):
            result.append((fitz.Rect(item[1].rect if op == "qu" else item[1]), False))
            last = None
            continue
        start, end = item[1], item[-1]
        if points and (last is None or abs(start.x - last.x) > 0.01 or abs(start.y - last.y) > 0.01):
            result.append((fitz.Rect(min(p.x for p in points), min(p.y for p in points),
                                     max(p.x for p in points), max(p.y for p in points)), has_curve))
            points, has_curve = [], False
        points.extend(item[1:])
        has_curve = has_curve or op == "c"
        last = end
    if points:
        result.append((fitz.Rect(min(p.x for p in points), min(p.y for p in points),
                                 max(p.x for p in points), max(p.y for p in points)), has_curve))
    return result


def _is_rect_like(items: list, rect: fitz.Rect) -> bool:
    if any(item[0] in ("re", "qu") for item in items):
        return True
    if any(item[0] != "l" for item in items):
        return False  # has curves
    polygon = [items[0][1]] + [item[2] for item in items]
    area = abs(sum(a.x * b.y - b.x * a.y for a, b in zip(polygon, polygon[1:]))) / 2
    box = rect.get_area()
    return box > 0 and area / box >= RECT_LIKE_FILL_RATIO


def _is_garbled(word_texts: List[str]) -> bool:
    """Per-page text-layer corruption: binary words or a gibberish pattern."""
    if any(len(text) > MAX_WORD_LENGTH for text in word_texts):
        return True
    return _check_gibberish(" ".join(word_texts)) is not None


def _count_words(tokens) -> int:
    return sum(1 for token in tokens if _ALNUM_RE.search(token))


def markdown_word_ratio(markdown: str, page_words: List[str]) -> float | None:
    """Fraction of a page's embedded words (tokens with a letter or digit)
    that its markdown kept; None when the page has no such words.

    Markdown tokens are split on whitespace and table pipes so "|Cash|12,450|"
    counts as two words, like the page's own word boxes.
    """
    page_count = _count_words(page_words)
    if page_count == 0:
        return None
    return _count_words(_MARKDOWN_TOKEN_SPLIT_RE.split(markdown)) / page_count


def markdown_dropped_text(markdown: str, page_words: List[str]) -> bool:
    """True when pymupdf4llm dropped a page's text: its markdown kept none of
    the page's words, or (with enough words to judge) under 75% of them.

    Catches the gap where word extraction finds text but the layout engine
    skips it (Type3 fonts, Chrome PDFs with full-page background images, XFA
    forms, text inside vector-graphic clusters such as invoice grid lines).
    """
    ratio = markdown_word_ratio(markdown, page_words)
    if ratio is None:
        return False
    if ratio == 0:
        return True
    return _count_words(page_words) >= MIN_MARKDOWN_JUDGED_WORDS and ratio < MIN_MARKDOWN_WORD_RATIO


def _check_gibberish(text: str) -> str | None:
    """
    Check one page's concatenated word text for gibberish/corruption patterns.

    Returns the reason string if gibberish detected, None if clean.
    """
    if len(text) < MIN_CONTENT_LENGTH:
        return None

    # Repeated letter/digit sequences (e.g. "aaaaaaaaaaaaaaaaaaaaaa") — only
    # when these runs dominate the page. Punctuation runs (ToC leader dots,
    # "====" banners, "____" signature lines) don't count.
    repeat_chars = sum(
        len(m.group(0)) for m in re.finditer(r"([^\W_])\1{20,}", text)
    )
    if repeat_chars / len(text) > MAX_REPEATED_CHAR_RATIO:
        return "Detected repeated character sequences"

    # Excessive special characters (>40% of content)
    if _has_excessive_special_chars(text):
        return "Excessive special characters (>40%)"

    # Encoding corruption
    if _has_encoding_corruption(text):
        return "Detected encoding corruption patterns"

    # Fragmented text
    if _has_fragmented_text(text):
        return "Detected fragmented text patterns"

    # Mixed encoding issues
    if _has_mixed_encoding_issues(text):
        return "Detected mixed encoding issues"

    return None


def _has_excessive_special_chars(text: str) -> bool:
    """Check if >40% of characters are non-standard."""
    if not text:
        return False
    normal_pattern = re.compile(
        r"[a-zA-Z0-9\s.,!?;:()\-'\"/%$€£¥@#&*+=<>\[\]{}|\\~`^]"
    )
    special_count = sum(1 for ch in text if not normal_pattern.match(ch))
    return special_count / len(text) > 0.4


def _has_encoding_corruption(text: str) -> bool:
    """Check for replacement characters and encoding error patterns."""
    if "�" in text:
        return True
    # Long sequences of non-ASCII
    if re.search(r"[^\x00-\x7f]{10,}", text):
        return True
    # Multiple question marks (encoding failures)
    if re.search(r"\?\?\?+", text):
        return True
    return False


def _has_fragmented_text(text: str) -> bool:
    """Check for high ratio of single-char or fragment words."""
    words = text.split()
    if len(words) <= 10:
        return False

    fragment_count = 0
    for word in words:
        wlen = len(word)
        # Single characters excluding common single letters
        if wlen == 1 and word not in ("a", "A", "i", "I"):
            fragment_count += 1
        # Very short words with special characters
        elif wlen <= 3 and re.search(r"[^\w]", word):
            fragment_count += 1

    return fragment_count / len(words) > 0.6


def _has_mixed_encoding_issues(text: str) -> bool:
    """Check for lines with high symbol density."""
    lines = [line for line in text.split("\n") if len(line) >= 5]
    if len(lines) <= 3:
        return False

    problematic = 0
    for line in lines:
        symbol_count = sum(1 for ch in line if re.match(r"[^\w\s]", ch))
        if symbol_count / len(line) > 0.5:
            problematic += 1

    return problematic / len(lines) > 0.4
