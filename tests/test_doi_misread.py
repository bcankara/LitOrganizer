"""A DOI misread from interleaved lines must not name a file after the wrong record."""
import pymupdf
import pdfplumber
import pytest

from litorganizer.core import pdf_renamer
from litorganizer.core.pdf_renamer import PDFProcessor
from litorganizer.utils import pdf_metadata_extractor as ext

TITLE = "Perceived utilitarian and hedonic value and consumer psychological wellbeing"
BODY = ("This research explores the effect of perceived utilitarian and hedonic value on the "
        "psychological wellbeing of consumers. A survey of online shoppers was analysed with "
        "structural equation modelling. The results show that both kinds of value matter.")


def make_pdf(path, footer_gap=1.2):
    """First page with a title, a body and a footer whose two lines nearly overlap."""
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 80), TITLE[:40], fontsize=13)
    page.insert_text((72, 98), TITLE[40:], fontsize=13)
    y = 140
    for i in range(0, len(BODY), 80):
        page.insert_text((72, y), BODY[i:i + 80], fontsize=9)
        y += 12
    page.insert_text((360, 740), "DOI 10.1108/IMDS-02-2025-0141", fontsize=7)
    page.insert_text((415, 740 - footer_gap), "p-ISSN: 0263-5577", fontsize=7)
    doc.save(str(path))
    doc.close()
    return path


# ---------------------------------------------------------------------------
# reconcile_dois
# ---------------------------------------------------------------------------

def test_reconcile_takes_longer_pymupdf_doi_when_pdfplumber_cut_it():
    assert ext.reconcile_dois(["10.1108/im"], ["10.1108/imds-02-2025-0141"]) == "10.1108/imds-02-2025-0141"


def test_reconcile_keeps_pdfplumber_doi_confirmed_by_pymupdf():
    # PyMuPDF lists a reference DOI first; the article DOI is still in its text
    assert ext.reconcile_dois(["10.1/article", "10.2/ref"], ["10.2/ref", "10.1/article"]) == "10.1/article"


def test_reconcile_keeps_pdfplumber_doi_when_pymupdf_cut_it():
    assert ext.reconcile_dois(["10.1/abcdef"], ["10.1/abc"]) == "10.1/abcdef"


def test_reconcile_replaces_garbled_pdfplumber_doi():
    assert ext.reconcile_dois(["10.1108/imdsp--i0s2s-2n0"], ["10.1108/imds-02-2025-0141"]) \
        == "10.1108/imds-02-2025-0141"


def test_reconcile_with_one_side_empty():
    assert ext.reconcile_dois([], ["10.1/x"]) == "10.1/x"
    assert ext.reconcile_dois(["10.1/x"], []) == "10.1/x"
    assert ext.reconcile_dois([], []) is None


def test_find_doi_in_pages_unchanged_order():
    text = "see 10.9999/bare first, then DOI: 10.1234/labelled"
    assert ext.dois_in_text(text) == ["10.1234/labelled", "10.9999/bare"]
    assert ext.find_doi_in_pages(["", text]) == "10.1234/labelled"


# ---------------------------------------------------------------------------
# extract_doi on a real PDF
# ---------------------------------------------------------------------------

def test_extract_doi_reads_full_doi_from_interleaved_footer(tmp_path):
    pdf = make_pdf(tmp_path / "imds.pdf")
    with pdfplumber.open(pdf) as doc:
        plumber_dois = ext.dois_in_text(doc.pages[0].extract_text() or "")
    # Precondition: pdfplumber alone misreads this footer
    assert plumber_dois and plumber_dois[0] != "10.1108/imds-02-2025-0141"
    assert ext.extract_doi(pdf) == "10.1108/imds-02-2025-0141"


def test_extract_doi_clean_pdf_unchanged(tmp_path):
    pdf = make_pdf(tmp_path / "clean.pdf", footer_gap=20)
    assert ext.extract_doi(pdf) == "10.1108/imds-02-2025-0141"


# ---------------------------------------------------------------------------
# Title check
# ---------------------------------------------------------------------------

LONG_TEXT = ("Received 3 March 2025. " + "Lorem ipsum dolor sit amet consectetur. " * 8)


def test_title_in_text_ignores_spacing_hyphenation_and_markup():
    text = "Well-\nknown  para-\nsocial EFFECTS on­line\n" + LONG_TEXT
    assert ext.title_in_text("Well-known <i>parasocial</i> effects online", text) is True


def test_title_in_text_main_title_before_subtitle():
    text = "Trust in online shopping platforms\n" + LONG_TEXT
    assert ext.title_in_text("Trust in online shopping platforms: evidence from Turkey", text) is True


def test_title_in_text_rejects_other_work():
    text = TITLE + "\n" + BODY + LONG_TEXT
    assert ext.title_in_text("Deep learning for protein structure prediction", text) is False


def test_title_in_text_unknown_without_enough_text():
    assert ext.title_in_text("Some long enough title here", "short") is None
    assert ext.title_in_text("", LONG_TEXT) is None


def test_title_found_in_pdf(tmp_path):
    pdf = make_pdf(tmp_path / "t.pdf")
    assert ext.title_found_in_pdf(pdf, TITLE) is True
    assert ext.title_found_in_pdf(pdf, "Deep learning for protein structure prediction") is False


def test_title_found_in_pdf_unknown_for_unreadable_file(tmp_path):
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"not a pdf")
    assert ext.title_found_in_pdf(bad, TITLE) is None


# ---------------------------------------------------------------------------
# Container records (journal-level DOIs) are not articles
# ---------------------------------------------------------------------------

class Resp:
    def __init__(self, payload, status=200):
        self._payload, self.status_code = payload, status

    def json(self):
        return self._payload


def test_crossref_journal_record_is_ignored(monkeypatch):
    payload = {"message": {"type": "journal", "title": ["Industrial Management"], "DOI": "10.1108/im"}}
    monkeypatch.setattr(ext.requests, "get", lambda *a, **k: Resp(payload))
    assert ext.get_metadata_from_crossref("10.1108/im", {}) is None


def test_openalex_paratext_without_authors_is_ignored(monkeypatch):
    payload = {"type": "paratext", "title": "Industrial Management", "authorships": [],
               "publication_date": "2023-07-11"}
    monkeypatch.setattr(ext.requests, "get", lambda *a, **k: Resp(payload))
    assert ext.get_metadata_from_openalex("10.1108/im", {}) is None


def test_openalex_article_still_parsed(monkeypatch):
    payload = {"type": "article", "title": "T", "authorships": [{"author": {"display_name": "Ann Lee"}}],
               "publication_date": "2020-01-01"}
    monkeypatch.setattr(ext.requests, "get", lambda *a, **k: Resp(payload))
    assert ext.get_metadata_from_openalex("10.1/x", {})["title"] == "T"


# ---------------------------------------------------------------------------
# PDFProcessor: title mismatch -> not named after the wrong record
# ---------------------------------------------------------------------------

def _processor(tmp_path, **kw):
    kw.setdefault("create_backups", False)
    kw.setdefault("move_problematic", True)
    return PDFProcessor(directory=tmp_path, **kw)


def _meta(title):
    return {"title": title, "authors": [{"family": "Doe", "given": "J"}], "year": "2023",
            "journal": "J", "volume": "1", "issue": "", "pages": "", "doi": "10.1/x",
            "subjects": [], "category": "", "source": "crossref"}


@pytest.fixture(autouse=True)
def _fresh_gemini_session():
    pdf_renamer.gemini_client.reset_session()
    yield
    pdf_renamer.gemini_client.reset_session()


def test_title_mismatch_goes_to_unnamed(tmp_path, monkeypatch):
    src = tmp_path / "in"
    src.mkdir()
    make_pdf(src / "paper.pdf")
    monkeypatch.setattr(pdf_renamer, "extract_doi", lambda *a, **k: "10.1/x")
    monkeypatch.setattr(pdf_renamer, "get_metadata_from_multiple_sources",
                        lambda doi, config=None: _meta("Deep learning for protein structure prediction"))
    p = _processor(src)
    p.process_files()
    assert p.outcome_counts["unnamed_title_mismatch"] == 1
    assert p.outcome_counts["renamed_doi"] == 0
    assert [f.name for f in (src / "Unnamed Article").iterdir()] == ["ERROR_DOI_Title_Mismatch_paper.pdf"]


def test_title_mismatch_fallback_does_not_reuse_doi(tmp_path, monkeypatch):
    src = tmp_path / "in"
    src.mkdir()
    make_pdf(src / "paper.pdf")
    monkeypatch.setattr(pdf_renamer, "extract_doi", lambda *a, **k: "10.1/x")
    monkeypatch.setattr(pdf_renamer, "get_metadata_from_multiple_sources",
                        lambda doi, config=None: _meta("Deep learning for protein structure prediction"))
    seen = {}

    def fallback(self, file_path, ctx=None, known_doi=''):
        seen["known_doi"] = known_doi
        return False
    monkeypatch.setattr(PDFProcessor, "_process_doi_fallback", fallback)
    _processor(src).process_files()
    assert seen == {"known_doi": ""}


def test_matching_title_is_named(tmp_path, monkeypatch):
    src = tmp_path / "in"
    src.mkdir()
    make_pdf(src / "paper.pdf")
    monkeypatch.setattr(pdf_renamer, "extract_doi", lambda *a, **k: "10.1/x")
    monkeypatch.setattr(pdf_renamer, "get_metadata_from_multiple_sources",
                        lambda doi, config=None: _meta(TITLE))
    p = _processor(src)
    p.process_files()
    assert p.outcome_counts["renamed_doi"] == 1


# ---------------------------------------------------------------------------
# Review follow-ups: no new false results on correct files
# ---------------------------------------------------------------------------

def test_reconcile_ignores_word_glued_to_doi_by_pymupdf():
    # PyMuPDF glued the next line ("Received ...") to a DOI pdfplumber read correctly
    assert ext.reconcile_dois(["10.1016/j.x.2020.01.001"], ["10.1016/j.x.2020.01.001received"]) \
        == "10.1016/j.x.2020.01.001"


def test_extract_doi_ignores_word_glued_by_pymupdf(tmp_path):
    doc = pymupdf.open()
    page = doc.new_page()
    label = "DOI: 10.1016/j.x.2020.01.001"
    page.insert_text((50, 100), label, fontsize=9)
    width = pymupdf.get_text_length(label, fontsize=9)
    page.insert_text((50 + width, 106), "Received 5 May 2020", fontsize=9)
    pdf = tmp_path / "glued.pdf"
    doc.save(str(pdf))
    doc.close()
    assert ext.extract_doi(pdf) == "10.1016/j.x.2020.01.001"


@pytest.mark.parametrize("title, printed", [
    ("Consumer behaviour in digital markets", "Consumer behavior in digital markets"),
    ("Research and Development in firms", "Research & Development in firms"),
    ("Efficient training of deep networks", "Ecient training of deep networks"),  # ligature without text
    ("Fluid flow in porous media", "Fluid ow in porous media"),
])
def test_title_in_text_tolerates_small_differences(title, printed):
    assert ext.title_in_text(title, printed + "\n" + LONG_TEXT) is True


def test_title_in_text_cannot_judge_other_script():
    chinese = "基于深度学习的遥感图像目标检测方法研究 摘要：本文提出了一种基于卷积神经网络的方法。" * 6
    assert ext.title_in_text("Remote sensing object detection based on deep learning", chinese) is None


def test_title_in_text_cannot_judge_short_title():
    assert ext.title_in_text("Science & Society", "Science and Society\n" + LONG_TEXT) is None


def test_metadata_found_through_authors_when_title_is_translated(tmp_path):
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_textbox(pymupdf.Rect(72, 72, 540, 700),
                        "Über die Wirkung von Stickstoffdüngung auf den Ertrag von Winterweizen\n"
                        "Hans Müller und Peter Schmidt\nInstitut für Pflanzenbau, Universität Göttingen\n"
                        + "Zusammenfassung: In einem dreijährigen Feldversuch wurde der Einfluss steigender "
                          "Stickstoffgaben auf Ertrag und Qualität von Winterweizen untersucht. " * 3, fontsize=10)
    pdf = tmp_path / "de.pdf"
    doc.save(str(pdf))
    doc.close()
    english = "Effect of nitrogen fertilization on the yield of winter wheat"
    assert ext.title_found_in_pdf(pdf, english) is False
    assert ext.metadata_found_in_pdf(pdf, {"title": english,
                                           "authors": [{"family": "Müller", "given": "Hans"}]}) is True
    assert ext.metadata_found_in_pdf(pdf, {"title": english,
                                           "authors": [{"family": "Jumper", "given": "John"}]}) is False


def test_download_stamp_alone_is_not_text_to_judge_by():
    stamp = ("Downloaded from https://onlinelibrary.wiley.com/doi/10.1002/jez.1401230105 by Some University, "
             "Wiley Online Library on [13/12/2026]. See the Terms and Conditions "
             "(https://onlinelibrary.wiley.com/terms-and-conditions) on Wiley Online Library for rules of use\n")
    assert ext.title_in_text("Studies on the development of the chick embryo in vitro", stamp * 5) is None
