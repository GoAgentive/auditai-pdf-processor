"""Per-page OCR flags through the real Lambda entry point.

The Lambda always returns its extracted text (`success: true`) and flags the
pages that need OCR, instead of failing the whole file. Only the word
ceiling (TOO_MANY_WORDS), an unopenable/zero-page file and exceptions fail.

Each test builds its PDF from the Skia delivery-note fixtures and runs
`index.process_pdf_from_s3` with only the S3 client replaced.
"""

import json
import math
import os
import pathlib
import random
import shutil
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

import fitz
import pytest

import index
from extraction import extract_markdown_parallel, extract_words
from quality_check import markdown_dropped_text

FIXTURES = pathlib.Path(__file__).parent / "fixtures"
NOTE = FIXTURES / "skia_delivery_note_2.pdf"
NOTE_1 = FIXTURES / "skia_delivery_note_1.pdf"
REASONS = {"scanned_image", "no_text_layer", "sparse_text", "garbled_text", "markdown_dropped_text"}


class FakeS3:
    """Serves local files for download_file and records put_object bodies."""

    def __init__(self, files):
        self.files = files
        self.objects = {}

    def download_file(self, bucket, key, local_path):
        shutil.copyfile(self.files[key], local_path)

    def put_object(self, Bucket, Key, Body, ContentType=None):
        self.objects[Key] = json.loads(Body)


@pytest.fixture
def run(monkeypatch, tmp_path):
    def _run(pdf_path, **kwargs):
        key = f"uploads/{tmp_path.name}-{pathlib.Path(pdf_path).name}"
        fake = FakeS3({key: str(pdf_path)})
        monkeypatch.setattr(index, "s3_client", fake)
        result = index.process_pdf_from_s3("bucket", key, **kwargs)
        json.dumps(result)  # the handler serialises it
        return result, fake

    return _run


# --- page builders ---------------------------------------------------------

def _note():
    return fitz.open(str(NOTE))


def _new_page(doc):
    with _note() as note:
        return doc.new_page(width=note[0].rect.width, height=note[0].rect.height)


def add_digital(doc, source=NOTE):
    with fitz.open(str(source)) as src:
        doc.insert_pdf(src)


def add_scan(doc, header=None):
    page = _new_page(doc)
    with _note() as note:
        page.insert_image(page.rect, pixmap=note[0].get_pixmap())
    if header:
        page.insert_text((30, 30), header)
    return page


def add_blank(doc):
    return _new_page(doc)


def add_outlined_text(doc):
    """A page whose text is drawn as vector outlines: visible, no text layer."""
    with _note() as note:
        svg = note[0].get_svg_image(text_as_path=True)
    with fitz.open("svg", svg.encode()) as drawing:
        with fitz.open("pdf", drawing.convert_to_pdf()) as outlined:
            doc.insert_pdf(outlined)


def add_half_scan_with_caption(doc):
    """A smaller pasted scan plus a short selectable caption."""
    page = _new_page(doc)
    with _note() as note:
        page.insert_image(fitz.Rect(50, 80, 350, 480), pixmap=note[0].get_pixmap())
    page.insert_text((50, 60), "Attachment B - received invoice")


def add_cover(doc):
    page = _new_page(doc)
    page.draw_rect(fitz.Rect(100, 100, 200, 200), color=(0, 0, 1), fill=(0, 0, 1))
    page.draw_circle((150, 150), 30, color=(1, 1, 1), fill=(1, 1, 1))
    page.insert_text((100, 300), "Annual Report 2025", fontsize=28)
    page.insert_text((100, 340), "Acme Holdings Inc.", fontsize=16)


def add_dark_cover(doc):
    page = _new_page(doc)
    with _note() as note:
        image = note[0].get_pixmap()
    image.clear_with(70)
    page.insert_image(page.rect, pixmap=image)


def add_signature(doc):
    page = _new_page(doc)
    page.insert_text((72, 600), "Signed: ____________________")
    page.insert_text((72, 620), "John Smith, Partner   Date: March 3, 2025")
    for i in range(8):  # a drawn scribble
        page.draw_bezier((140 + i * 12, 590), (146 + i * 12, 570), (150 + i * 12, 600), (152 + i * 12, 585))
    # and a pasted signature image
    sig = fitz.Pixmap(fitz.csGRAY, fitz.IRect(0, 0, 200, 50), False)
    sig.clear_with(255)
    for x in range(10, 190, 7):
        sig.set_rect(fitz.IRect(x, 10 + (x % 20), x + 3, 40 - (x % 13)), (0,))
    page.insert_image(fitz.Rect(300, 560, 500, 600), pixmap=sig)


def add_chart(doc):
    page = _new_page(doc)
    page.insert_text((72, 80), "Revenue by quarter")
    for i, h in enumerate([120, 180, 90, 220]):
        page.draw_rect(fitz.Rect(100 + i * 80, 400 - h, 150 + i * 80, 400), fill=(0.2, 0.4, 0.8))
    page.draw_line((90, 400), (420, 400))


def add_garbled(doc, dense=True):
    """A text layer that decodes to encoding-failure marks ("???")."""
    page = _new_page(doc)
    lines = 12 if dense else 2
    for row in range(lines):
        page.insert_text((40, 60 + row * 18), "Revenue ??? for ??? the year ??? ended ??? Dec ??? total ???")


def add_table(doc):
    """Explicit digital table cells (from #15's 5d038a8 test idea)."""
    page = _new_page(doc)
    for x in (55, 230, 340):
        page.draw_line((x, 100), (x, 175))
    for y in (100, 125, 150, 175):
        page.draw_line((55, y), (340, y))
    for row, (label, amount) in enumerate([("Account", "Amount"), ("Rent", "4,321"), ("Supplies", "6,789")]):
        page.insert_text((60, 117 + 25 * row), label)
        page.insert_text((235, 117 + 25 * row), amount)


def build(tmp_path, name, *builders):
    path = tmp_path / name
    with fitz.open() as doc:
        for builder in builders:
            builder(doc)
        doc.save(str(path))
    return path


def flags(result):
    return {entry["page"]: entry["reason"] for entry in result["pages_needing_ocr"]}


def assert_page_fields_consistent(result):
    pages = result["structured_data"]
    assert [p["page_number"] for p in pages] == list(range(1, result["document_info"]["page_count"] + 1))
    for p in pages:
        assert p["needs_ocr"] == (p["page_number"] in flags(result))
        assert p["ocr_reason"] == flags(result).get(p["page_number"])
    assert set(flags(result).values()) <= REASONS


# --- criterion 1: fully scanned --------------------------------------------

def test_fully_scanned_pdf_returns_success_with_every_non_blank_page_flagged(tmp_path, run):
    pdf = build(tmp_path, "scanned.pdf",
                add_scan, lambda d: add_scan(d, header="Scanned by Office Copier"),
                add_blank, add_outlined_text)
    result, _ = run(pdf)

    assert result["success"] is True, result
    assert "error_type" not in result
    assert flags(result) == {1: "scanned_image", 2: "scanned_image", 4: "no_text_layer"}
    assert_page_fields_consistent(result)
    # Whatever text exists is returned: the copier header on page 2.
    assert "Scanned by Office Copier" in result["structured_data"][1]["text"]
    assert {w["page"] for w in result["word_bounding_boxes"]} == {2}
    assert result["structured_data"][2]["needs_ocr"] is False  # blank


# --- criterion 2: one scanned page in a digital PDF ------------------------

def test_digital_pdf_with_one_scanned_page_flags_exactly_that_page(tmp_path, run):
    digital = build(tmp_path, "digital.pdf", add_digital, lambda d: add_digital(d, NOTE_1), add_table)
    mixed = build(tmp_path, "mixed.pdf", add_digital, lambda d: add_digital(d, NOTE_1), add_scan, add_table)

    result, _ = run(mixed)
    assert result["success"] is True, result
    assert flags(result) == {3: "scanned_image"}
    assert_page_fields_consistent(result)

    # The digital pages carry the same markdown and words as the same pages
    # processed on their own (the master code path: markdown chunk text,
    # get_text("words") boxes).
    alone, _ = run(digital)
    assert flags(alone) == {}
    for mixed_n, alone_n in ((1, 1), (2, 2), (4, 3)):
        assert result["structured_data"][mixed_n - 1]["text"] == alone["structured_data"][alone_n - 1]["text"]
        mixed_words = [{k: v for k, v in w.items() if k != "page"}
                       for w in result["word_bounding_boxes"] if w["page"] == mixed_n]
        alone_words = [{k: v for k, v in w.items() if k != "page"}
                       for w in alone["word_bounding_boxes"] if w["page"] == alone_n]
        assert mixed_words == alone_words
    table = result["structured_data"][3]["text"]
    cells = [[c.strip().strip("*") for c in line.strip("|").split("|")]
             for line in table.splitlines() if line.startswith("|")]
    assert ["Rent", "4,321"] in cells and ["Supplies", "6,789"] in cells


@pytest.mark.parametrize("pdf_path", sorted(FIXTURES.glob("skia_delivery_note_*.pdf")), ids=lambda p: p.name)
def test_regression_fixture_output_is_the_markdown_and_words_of_the_master_path(pdf_path, run):
    result, _ = run(pdf_path)
    assert result["success"] is True
    assert result["pages_needing_ocr"] == []

    with fitz.open(str(pdf_path)) as doc:
        chunks = extract_markdown_parallel(str(pdf_path), len(doc))
        words = [w.to_dict() for w in extract_words(doc)]
    assert [p["text"] for p in result["structured_data"]] == [c["text"].strip() for c in chunks]
    def same_file(metadata):  # file_path is the local download path
        return {k: v for k, v in metadata.items() if k != "file_path"}

    assert [same_file(p["metadata"]) for p in result["structured_data"]] == [same_file(c["metadata"]) for c in chunks]
    assert result["word_bounding_boxes"] == words
    assert result["word_count"] == len(words)


# --- criterion 3: sparse digital pages are not flagged ---------------------

def test_sparse_digital_pages_flag_nothing(tmp_path, run):
    pdf = build(tmp_path, "sparse.pdf",
                add_cover, add_digital, add_blank, add_signature, add_chart, add_dark_cover)
    result, _ = run(pdf)

    assert result["success"] is True, result
    assert flags(result) == {}
    assert_page_fields_consistent(result)
    assert "Annual Report 2025" in result["structured_data"][0]["text"]
    assert "John Smith" in result["structured_data"][3]["text"]


def add_ruled_schedule(doc):
    """A fully digital 6-column fixed-asset schedule: 42 words, ruled cells."""
    page = _new_page(doc)
    cols = [40, 150, 230, 310, 390, 470, 555]
    rows = [r.split() for r in (
        "Asset Cost Additions Disposals Depreciation NBV", "Land 100 0 0 0 100",
        "Building 500 20 0 25 495", "Vehicles 80 10 5 16 69", "Equipment 60 4 2 12 50",
        "Furniture 30 0 0 3 27", "Total 770 34 7 56 741")]
    for x in cols:
        page.draw_line((x, 100), (x, 100 + 24 * len(rows)))
    for r in range(len(rows) + 1):
        page.draw_line((40, 100 + 24 * r), (555, 100 + 24 * r))
    for r, row in enumerate(rows):
        for c, text in enumerate(row):
            page.insert_text((cols[c] + 4, 117 + 24 * r), text, fontsize=9)


def add_empty_ruled_grid(doc):
    """An empty lead-schedule grid of stroked lines with a one-line title."""
    page = _new_page(doc)
    for x in range(40, 560, 40):
        page.draw_line((x, 80), (x, 760))
    for y in range(80, 770, 20):
        page.draw_line((40, y), (560, y))
    page.insert_text((40, 60), "Lead schedule")


def add_thin_rect_grid(doc):
    """The same grid drawn as thin filled rectangles, as some generators do."""
    page = _new_page(doc)
    for x in range(40, 560, 40):
        page.draw_rect(fitz.Rect(x, 80, x + 0.8, 760), color=None, fill=(0, 0, 0))
    for y in range(80, 770, 20):
        page.draw_rect(fitz.Rect(40, y, 560, y + 0.8), color=None, fill=(0, 0, 0))


def add_blank_form(doc):
    """Rows of empty stroked answer boxes and alternate shaded rows."""
    page = _new_page(doc)
    for r in range(25):
        if r % 2:
            page.draw_rect(fitz.Rect(40, 100 + r * 25, 560, 125 + r * 25), color=None, fill=(0.85, 0.85, 0.85))
        for c in range(8):
            page.draw_rect(fitz.Rect(50 + c * 60, 103 + r * 25, 100 + c * 60, 121 + r * 25), color=(0, 0, 0))


SCHEDULE_COLS = [40, 200, 300, 400, 500, 572]


def add_polyline_shaded_schedule(doc):
    """Alternate-row shading drawn as closed filled polylines, not rects."""
    page = _new_page(doc)
    for r in range(14):
        if r % 2:
            y0, y1 = 100 + r * 22, 122 + r * 22
            page.draw_polyline([(40, y0), (572, y0), (572, y1), (40, y1), (40, y0)],
                               color=None, fill=(0.88, 0.88, 0.88), closePath=True)
    for x in SCHEDULE_COLS:
        page.draw_line((x, 100), (x, 408))
    for r in range(15):
        page.draw_line((40, 100 + r * 22), (572, 100 + r * 22))
    for r, label in enumerate(["Cash", "AR", "Inventory", "Prepaids", "PPE", "AP"]):
        page.insert_text((44, 116 + r * 22), label)
        page.insert_text((304, 116 + r * 22), f"{(r + 1) * 1000:,}")


def add_rounded_panel_schedule(doc):
    """A ruled schedule on a rounded-corner filled background panel."""
    page = _new_page(doc)
    page.draw_rect(fitz.Rect(40, 90, 572, 460), color=None, fill=(0.93, 0.95, 1), radius=0.05)
    for x in SCHEDULE_COLS:
        page.draw_line((x, 110), (x, 440))
    for r in range(16):
        page.draw_line((50, 110 + r * 22), (562, 110 + r * 22))
    for r, label in enumerate(["Revenue", "COGS", "Gross", "Opex", "EBIT", "Tax", "Net"]):
        page.insert_text((54, 126 + r * 22), label)
        page.insert_text((304, 126 + r * 22), f"{(r + 1) * 900:,}")


def add_vector_seal(doc):
    """A filled vector seal (circles and 24 alternating wedges) with 7 words."""
    page = _new_page(doc)
    center = fitz.Point(306, 300)
    page.draw_circle(center, 90, color=(0.1, 0.2, 0.5), fill=(0.1, 0.2, 0.5))
    page.draw_circle(center, 80, color=(1, 1, 1), fill=(1, 1, 1), width=0)
    shape = page.new_shape()
    for k in range(24):
        angle = 2 * math.pi * k / 24
        shape.draw_sector(center, fitz.Point(center.x + 75 * math.cos(angle), center.y + 75 * math.sin(angle)), 7.5)
        shape.finish(fill=(0.1, 0.2, 0.5) if k % 2 else (0.8, 0.7, 0.2), color=None)
    shape.commit()
    page.draw_circle(center, 30, color=(0.1, 0.2, 0.5), fill=(0.1, 0.2, 0.5))
    page.insert_text((200, 430), "Approved by the Board of Directors 2025")


def add_compound_shading(doc):
    """Every alternate-row band of a schedule in ONE compound filled path."""
    page = _new_page(doc)
    shape = page.new_shape()
    for r in range(1, 30, 2):
        y0, y1 = 100 + r * 20, 120 + r * 20
        shape.draw_polyline([(40, y0), (572, y0), (572, y1), (40, y1), (40, y0)])
    shape.finish(color=None, fill=(0.88, 0.88, 0.88), closePath=True)
    shape.commit()
    page.insert_text((40, 80), "Trial balance detail")


def _outlined_glyph_items(size=10):
    with fitz.open() as source:
        page = source.new_page()
        y = 80
        while y < page.rect.height - 60:
            page.insert_text((40, y), "Invoice total due 4,321.00 net thirty days", fontsize=size)
            y += size * 1.6
        svg = page.get_svg_image(text_as_path=True)
    with fitz.open("svg", svg.encode()) as drawing, fitz.open("pdf", drawing.convert_to_pdf()) as outlined:
        return [item for path in outlined[0].get_drawings() if path.get("fill") is not None for item in path["items"]]


def add_compound_outlined_paragraph(doc):
    """A page of outlined text emitted as ONE compound filled path."""
    page = _new_page(doc)
    shape = page.new_shape()
    for item in _outlined_glyph_items():
        if item[0] == "l":
            shape.draw_line(item[1], item[2])
        elif item[0] == "c":
            shape.draw_bezier(item[1], item[2], item[3], item[4])
        elif item[0] == "re":
            shape.draw_rect(item[1])
        elif item[0] == "qu":
            shape.draw_quad(item[1])
    shape.finish(color=None, fill=(0, 0, 0), even_odd=True, closePath=False)
    shape.commit()


def add_compound_blob_paragraph(doc):
    """30 lines of glyph-sized blobs as ONE compound filled path."""
    page = _new_page(doc)
    shape = page.new_shape()
    for line in range(30):
        x = 40
        while x < 540:
            width = 4 + (x * 7 + line * 3) % 5
            shape.draw_oval(fitz.Rect(x, 80 + line * 20, x + width, 90 + line * 20))
            x += width + (5 if (x // 37) % 5 else 9)
    shape.finish(color=None, fill=(0, 0, 0))
    shape.commit()


@pytest.mark.parametrize("builder", [add_compound_outlined_paragraph, add_compound_blob_paragraph],
                         ids=lambda b: b.__name__[4:])
def test_outlined_paragraph_as_one_compound_path_is_flagged(tmp_path, run, builder):
    pdf = build(tmp_path, "compound.pdf", add_digital, builder)
    result, _ = run(pdf)
    assert flags(result) == {2: "no_text_layer"}


@pytest.mark.parametrize("builder", [add_ruled_schedule, add_empty_ruled_grid, add_thin_rect_grid, add_blank_form,
                                     add_polyline_shaded_schedule, add_rounded_panel_schedule, add_vector_seal,
                                     add_compound_shading],
                         ids=lambda b: b.__name__[4:])
def test_ruled_digital_pages_flag_nothing(tmp_path, run, builder):
    """Vector rules, boxes, shading, panels and seals are layout, not unread
    text. Before ink was limited to images and glyph-sized, non-rectangular
    fills they scored 67-336 row pairs against a threshold of 20."""
    pdf = build(tmp_path, "ruled.pdf", add_digital, builder)
    result, _ = run(pdf)
    assert result["success"] is True
    assert flags(result) == {}


def test_a_short_digital_only_pdf_is_returned_not_failed(tmp_path, run):
    """Master refused anything under 75 words/page or 10 words in total."""
    path = tmp_path / "short.pdf"
    with fitz.open() as doc:
        doc.new_page().insert_text((72, 72), "Received with thanks")
        doc.save(str(path))
    result, _ = run(path)
    assert result["success"] is True
    assert result["pages_needing_ocr"] == []
    assert result["structured_data"][0]["text"] == "Received with thanks"


# --- other reasons ---------------------------------------------------------

def test_outlined_text_and_small_scan_with_caption(tmp_path, run):
    pdf = build(tmp_path, "vector.pdf", add_digital, add_outlined_text, add_half_scan_with_caption)
    result, _ = run(pdf)
    assert result["success"] is True
    assert flags(result) == {2: "no_text_layer", 3: "sparse_text"}
    assert "Attachment B" in result["structured_data"][2]["text"]


@pytest.mark.parametrize("size", [8, 10, 12, 36, 48])
def test_outlined_text_is_flagged_at_body_and_headline_sizes(tmp_path, run, size):
    with fitz.open() as source:
        page = source.new_page()
        y = 80
        while y < page.rect.height - 60:
            page.insert_text((40, y), "Invoice total due 4,321.00" if size < 30 else "Annual Report", fontsize=size)
            y += size * 1.6
        svg = page.get_svg_image(text_as_path=True)
    path = tmp_path / "outlined.pdf"
    with fitz.open("svg", svg.encode()) as drawing, fitz.open("pdf", drawing.convert_to_pdf()) as outlined:
        outlined.save(str(path))
    result, _ = run(path)
    assert flags(result) == {1: "no_text_layer"}


# --- scans on grey paper, small pasted images of text ---------------------

def _grey_paper_scan(paper):
    """The delivery note scanned at 100 dpi onto non-white paper.

    `paper(y, height)` is the paper level of row y; it returns a bytes row
    of levels (noise) or an int. Ink keeps its own level where it is darker
    than the paper.
    """
    with _note() as note:
        scan = note[0].get_pixmap(dpi=100, colorspace=fitz.csGRAY)
    width, height, stride = scan.width, scan.height, scan.stride
    out = bytearray(width * height)
    for y in range(height):
        row = scan.samples[y * stride:y * stride + width]
        level = paper(y, height)
        if isinstance(level, int):
            out[y * width:(y + 1) * width] = row.translate(bytes(min(v, level) for v in range(256)))
        else:
            out[y * width:(y + 1) * width] = bytes(map(min, row, level))
    return fitz.Pixmap(fitz.csGRAY, width, height, bytes(out), False)


def _noisy_paper(mean, spread, seed=1):
    rng = random.Random(seed)
    levels = list(range(mean - spread, mean + spread + 1))
    return lambda y, height: bytes(rng.choices(levels, k=850))


GREY_PAPERS = {
    "paper200": lambda y, h: 200,
    "paper210": lambda y, h: 210,
    "paper220": lambda y, h: 220,
    "paper180": lambda y, h: 180,
    "photo190pm25": _noisy_paper(190, 25),
    "photo205pm15": _noisy_paper(205, 15),
    "gradient220to170": lambda y, h: int(220 - 50 * y / h),
}


@pytest.mark.parametrize("paper", GREY_PAPERS, ids=str)
def test_a_scan_on_grey_or_uneven_paper_is_flagged(tmp_path, run, paper):
    """Paper and ink are judged against the page's own background. With an
    absolute cut-off (paper >= 224, ink <= 223) none of these were flagged:
    the paper itself counted as ink, so a row was one long run."""
    def builder(doc):
        page = _new_page(doc)
        page.insert_image(page.rect, pixmap=_grey_paper_scan(GREY_PAPERS[paper]))

    pdf = build(tmp_path, "grey.pdf", add_digital, builder)
    result, _ = run(pdf)
    assert flags(result) == {2: "scanned_image"}


def _faint_letter_scan(paper, ink, dpi):
    """A full page of 10 pt text scanned at `dpi`, its levels squeezed into
    ink..paper (a faded fax or photocopy on off-white paper)."""
    with fitz.open() as source:
        sheet = source.new_page(width=612, height=792)
        sheet.insert_text((72, 70), "ACME SUPPLY CO.   STATEMENT", fontsize=16)
        sheet.insert_textbox(fitz.Rect(72, 90, 540, 720), " ".join(
            ["Statement of account for the period ended December 31 2025 invoice number amount due",
             "payment terms net thirty remittance address customer reference balance forward"] * 16), fontsize=10)
        scan = sheet.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY)
    table = bytes(round(ink + (paper - ink) * v / 255) for v in range(256))
    width, height, stride = scan.width, scan.height, scan.stride
    out = bytearray(width * height)
    for y in range(height):
        out[y * width:(y + 1) * width] = scan.samples[y * stride:y * stride + width].translate(table)
    return fitz.Pixmap(fitz.csGRAY, width, height, bytes(out), False)


@pytest.mark.parametrize("dpi", [150, 300])
@pytest.mark.parametrize("paper,ink", [(228, 200), (232, 205), (240, 210), (240, 215)])
def test_a_faint_scan_on_off_white_paper_is_flagged(tmp_path, run, paper, ink, dpi):
    """The absolute test (paper >= 224, ink <= 223) flags these; thin
    anti-aliased strokes in the downscaled sample sit less than 24 levels
    under their tile's paper, so the relative test alone missed them."""
    def builder(doc):
        page = doc.new_page(width=612, height=792)
        page.insert_image(page.rect, pixmap=_faint_letter_scan(paper, ink, dpi))

    pdf = build(tmp_path, "faint.pdf", add_digital, builder)
    result, _ = run(pdf)
    assert flags(result) == {2: "scanned_image"}


def _text_image(lines, size, box, dpi=300):
    """A picture of `lines` of text at `size` pt, as pasted into box."""
    with fitz.open() as source:
        page = source.new_page(width=box.width, height=box.height)
        for row, line in enumerate(lines):
            page.insert_text((5, 5 + size + row * size * 1.2), line, fontsize=size)
        return page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY)


INVOICES = ["Inv 1042  03/02/25  Net 30  $4,120.00", "Inv 1043  03/09/25  Net 30  $9,880.50",
            "Inv 1047  03/15/25  Net 45  $1,200.00", "Inv 1051  03/28/25  Net 30  $15,402.75",
            "Total outstanding  $30,603.25"]


def add_pasted_two_lines(doc):
    page = _new_page(doc)
    box = fitz.Rect(50, 100, 350, 140)
    page.insert_image(box, pixmap=_text_image(INVOICES[:2], 10, box))


def add_pasted_three_lines(doc):
    page = _new_page(doc)
    box = fitz.Rect(50, 100, 350, 150)
    page.insert_image(box, pixmap=_text_image(INVOICES[:3], 10, box))


def add_pasted_small_table(doc):
    """Five lines at 8 pt in a 200 x 50 pt box."""
    page = _new_page(doc)
    box = fitz.Rect(50, 100, 250, 150)
    page.insert_image(box, pixmap=_text_image(INVOICES, 8, box))


def add_pasted_table_with_words(doc):
    """Three pasted lines and 40 selectable words elsewhere on the page."""
    add_pasted_three_lines(doc)
    page = doc[-1]
    page.insert_textbox(fitz.Rect(50, 600, 560, 780), " ".join(f"word{i}" for i in range(40)), fontsize=10)


def add_quarter_page_scan(doc, dpi=200):
    """A scan of 12 lines of 10 pt text shrunk to a quarter page."""
    with fitz.open() as source:
        sheet = source.new_page(width=612, height=792)
        sheet.insert_textbox(fitz.Rect(50, 50, 562, 742),
                             "\n".join(f"Line {i} amount {i * 13}.00" for i in range(12)), fontsize=10)
        scan = sheet.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY)
    page = doc.new_page(width=612, height=792)
    page.insert_image(fitz.Rect(0, 0, 306, 396), pixmap=scan)


def add_quarter_page_scan_300dpi(doc):
    """8.4M source pixels: over the per-image budget, so flagged unrendered."""
    add_quarter_page_scan(doc, dpi=300)


@pytest.mark.parametrize("builder", [add_pasted_two_lines, add_pasted_three_lines, add_pasted_small_table,
                                     add_quarter_page_scan, add_quarter_page_scan_300dpi],
                         ids=lambda b: b.__name__[4:])
def test_a_small_pasted_image_of_text_is_flagged(tmp_path, run, builder):
    """At the whole-page render a few lines in a small image made too few
    ink rows for MIN_UNREAD_TEXT_ROW_PAIRS; the image is now also rendered
    on its own and its lines of print counted (or, past the per-image
    source-pixel budget, the page is flagged without rendering it again)."""
    pdf = build(tmp_path, "pasted.pdf", add_digital, builder)
    result, _ = run(pdf)
    assert flags(result) == {2: "no_text_layer"}


def test_a_small_pasted_image_of_text_beside_digital_words_is_flagged(tmp_path, run):
    pdf = build(tmp_path, "pasted.pdf", add_digital, add_pasted_table_with_words)
    result, _ = run(pdf)
    assert flags(result) == {2: "sparse_text"}
    assert "word39" in result["structured_data"][1]["text"]


def add_grey_blank(doc, level=215):
    """A blank sheet scanned grey: a uniform full-page image."""
    page = _new_page(doc)
    paper = fitz.Pixmap(fitz.csGRAY, fitz.IRect(0, 0, 850, 1100), False)
    paper.clear_with(level)
    page.insert_image(page.rect, pixmap=paper)


def add_grey_cover(doc):
    """A solid grey vector cover with a title in selectable text."""
    page = _new_page(doc)
    page.draw_rect(page.rect, color=None, fill=(0.75, 0.75, 0.75))
    page.insert_text((72, 300), "Annual Report 2025", fontsize=28)
    page.insert_text((72, 340), "Acme Holdings Inc. Consolidated Financial Statements", fontsize=12)


def add_grey_image_cover(doc):
    """The same cover with its grey background as a full-page image, a logo
    image and a line of selectable words over the grey."""
    add_grey_blank(doc, level=190)
    page = doc[-1]
    logo = fitz.Pixmap(fitz.csGRAY, fitz.IRect(0, 0, 300, 300), False)
    logo.clear_with(255)
    logo.set_rect(fitz.IRect(50, 50, 250, 250), (40,))
    page.insert_image(fitz.Rect(72, 100, 172, 200), pixmap=logo)
    page.insert_text((72, 300), "Annual Report 2025", fontsize=28)
    page.insert_text((72, 340), "Acme Holdings Inc. Consolidated Financial Statements", fontsize=12)


@pytest.mark.parametrize("builder", [add_grey_blank, lambda d: add_grey_blank(d, 235), lambda d: add_grey_blank(d, 160),
                                     add_grey_cover, add_grey_image_cover],
                         ids=["grey_blank_215", "grey_blank_235", "grey_blank_160", "grey_cover",
                              "grey_image_cover"])
def test_grey_blank_pages_and_grey_covers_flag_nothing(tmp_path, run, builder):
    pdf = build(tmp_path, "grey.pdf", add_digital, builder)
    result, _ = run(pdf)
    assert result["success"] is True
    assert flags(result) == {}


def test_a_dense_digital_page_is_never_rendered(tmp_path, run, monkeypatch):
    """Pages with MIN_WORDS_PER_PAGE+ words skip both rendering checks."""
    import quality_check

    def fail(*args, **kwargs):
        raise AssertionError("rendered a dense digital page")

    monkeypatch.setattr(quality_check, "_has_unread_raster", fail)
    monkeypatch.setattr(quality_check, "_has_unread_text_ink", fail)
    pdf = build(tmp_path, "digital.pdf", add_digital, lambda d: add_digital(d, NOTE_1))
    result, _ = run(pdf)
    assert result["success"] is True
    assert flags(result) == {}


@pytest.mark.parametrize("dense", [True, False], ids=["dense", "sparse"])
def test_garbled_text_layer_is_flagged_per_page(tmp_path, run, dense):
    pdf = build(tmp_path, "garbled.pdf", add_digital, lambda d: add_garbled(d, dense), add_digital)
    result, _ = run(pdf)
    assert result["success"] is True
    assert flags(result) == {2: "garbled_text"}
    assert "Revenue" in result["structured_data"][1]["text"]  # text still returned


def test_long_binary_word_is_garbled(tmp_path, run):
    path = tmp_path / "binary.pdf"
    with fitz.open() as doc:
        add_digital(doc)
        doc.new_page(width=2000).insert_text((10, 72), "A" + "x7Q" * 80, fontsize=4)
        doc.save(str(path))
    result, _ = run(path)
    assert flags(result) == {2: "garbled_text"}


def test_leader_dots_do_not_garble_a_contents_page(tmp_path, run):
    path = tmp_path / "toc.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        for row, title in enumerate(["Balance sheet", "Income statement", "Cash flows", "Notes"]):
            page.insert_text((72, 100 + row * 20), f"{title} {'.' * 60} {row + 3}", fontsize=9)
        doc.save(str(path))
    result, _ = run(path)
    assert flags(result) == {}


def test_markdown_that_drops_a_page_returns_plain_text_and_flags_it(tmp_path, run, monkeypatch):
    pdf = build(tmp_path, "dropped.pdf", add_digital, lambda d: add_digital(d, NOTE_1), add_digital)
    real = index.extract_markdown_parallel

    def lossy(path, page_count):
        chunks = real(path, page_count)
        chunks[1]["text"] = chunks[1]["text"][:40]  # page 2 loses most words
        return [chunks[0], chunks[1]]  # and page 3's chunk goes missing entirely

    monkeypatch.setattr(index, "extract_markdown_parallel", lossy)
    result, _ = run(pdf)

    assert result["success"] is True
    assert flags(result) == {2: "markdown_dropped_text", 3: "markdown_dropped_text"}
    with fitz.open(str(pdf)) as doc:
        for n in (2, 3):
            assert result["structured_data"][n - 1]["text"] == doc[n - 1].get_text("text").strip()
    assert result["structured_data"][2]["page_number"] == 3


def test_markdown_dropped_text_thresholds():
    words = [f"w{i}" for i in range(20)]
    assert not markdown_dropped_text(" ".join(words[:15]), words)  # 75% kept
    assert markdown_dropped_text(" ".join(words[:14]), words)  # 70% kept
    assert not markdown_dropped_text("|w0|w1|w2|w3|w4|w5|w6|w7|w8|w9|w10|w11|w12|w13|w14|", words)  # pipes split cells
    assert markdown_dropped_text("", ["Total"])  # few words, all dropped
    assert not markdown_dropped_text("Total", ["Total", "1"])  # few words: ratio not judged
    assert not markdown_dropped_text("", [])  # blank page
    assert not markdown_dropped_text("**", ["—", "|"])  # no letters/digits to lose


# --- S3 manifest mode ------------------------------------------------------

def test_s3_manifest_mode_carries_page_flags(tmp_path, run):
    builders = [add_digital] * 20 + [add_scan, add_blank]
    pdf = build(tmp_path, "large.pdf", *builders)
    result, fake = run(pdf, output_bucket="out", request_id="req-1")

    assert result["success"] is True
    assert result["output_mode"] == "s3"
    assert result["pages_needing_ocr"] == [{"page": 21, "reason": "scanned_image"}]
    manifest = next(v for k, v in fake.objects.items() if k.endswith("manifest.json"))
    assert manifest["pages_needing_ocr"] == [{"page": 21, "reason": "scanned_image"}]
    assert manifest["page_count"] == 22
    pages = {k.rsplit("/", 1)[1]: v for k, v in fake.objects.items() if "/page_" in k}
    assert len(pages) == 22
    scanned = pages["page_21.json"]["structured_data"]
    assert (scanned["page_number"], scanned["needs_ocr"], scanned["ocr_reason"]) == (21, True, "scanned_image")
    for n in (1, 20, 22):
        page = pages[f"page_{n}.json"]["structured_data"]
        assert (page["page_number"], page["needs_ocr"], page["ocr_reason"]) == (n, False, None)
    assert "FOB Destination" in pages["page_1.json"]["structured_data"]["text"]


# --- failures that remain --------------------------------------------------

def test_too_many_words_keeps_the_error_contract(tmp_path, run):
    pdf = build(tmp_path, "big.pdf", add_digital, add_scan, add_digital)
    result, _ = run(pdf, max_words=150)
    assert result == {
        "success": False,
        "error": result["error"],
        "error_type": "QualityCheckFailed",
        "word_count": 242,
        "page_count": 3,
        "error_code": "TOO_MANY_WORDS",
        "word_limit": 150,
    }
    assert result["error"].startswith("Too many words")


def test_unopenable_pdf_fails(tmp_path, run):
    path = tmp_path / "broken.pdf"
    path.write_bytes(b"this is not a pdf")
    result, _ = run(path)
    assert result["success"] is False
    assert "error_type" in result


def test_password_protected_pdf_fails_with_a_distinct_error(tmp_path, run):
    path = tmp_path / "locked.pdf"
    with fitz.open(str(NOTE)) as doc:
        doc.save(str(path), encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="user", owner_pw="owner")
    result, _ = run(path)
    assert result["success"] is False
    assert result["error_type"] == "EncryptedPdf"
    assert "password protected" in result["error"]


def test_owner_password_only_pdf_is_processed(tmp_path, run):
    path = tmp_path / "restricted.pdf"
    with fitz.open(str(NOTE)) as doc:
        doc.save(str(path), encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="", owner_pw="owner")
    result, _ = run(path)
    assert result["success"] is True
    assert result["pages_needing_ocr"] == []
    assert "FOB Destination" in result["structured_data"][0]["text"]


def test_zero_page_pdf_fails(tmp_path, run):
    path = tmp_path / "empty.pdf"
    path.write_bytes(
        b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
        b"2 0 obj<</Type/Pages/Kids[]/Count 0>>endobj\n"
        b"trailer<</Root 1 0 R>>\n%%EOF\n"
    )
    result, _ = run(path)
    assert result["success"] is False


def test_handler_returns_200_for_a_flagged_file(tmp_path, monkeypatch):
    pdf = build(tmp_path, "scan.pdf", add_scan)
    monkeypatch.setattr(index, "s3_client", FakeS3({"k/scan.pdf": str(pdf)}))
    response = index.lambda_handler({"s3_path": "s3://bucket/k/scan.pdf"}, None)
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["success"] is True
    assert body["pages_needing_ocr"] == [{"page": 1, "reason": "scanned_image"}]

