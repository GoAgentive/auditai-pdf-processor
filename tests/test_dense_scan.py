import fitz

from quality_check import run_early_quality_check


def test_dense_page_with_pasted_statement(tmp_path, monkeypatch):
    path = tmp_path / "dense.pdf"
    with fitz.open() as doc, fitz.open() as source:
        sheet = source.new_page(width=535, height=350)
        for row in range(5):
            sheet.insert_text((20, 40 + 35 * row), f"Invoice 100{row}   Balance due   $12,345.67", fontsize=15)
        scan = sheet.get_pixmap(matrix=fitz.Matrix(2, 2))
        for box in (None, (35, 342, 570, 692), (35, 342, 142, 412), (0, 0, 612, 792)):
            page = doc.new_page(width=612, height=792)
            if box:
                page.insert_image(box, pixmap=scan, keep_proportion=False)
            assert page.insert_textbox(fitz.Rect(35, 30, 570, 300), "Review this invoice carefully. " * 30,
                                       fontsize=10) >= 0
        grid = source.new_page(width=535, height=350)
        for x in range(10, 520, 40):
            grid.draw_line((x, 10), (x, 330))
        for y in range(10, 340, 30):
            grid.draw_line((10, y), (520, y))
        page = doc.new_page(width=612, height=792)
        page.insert_image((35, 342, 570, 692), pixmap=grid.get_pixmap())
        page.insert_textbox((35, 30, 570, 300), "Review this invoice carefully. " * 30, fontsize=10)
        doc.save(path)

    renders = []
    original = fitz.Page.get_pixmap

    def record(page, *args, **kwargs):
        renders.append(page.number)
        return original(page, *args, **kwargs)

    monkeypatch.setattr(fitz.Page, "get_pixmap", record)
    assert not run_early_quality_check(str(path), max_words=300)[0]
    assert not renders
    passed, stats = run_early_quality_check(str(path))
    assert passed
    assert stats["sparse_pages"] == 0
    # The full-page image on page 4 also contains text absent from the native words.
    assert stats["page_flags"] == {2: "scanned_image", 4: "scanned_image"}
    assert renders == [1, 3, 4]


def test_same_statement_below_at_and_above_half_page(tmp_path):
    path = tmp_path / "sizes.pdf"
    with fitz.open() as doc, fitz.open() as source:
        sheet = source.new_page(width=540, height=520)
        for row in range(24):
            sheet.insert_text((20, 30 + 20 * row), f"Receivable AR-{row:03d}     EUR {1234 + row}.00")
        scan = sheet.get_pixmap(matrix=fitz.Matrix(2, 2))
        for height in (399, 400, 450):
            page = doc.new_page(width=600, height=800)
            page.insert_image((0, 300, 600, 300 + height), pixmap=scan, keep_proportion=False)
            assert page.insert_textbox((30, 30, 570, 270), "Check the receivables schedule. " * 25) >= 0
        # A full scan whose embedded words cover the same text should stay searchable.
        digital = source.new_page(width=600, height=800)
        words = "Review this account carefully. " * 30
        assert digital.insert_textbox((30, 30, 570, 700), words) >= 0
        page = doc.new_page(width=600, height=800)
        page.insert_image(page.rect, pixmap=digital.get_pixmap(dpi=300, colorspace=fitz.csGRAY))
        page.insert_textbox((30, 30, 570, 700), words, render_mode=3)
        doc.save(path)

    passed, stats = run_early_quality_check(str(path))
    assert passed and stats["sparse_pages"] == 0
    assert stats["page_flags"] == {1: "scanned_image", 2: "scanned_image", 3: "scanned_image"}


def test_one_line_statement_and_barcode(tmp_path):
    path = tmp_path / "one-line.pdf"
    with fitz.open() as doc, fitz.open() as source:
        strip = source.new_page(width=230, height=30)
        strip.insert_text((8, 19), "Accounts receivable     EUR 1,234.00")
        barcode = source.new_page(width=230, height=30)
        for x in range(5, 225, 5):
            barcode.draw_line((x, 6), (x, 24))
        for image in source:
            page = doc.new_page()
            page.insert_image((80, 300, 310, 330), pixmap=image.get_pixmap(matrix=fitz.Matrix(2, 2)))
        doc.new_page()
        doc.save(path)

    passed, stats = run_early_quality_check(str(path))
    assert passed
    assert stats["page_flags"] == {1: "no_text_layer"}
