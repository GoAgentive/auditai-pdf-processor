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
    assert stats["page_flags"] == {2: "scanned_image"}
    assert renders == [1, 4]
