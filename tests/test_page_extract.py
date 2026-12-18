"""extract_pages: each page asked for becomes a PDF of its own, carrying that page only."""

import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import fitz
import pytest

import page_extract
from page_extract import PageExtractError, extract_pages, extract_pages_from_s3, validate_pages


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
