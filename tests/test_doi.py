"""DOI normalization and extraction (no network)."""
import pytest

from litorganizer.utils import pdf_metadata_extractor as ext
from litorganizer.utils.pdf_metadata_extractor import (
    PDFEncryptedError, PDFReadError, extract_doi, find_doi_in_pages, normalize_doi,
)


def make_pdf(path, pages):
    """Write a minimal text PDF with one page per string in ``pages``."""
    objs = []
    n = len(pages)
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(n))
    objs.append("<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(f"<< /Type /Pages /Kids [{kids}] /Count {n} >>")
    for i, text in enumerate(pages):
        content_id = 4 + 2 * i
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {content_id} 0 R "
                    f"/Resources << /Font << /F1 {3 + 2 * n} 0 R >> >> >>")
        stream = f"BT /F1 12 Tf 50 700 Td ({text}) Tj ET"
        objs.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
    objs.append("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out = b"%PDF-1.4\n"
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{body}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    path.write_bytes(out)
    return path


@pytest.mark.parametrize("raw,expected", [
    ("doi:10.1016/J.Cell.2020.01.001", "10.1016/j.cell.2020.01.001"),
    ("DOI: 10.1000/ABC", "10.1000/abc"),
    ("https://doi.org/10.1000/abc", "10.1000/abc"),
    ("http://dx.doi.org/10.1000/abc", "10.1000/abc"),
    ("doi.org/10.1000/abc", "10.1000/abc"),
    ("  10.1000/abc.  ", "10.1000/abc"),
    ("10.1000/abc,", "10.1000/abc"),
    ("10.1000/abc;", "10.1000/abc"),
    ("10.1000/abc:", "10.1000/abc"),
    ("10.1000/abc)", "10.1000/abc"),          # unbalanced ) is trimmed
    ("10.1000/abc]", "10.1000/abc"),          # unbalanced ] is trimmed
    ("10.1000/abc(1)", "10.1000/abc(1)"),     # balanced parentheses are kept
    ("10.1000/abc(1).", "10.1000/abc(1)"),
    ("", ""),
    (None, ""),
])
def test_normalize_doi(raw, expected):
    assert normalize_doi(raw) == expected


def test_normalize_doi_stacked_prefix():
    assert normalize_doi("doi: https://doi.org/10.1000/abc") == "10.1000/abc"


def test_find_doi_prefers_labelled_then_earliest_position():
    text = "Intro 10.1111/first and later doi.org/10.2222/second"
    # labelled form beats bare form on the same page
    assert find_doi_in_pages([text]) == "10.2222/second"
    assert find_doi_in_pages(["see 10.1111/first, then 10.2222/second"]) == "10.1111/first"


def test_find_doi_prefers_first_page():
    assert find_doi_in_pages(["no doi here", "DOI: 10.3333/p2", ""]) == "10.3333/p2"
    assert find_doi_in_pages(["10.1111/p1", "DOI: 10.3333/p2"]) == "10.1111/p1"


def test_find_doi_uses_capture_group_not_prefix():
    assert find_doi_in_pages(["https://doi.org/10.1016/j.x.2020.01.001."]) == "10.1016/j.x.2020.01.001"
    assert find_doi_in_pages(["DOI:10.1016/j.x.2020"]) == "10.1016/j.x.2020"


def test_find_doi_ignores_glued_prefix_and_empty():
    assert find_doi_in_pages(["abc10.1234/xyz"]) is None
    assert find_doi_in_pages([]) is None
    assert find_doi_in_pages(["", None]) is None


def test_extract_doi_from_pdf(tmp_path):
    pdf = make_pdf(tmp_path / "a.pdf", ["Some title  https://doi.org/10.5555/TEST.123."])
    assert extract_doi(pdf) == "10.5555/test.123"


def test_extract_doi_none_when_read_but_absent(tmp_path):
    pdf = make_pdf(tmp_path / "a.pdf", ["Just text, no identifier"])
    assert extract_doi(pdf) is None


def test_extract_doi_corrupt_raises(tmp_path):
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"this is not a pdf at all")
    with pytest.raises(PDFReadError):
        extract_doi(bad)


def test_extract_doi_missing_file_raises(tmp_path):
    with pytest.raises(PDFReadError):
        extract_doi(tmp_path / "missing.pdf")


def test_extract_doi_encrypted_raises(tmp_path, monkeypatch):
    from pdfminer.pdfdocument import PDFPasswordIncorrect

    def boom(*a, **k):
        raise PDFPasswordIncorrect()
    monkeypatch.setattr(ext.pdfplumber, "open", boom)
    with pytest.raises(PDFEncryptedError):
        extract_doi(tmp_path / "x.pdf")


def test_extract_doi_metadata_doi_is_normalized(tmp_path, monkeypatch):
    class FakePdf:
        metadata = {"doi": "doi:10.1000/ABC."}
        pages = []

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(ext.pdfplumber, "open", lambda *a, **k: FakePdf())
    assert extract_doi(tmp_path / "x.pdf") == "10.1000/abc"


def test_doi_is_url_encoded_in_api_urls(monkeypatch):
    seen = []

    class Resp:
        status_code = 404

        def json(self):
            return {}

    def fake_get(url, *a, **k):
        seen.append(url)
        return Resp()
    monkeypatch.setattr(ext.requests, "get", fake_get)
    cfg = {"scopus": {"enabled": True, "api_key": "k"}, "semantic_scholar": {"enabled": True},
           "openalex": {"enabled": True}, "unpaywall": {"enabled": True, "email": "a@b.c"}}
    doi = "10.1002/(sici)1097?x#y z"
    ext.get_metadata_from_crossref(doi, cfg)
    ext.get_metadata_from_openalex(doi, cfg)
    ext.get_metadata_from_datacite(doi, cfg)
    ext.get_metadata_from_scopus(doi, cfg)
    ext.get_metadata_from_semantic_scholar(doi, cfg)
    ext.get_metadata_from_unpaywall(doi, cfg)
    assert len(seen) == 6
    for url in seen:
        assert " " not in url and "#" not in url and "?" not in url
        assert "10.1002/%28sici%29" in url


def test_extract_doi_wrapped_encryption_error(tmp_path, monkeypatch):
    """pdfplumber >= 0.11 wraps pdfminer errors in PdfminerException."""
    from pdfminer.pdfdocument import PDFPasswordIncorrect

    class PdfminerException(Exception):
        pass

    def boom(*a, **k):
        raise PdfminerException(PDFPasswordIncorrect())
    monkeypatch.setattr(ext.pdfplumber, "open", boom)
    with pytest.raises(PDFEncryptedError):
        extract_doi(tmp_path / "x.pdf")


def test_extract_doi_permission_error_is_access_error(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise PermissionError("locked")
    monkeypatch.setattr(ext.pdfplumber, "open", boom)
    with pytest.raises(ext.PDFAccessError):
        extract_doi(tmp_path / "x.pdf")


def test_families_overlap_non_latin_scripts():
    f = lambda n: [{"family": n, "given": ""}]
    assert not ext._families_overlap(f("Иванов"), f("Петров"))
    assert ext._families_overlap(f("Иванов"), f("Иванов"))
    assert not ext._families_overlap(f("李"), f("王"))
    # different scripts cannot be compared: no contradiction
    assert ext._families_overlap(f("Иванов"), f("Ivanov"))
    assert ext._families_overlap(f("Şahin"), f("Sahin"))
