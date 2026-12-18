"""extract_pages: each page asked for becomes a PDF of its own, carrying that page only."""

import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import fitz
import pytest

import page_extract
from page_extract import page_pdf_bytes, PageExtractError, extract_pages, extract_pages_from_s3, validate_pages


def make_pdf(path, pages=3):
    doc = fitz.open()
    for n in range(1, pages + 1):
        # Page 2 is landscape and turned, as a scanned page sometimes is.
        page = doc.new_page(width=842 if n == 2 else 595, height=595 if n == 2 else 842)
        page.insert_text((72, 72), f"Secret page {n} text", fontsize=14)
        if n == 2:
            page.set_rotation(90)
    doc.save(path)
    doc.close()
    return path


def test_each_page_is_its_own_pdf_with_only_its_own_text(tmp_path):
    src = make_pdf(tmp_path / "doc.pdf")
    out = extract_pages(str(src), [2, 3])
    assert sorted(out) == [2, 3]
    for page, data in out.items():
        with fitz.open(stream=data, filetype="pdf") as single:
            assert single.page_count == 1
            text = single[0].get_text()
            assert f"Secret page {page} text" in text
            for other in {1, 2, 3} - {page}:
                assert f"Secret page {other}" not in text
    # Size and rotation travel with the page.
    with fitz.open(stream=out[2], filetype="pdf") as single, fitz.open(src) as original:
        assert single[0].rotation == 90
        assert single[0].mediabox == original[1].mediabox


def test_other_pages_text_is_not_in_the_bytes(tmp_path):
    src = make_pdf(tmp_path / "doc.pdf", pages=4)
    data = extract_pages(str(src), [3])[3]
    with fitz.open(stream=data, filetype="pdf") as single:
        # Every object written, decompressed: no other page's content stream survives.
        streams = b"".join(single.xref_stream(x) or b"" for x in range(1, single.xref_length()))
    # Text may be written as is or hex-encoded (`<…>TJ`): look for both.
    present = lambda text: text.encode() in streams or text.encode().hex().upper().encode() in streams.upper()
    assert present("page 3")
    for other in ("page 1", "page 2", "page 4"):
        assert not present(other)


def test_refuses_pages_it_cannot_answer(tmp_path):
    src = make_pdf(tmp_path / "doc.pdf")
    for bad in ([], [0], [4], ["1"], [True], "1", None):
        with pytest.raises(PageExtractError):
            extract_pages(str(src), bad)
    assert validate_pages([3, 1, 3]) == [3, 1]


def test_a_pdf_that_needs_a_password_is_refused(tmp_path):
    src = make_pdf(tmp_path / "plain.pdf")
    locked = tmp_path / "locked.pdf"
    with fitz.open(src) as doc:
        doc.save(locked, encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="secret", owner_pw="owner")
    with pytest.raises(PageExtractError, match="password"):
        extract_pages(str(locked), [1])


class FakeS3:
    def __init__(self, src):
        self.src = src
        self.put = {}

    def download_file(self, bucket, key, local_path):
        pathlib.Path(local_path).write_bytes(pathlib.Path(self.src).read_bytes())

    def put_object(self, Bucket, Key, Body, ContentType):
        assert ContentType == "application/pdf"
        self.put[(Bucket, Key)] = Body


def test_writes_each_page_to_the_output_bucket(tmp_path):
    s3 = FakeS3(make_pdf(tmp_path / "doc.pdf"))
    result = extract_pages_from_s3(s3, "in", "files/doc.pdf", [1, 3], "out", "req-1")
    assert result["success"] is True and result["output_bucket"] == "out"
    assert sorted(result["pages"]) == ["1", "3"]
    for page, key in result["pages"].items():
        assert key.startswith("_lambda_results/req-1/") and key.endswith(f"/pages/page_{page}.pdf")
        with fitz.open(stream=s3.put[("out", key)], filetype="pdf") as single:
            assert f"Secret page {page} text" in single[0].get_text()


def test_handler_routes_extract_pages(tmp_path, monkeypatch):
    import index

    s3 = FakeS3(make_pdf(tmp_path / "doc.pdf"))
    monkeypatch.setattr(index, "s3_client", s3)
    event = {"operation": "extract_pages", "s3_path": "s3://in/files/doc.pdf", "pages": [2], "output_bucket": "out", "request_id": "r"}
    response = index.lambda_handler(event, None)
    assert response["statusCode"] == 200
    assert list(json.loads(response["body"])["pages"]) == ["2"]

    bad = index.lambda_handler({**event, "pages": [9]}, None)
    assert bad["statusCode"] == 422
    assert json.loads(bad["body"])["error_type"] == "InvalidPages"

    missing = index.lambda_handler({**event, "output_bucket": None}, None)
    assert missing["statusCode"] == 400


def _three_pages():
    doc = fitz.open()
    for i in range(3):
        doc.new_page(width=300, height=400).insert_text((40, 60), f"PAGE {i + 1} BODY")
    return doc


def test_inherited_rotation_and_size_travel_with_the_page():
    doc = _three_pages()
    pages_xref = int(doc.xref_get_key(doc.pdf_catalog(), "Pages")[1].split()[0])
    for page in doc:
        doc.xref_set_key(page.xref, "Rotate", "null")
        doc.xref_set_key(page.xref, "MediaBox", "null")
    doc.xref_set_key(pages_xref, "Rotate", "90")
    doc.xref_set_key(pages_xref, "MediaBox", "[0 0 500 700]")
    doc = fitz.open("pdf", doc.tobytes())
    cut = fitz.open("pdf", page_pdf_bytes(doc, 2))
    assert cut[0].rotation == 90
    assert tuple(cut[0].mediabox) == (0, 0, 500, 700)


def test_a_pdf_with_layers_is_not_cut(tmp_path):
    # A layer the document hides would show once the page is cut out: OCR would read text
    # nobody sees. Such a file is refused, and the app reads it whole.
    doc = _three_pages()
    ocg = doc.add_ocg("Draft", on=False)
    doc[1].insert_text((40, 120), "HIDDEN LAYER TEXT", oc=ocg)
    path = tmp_path / "layers.pdf"
    doc.save(path)
    with pytest.raises(PageExtractError) as e:
        extract_pages(str(path), [2])
    assert e.value.error_type == "NotCuttable"


def test_a_form_the_viewer_draws_is_not_cut(tmp_path):
    doc = _three_pages()
    widget = fitz.Widget()
    widget.field_type = fitz.PDF_WIDGET_TYPE_TEXT
    widget.field_name = "amount"
    widget.field_value = "1,234.56"
    widget.rect = fitz.Rect(40, 150, 200, 175)
    doc[1].add_widget(widget)
    doc.xref_set_key(doc.pdf_catalog(), "AcroForm/NeedAppearances", "true")
    path = tmp_path / "form.pdf"
    doc.save(path)
    with pytest.raises(PageExtractError) as e:
        extract_pages(str(path), [2])
    assert e.value.error_type == "NotCuttable"


def test_a_form_with_drawn_fields_is_cut_and_looks_the_same(tmp_path):
    doc = _three_pages()
    widget = fitz.Widget()
    widget.field_type = fitz.PDF_WIDGET_TYPE_TEXT
    widget.field_name = "amount"
    widget.field_value = "1,234.56"
    widget.rect = fitz.Rect(40, 150, 200, 175)
    doc[1].add_widget(widget)
    path = tmp_path / "form.pdf"
    doc.save(path)
    cut = fitz.open("pdf", extract_pages(str(path), [2])[2])
    src = fitz.open(path)
    assert cut[0].get_pixmap(dpi=72).samples == src[1].get_pixmap(dpi=72).samples


def _all_bytes(pdf: bytes) -> bytes:
    """Every object of a PDF, streams decompressed (to look for content by value)."""
    with fitz.open("pdf", pdf) as doc:
        return doc.tobytes(expand=255) + b"".join(
            (doc.xref_stream(x) or b"") for x in range(1, doc.xref_length()) if doc.xref_is_stream(x)
        )


def test_a_page_sharing_one_resources_dictionary_carries_only_its_own_image(tmp_path):
    # Scanners and generators often give every page the same /Resources (or inherit it from
    # the page tree): copying a page copied every page's scan with it.
    doc = fitz.open()
    for i, colour in enumerate([(255, 0, 0), (0, 0, 255)]):
        page = doc.new_page()
        pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 50, 50), False)
        pix.set_rect(pix.irect, colour)
        page.insert_image(fitz.Rect(50, 50, 300, 300), pixmap=pix)
    base = tmp_path / "base.pdf"
    doc.save(base)
    doc = fitz.open(base)
    images = [doc.get_page_images(i)[0] for i in range(2)]
    shared = doc.get_new_xref()
    xobjects = " ".join(f"/{img[7]}{i} {img[0]} 0 R" for i, img in enumerate(images))
    doc.update_object(shared, f"<</XObject <<{xobjects}>> >>")
    for i, page in enumerate(doc):
        content = page.get_contents()[0]
        doc.update_stream(content, doc.xref_stream(content).replace(f"/{images[i][7]} Do".encode(), f"/{images[i][7]}{i} Do".encode()))
        doc.xref_set_key(page.xref, "Resources", f"{shared} 0 R")
    path = tmp_path / "shared.pdf"
    doc.save(path, garbage=0)
    assert [len(fitz.open(path).get_page_images(i)) for i in range(2)] == [2, 2]

    for page, colour in ((1, (255, 0, 0)), (2, (0, 0, 255))):
        cut = fitz.open("pdf", extract_pages(str(path), [page])[page])
        imgs = cut.get_page_images(0, full=True)
        assert len(imgs) == 1
        assert fitz.Pixmap(cut, imgs[0][0]).pixel(0, 0) == colour
        src = fitz.open(path)
        assert cut[0].get_pixmap(dpi=50).samples == src[page - 1].get_pixmap(dpi=50).samples


def test_a_field_sharing_a_parent_with_another_page_carries_only_its_own_value(tmp_path):
    doc = fitz.open()
    for i in range(2):
        page = doc.new_page()
        page.insert_text((50, 80), f"PAGE{i + 1}_BODY")
        widget = fitz.Widget()
        widget.field_type = fitz.PDF_WIDGET_TYPE_TEXT
        widget.field_name = f"amount{i + 1}"
        widget.rect = fitz.Rect(50, 100, 300, 130)
        widget.field_value = f"FILLED_VALUE_{i + 1}"
        page.add_widget(widget)
    flat = tmp_path / "flat.pdf"
    doc.save(flat)
    doc = fitz.open(flat)
    kids = [next(doc[i].widgets()).xref for i in range(2)]
    parent = doc.get_new_xref()
    doc.update_object(parent, f"<</T (sec) /Kids [{kids[0]} 0 R {kids[1]} 0 R]>>")
    for kid in kids:
        doc.xref_set_key(kid, "Parent", f"{parent} 0 R")
    doc.xref_set_key(doc.pdf_catalog(), "AcroForm/Fields", f"[{parent} 0 R]")
    path = tmp_path / "hier.pdf"
    doc.save(path, garbage=1)

    raw = _all_bytes(extract_pages(str(path), [1])[1])
    assert b"FILLED_VALUE_1" in raw or b"FILLED_VALUE_1".hex().encode() in raw.lower()
    assert b"FILLED_VALUE_2" not in raw and b"FILLED_VALUE_2".hex().encode() not in raw.lower()
    assert b"PAGE2_BODY" not in raw


class FailingS3(FakeS3):
    """Fails the put of one page; records deletes."""

    def __init__(self, src, fail_key_suffix):
        super().__init__(src)
        self.fail = fail_key_suffix
        self.deleted = []

    def put_object(self, Bucket, Key, Body, ContentType):
        if Key.endswith(self.fail):
            raise RuntimeError("S3 unavailable")
        super().put_object(Bucket, Key, Body, ContentType)

    def delete_objects(self, Bucket, Delete):
        self.deleted += [o["Key"] for o in Delete["Objects"]]
        return {}


def test_a_failed_upload_deletes_the_pages_already_written(tmp_path):
    s3 = FailingS3(make_pdf(tmp_path / "doc.pdf"), "/page_3.pdf")
    with pytest.raises(RuntimeError):
        extract_pages_from_s3(s3, "in", "files/doc.pdf", [1, 2, 3], "out", "req-9")
    written = {k for (_, k) in s3.put}
    failed = {k for k in s3.deleted if k.endswith("/page_3.pdf")}
    # Every page attempted is deleted, the failed one too (its put may have stored it).
    assert written and failed and set(s3.deleted) == written | failed


def _two_coloured_images(tmp_path):
    """A 2-page PDF, page 1 drawing a red image and page 2 a blue one."""
    doc = fitz.open()
    for colour in [(255, 0, 0), (0, 0, 255)]:
        page = doc.new_page()
        pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 50, 50), False)
        pix.set_rect(pix.irect, colour)
        page.insert_image(fitz.Rect(50, 50, 300, 300), pixmap=pix)
    path = tmp_path / "two.pdf"
    doc.save(path)
    return path


def _image_colours(pdf: bytes) -> set:
    with fitz.open("pdf", pdf) as doc:
        colours = set()
        for xref in range(1, doc.xref_length()):
            if doc.xref_get_key(xref, "Subtype") == ("name", "/Image"):
                colours.add(fitz.Pixmap(doc, xref).pixel(0, 0))
        return colours


def test_an_annotation_whose_appearance_lists_another_pages_image_carries_only_its_own(tmp_path):
    path = _two_coloured_images(tmp_path)
    doc = fitz.open(path)
    blue = doc.get_page_images(1)[0][0]
    annot = doc[0].add_rect_annot(fitz.Rect(320, 320, 400, 400))
    annot.update()
    ap = int(doc.xref_get_key(annot.xref, "AP/N")[1].split()[0])
    doc.xref_set_key(ap, "Resources", f"<</XObject <</Blue {blue} 0 R>>>>")
    leaky = tmp_path / "annot.pdf"
    doc.save(leaky)

    cut = extract_pages(str(leaky), [1])[1]
    assert _image_colours(cut) == {(255, 0, 0)}
    src = fitz.open(leaky)
    assert fitz.open("pdf", cut)[0].get_pixmap(dpi=50).samples == src[0].get_pixmap(dpi=50).samples


def test_a_page_cropped_out_of_a_wider_sheet_is_not_cut(tmp_path):
    # Splitting a 2-up scan by CropBox leaves both halves in each page's content: a cut page
    # would carry the other half. Such pages are left out (read by link); the rest are cut.
    doc = fitz.open()
    sheet = doc.new_page(width=1224, height=792)
    sheet.insert_text((100, 100), "LEFT_PAGE_TEXT")
    sheet.insert_text((700, 100), "RIGHT_PAGE_SECRET")
    doc.new_page().insert_text((100, 100), "ORDINARY PAGE")
    doc[0].set_cropbox(fitz.Rect(0, 0, 612, 792))
    path = tmp_path / "spread.pdf"
    doc.save(path)

    cut = extract_pages(str(path), [1, 2])
    assert list(cut) == [2]
    assert b"RIGHT_PAGE_SECRET" not in _all_bytes(cut[2])


@pytest.mark.parametrize("rotation", [90, 180, 270])
def test_a_rotated_page_cropped_out_of_a_wider_sheet_is_not_cut(tmp_path, rotation):
    doc = fitz.open()
    sheet = doc.new_page(width=1224, height=792)
    sheet.insert_text((100, 100), "LEFT")
    sheet.insert_text((700, 100), "RIGHT_PAGE_SECRET")
    sheet.set_cropbox(fitz.Rect(0, 0, 612, 792))
    sheet.set_rotation(rotation)
    path = tmp_path / "spread.pdf"
    doc.save(path)
    assert extract_pages(str(path), [1]) == {}


def test_a_slightly_cropped_page_is_still_cut(tmp_path):
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((100, 100), "INSIDE THE CROP")
    page.set_cropbox(fitz.Rect(10, 10, 602, 782))
    path = tmp_path / "trim.pdf"
    doc.save(path)
    assert list(extract_pages(str(path), [1])) == [1]


def test_a_field_not_shown_on_screen_stays_out_of_the_cut(tmp_path):
    doc = fitz.open()
    page = doc.new_page()
    for name, value, y in (("shown", "VISIBLE_VALUE", 100), ("print_only", "NOVIEW_VALUE", 150)):
        widget = fitz.Widget()
        widget.field_type = fitz.PDF_WIDGET_TYPE_TEXT
        widget.field_name = name
        widget.field_value = value
        widget.rect = fitz.Rect(50, y, 300, y + 30)
        page.add_widget(widget)
    noview = [w.xref for w in page.widgets() if w.field_name == "print_only"][0]
    doc.xref_set_key(noview, "F", "36")  # Print + NoView
    path = tmp_path / "noview.pdf"
    doc.save(path)

    cut = fitz.open("pdf", extract_pages(str(path), [1])[1])
    text = cut[0].get_text()
    assert "VISIBLE_VALUE" in text and "NOVIEW_VALUE" not in text


def test_cutting_stops_soon_after_an_upload_fails(tmp_path):
    doc = fitz.open()
    for i in range(60):
        doc.new_page().insert_text((72, 72), f"page {i + 1}")
    path = tmp_path / "long.pdf"
    doc.save(path)
    s3 = FailingS3(str(path), "/page_3.pdf")
    with pytest.raises(RuntimeError):
        extract_pages_from_s3(s3, "in", "files/long.pdf", list(range(1, 61)), "out", "req-10")
    assert len(s3.put) < 30
    assert set(s3.deleted) >= {k for (_, k) in s3.put}
    assert any(k.endswith("/page_3.pdf") for k in s3.deleted)


def test_a_page_whose_media_box_does_not_start_at_zero_is_cut(tmp_path):
    doc = fitz.open()
    doc.new_page()
    doc.xref_set_key(doc[0].xref, "MediaBox", "[100 100 712 892]")
    path = tmp_path / "offset.pdf"
    doc.save(path)
    doc = fitz.open(path)
    doc[0].insert_text((50, 50), "INSIDE")
    doc.saveIncr()
    assert list(extract_pages(str(path), [1])) == [1]


def test_a_crop_box_larger_than_the_media_box_is_cut(tmp_path):
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 72), "A4 MEDIA")
    doc.xref_set_key(page.xref, "CropBox", "[0 0 612 900]")
    path = tmp_path / "bigcrop.pdf"
    doc.save(path)
    assert list(extract_pages(str(path), [1])) == [1]


def test_a_page_split_out_of_a_wider_sheet_by_media_box_is_not_cut(tmp_path):
    # pypdf's 2-up split recipe sets each half's MediaBox: CropBox == MediaBox, but the content
    # stream still holds both halves.
    doc = fitz.open()
    sheet = doc.new_page(width=1224, height=792)
    sheet.insert_text((100, 100), "LEFT")
    sheet.insert_text((700, 100), "RIGHT_SECRET")
    doc.xref_set_key(sheet.xref, "MediaBox", "[0 0 612 792]")
    path = tmp_path / "mbsplit.pdf"
    doc.save(path)
    assert extract_pages(str(path), [1]) == {}


def test_one_path_spanning_both_halves_is_not_cut(tmp_path):
    doc = fitz.open()
    sheet = doc.new_page(width=1224, height=792)
    shape = sheet.new_shape()
    for x in range(100, 1100, 20):
        shape.draw_rect(fitz.Rect(x, 100, x + 10, 110))
    shape.finish(fill=(0, 0, 0))
    shape.commit()
    sheet.set_cropbox(fitz.Rect(0, 0, 612, 792))
    path = tmp_path / "path.pdf"
    doc.save(path)
    assert extract_pages(str(path), [1]) == {}


def test_a_rotated_page_with_an_upright_annotation_is_not_cut(tmp_path):
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "BODY")
    page.add_text_annot((300, 300), "a note")  # sticky notes are NoRotate | NoZoom
    page.set_rotation(90)
    path = tmp_path / "note.pdf"
    doc.save(path)
    assert extract_pages(str(path), [1]) == {}
    saved = fitz.open(path)
    assert saved[0].first_annot.flags & 16


def test_a_text_block_spanning_both_halves_of_a_sheet_is_not_cut(tmp_path):
    # OCR text layers often put a whole sheet in one text object: its centre lies in the shown
    # half while lines of the hidden half travel with it.
    doc = fitz.open()
    sheet = doc.new_page(width=612, height=792)
    font = sheet.insert_font(fontname="F1", fontbuffer=fitz.Font("helv").buffer)
    content = b"BT /F1 10 Tf 3 Tr 100 300 Td (LEFTWORDS) Tj 210 0 Td (RIGHTSECRET) Tj ET"
    xref = doc.get_new_xref()
    doc.update_object(xref, "<<>>")
    doc.update_stream(xref, content)
    doc.xref_set_key(sheet.xref, "Contents", f"{xref} 0 R")
    sheet.set_cropbox(fitz.Rect(0, 0, 306, 792))
    path = tmp_path / "ocr2up.pdf"
    doc.save(path)
    assert extract_pages(str(path), [1]) == {}


def test_a_strip_cropped_off_a_scan_is_not_cut(tmp_path):
    # Cropping off a strip (to hide an account number) leaves it in the embedded image.
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 61, 79), False)
    pix.set_rect(pix.irect, (255, 255, 255))
    pix.set_rect(fitz.IRect(0, 73, 61, 79), (255, 0, 0))
    page.insert_image(page.rect, pixmap=pix)
    page.set_cropbox(fitz.Rect(0, 0, 612, 722))
    path = tmp_path / "strip.pdf"
    doc.save(path)
    assert extract_pages(str(path), [1]) == {}


def test_an_annotation_flagged_invisible_leaves_the_page_out(tmp_path):
    doc = fitz.open()
    page = doc.new_page()
    annot = page.add_freetext_annot(fitz.Rect(72, 72, 300, 100), "SHOWN BY SOME VIEWERS")
    annot.set_flags(fitz.PDF_ANNOT_IS_INVISIBLE | fitz.PDF_ANNOT_IS_PRINT)
    annot.update()
    path = tmp_path / "invisible.pdf"
    doc.save(path)
    assert extract_pages(str(path), [1]) == {}


def test_a_background_drawn_a_little_past_the_edge_is_still_cut(tmp_path):
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.draw_rect(fitz.Rect(-5, -5, 600, 300), color=None, fill=(0.9, 0.9, 0.9))
    page.insert_text((72, 72), "HEADER ON A BLEED BACKGROUND")
    path = tmp_path / "bleed.pdf"
    doc.save(path)
    assert list(extract_pages(str(path), [1])) == [1]


def test_cutting_stops_at_the_deadline_and_returns_the_pages_done(tmp_path):
    s3 = FakeS3(make_pdf(tmp_path / "doc.pdf"))
    result = extract_pages_from_s3(s3, "in", "files/doc.pdf", [1, 2, 3], "out", "req-11", deadline=0.0)
    assert result == {"success": True, "output_bucket": "out", "pages": {}, "truncated": True}


def test_a_shared_resources_file_is_cut_in_time_linear_in_its_pages(tmp_path):
    import time as _time

    def shared_file(n):
        doc = fitz.open()
        for _ in range(n):
            page = doc.new_page()
            pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 100, 100), False)
            page.insert_image(fitz.Rect(50, 50, 300, 300), pixmap=pix)
        images = [(doc.get_page_images(i)[0][0], i) for i in range(n)]
        shared = doc.get_new_xref()
        doc.update_object(shared, "<</XObject <<" + " ".join(f"/I{i} {x} 0 R" for x, i in images) + ">>>>")
        for x, i in images:
            content = doc.get_new_xref()
            doc.update_object(content, "<<>>")
            doc.update_stream(content, f"q 250 0 0 250 50 492 cm /I{i} Do Q".encode())
            doc.xref_set_key(doc[i].xref, "Contents", f"{content} 0 R")
            doc.xref_set_key(doc[i].xref, "Resources", f"{shared} 0 R")
        path = tmp_path / f"shared{n}.pdf"
        doc.save(path, garbage=3)
        return path

    timings = {}
    for n in (20, 80):
        path = shared_file(n)
        start = _time.perf_counter()
        cut = extract_pages(str(path), list(range(1, n + 1)))
        timings[n] = _time.perf_counter() - start
        assert len(cut) == n
        assert all(len(fitz.open("pdf", b).get_page_images(0, full=True)) == 1 for b in cut.values())
    # 4x the pages: linear is ~4x; the old quadratic copying was ~16x.
    assert timings[80] < timings[20] * 9
