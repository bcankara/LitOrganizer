"""End-to-end PDFProcessor flow tests (no network; metadata/Gemini are monkeypatched)."""
import threading

import pytest

from litorganizer.core import pdf_renamer
from litorganizer.core.pdf_renamer import PDFProcessor, fit_filename_to_path
from litorganizer.utils import pdf_metadata_extractor as ext

GEM_CFG = {"gemini": {"enabled": True, "api_key": "real-key", "model": "gemini-x"}}


@pytest.fixture(autouse=True)
def _fresh_gemini_session():
    pdf_renamer.gemini_client.reset_session()
    yield
    pdf_renamer.gemini_client.reset_session()


def make(tmp_path, **kw):
    kw.setdefault("create_backups", False)
    kw.setdefault("move_problematic", True)
    return PDFProcessor(directory=tmp_path, **kw)


def pdf(tmp_path, name="a.pdf", data=b"data"):
    p = tmp_path / name
    p.write_bytes(data)
    return p


def crossref_meta(**over):
    m = {
        "title": "A Study of Things",
        "authors": [{"family": "van der Berg", "given": "Anna"}, {"family": "Doe", "given": "J"}],
        "year": "2020", "journal": "Nature", "volume": "1", "issue": "2", "pages": "1-9",
        "doi": "10.1/abc", "subjects": ["Biology", "Zoology"], "category": "Biology",
        "source": "crossref",
    }
    m.update(over)
    return m


def gem_meta():
    return {"title": "A sufficiently long Gemini title", "authors": [{"family": "Smith", "given": "Sam"}],
            "year": "2019", "journal": "", "subjects": [], "category": "", "doi": "", "source": "gemini_ai"}


def patch_doi(monkeypatch, doi="10.1/abc"):
    monkeypatch.setattr(pdf_renamer, "extract_doi", lambda *a, **k: doi)


def patch_meta(monkeypatch, meta):
    monkeypatch.setattr(pdf_renamer, "get_metadata_from_multiple_sources", lambda doi, config=None: meta)


def files(d):
    return sorted(f.name for f in d.iterdir()) if d.exists() else []


def test_doi_insufficient_metadata_uses_content_fallback(tmp_path, monkeypatch):
    p = make(tmp_path, api_config=GEM_CFG)
    patch_doi(monkeypatch)
    patch_meta(monkeypatch, {"title": "", "authors": [], "year": ""})
    calls = []

    def gem(path, key, model=None, **kwargs):
        calls.append((key, model))
        return gem_meta()
    monkeypatch.setattr(pdf_renamer.gemini_client, "extract_metadata_with_gemini", gem)
    monkeypatch.setattr(pdf_renamer, "search_crossref_by_title", lambda **k: None)
    src = pdf(tmp_path)
    assert p.process_file(src) is True
    assert calls == [("real-key", "gemini-x")]
    assert files(p.named_article_dir) == ["(Smith, 2019) - A sufficiently long Gemini title.pdf"]
    assert p.outcome_counts["renamed_fallback_ai"] == 1
    assert (p.renamed_count, p.problematic_count, p.skipped_count, p.processed_count) == (1, 0, 0, 1)


def test_doi_insufficient_and_fallback_fails_goes_to_unnamed(tmp_path, monkeypatch):
    p = make(tmp_path, api_config=GEM_CFG)
    patch_doi(monkeypatch)
    patch_meta(monkeypatch, None)
    monkeypatch.setattr(pdf_renamer.gemini_client, "extract_metadata_with_gemini", lambda *a, **k: None)
    src = pdf(tmp_path)
    assert p.process_file(src) is False
    assert files(p.problematic_dir) == ["ERROR_Insufficient_Metadata_a.pdf"]
    assert p.outcome_counts["unnamed_insufficient"] == 1 and p.problematic_count == 1


def test_network_error_stays_in_place_and_skips_gemini(tmp_path, monkeypatch):
    import requests
    p = make(tmp_path, api_config=GEM_CFG)
    patch_doi(monkeypatch)

    def down(doi, config=None):
        raise requests.exceptions.ConnectionError("down")
    monkeypatch.setattr(pdf_renamer, "get_metadata_from_multiple_sources", down)
    called = []
    monkeypatch.setattr(pdf_renamer.gemini_client, "extract_metadata_with_gemini",
                        lambda *a, **k: called.append(1))
    src = pdf(tmp_path)
    assert p.process_file(src) is False
    assert src.exists() and not called and files(p.problematic_dir) == []
    assert p.outcome_counts["skipped_network"] == 1 and p.skipped_count == 1 and p.problematic_count == 0


@pytest.mark.parametrize("exc_name,tag,outcome", [
    ("PDFEncryptedError", "ERROR_Encrypted_", "error_encrypted"),
    ("PDFReadError", "ERROR_PDF_Read_", "error_pdf_read"),
])
def test_unreadable_pdfs_go_to_unnamed_without_gemini(tmp_path, monkeypatch, exc_name, tag, outcome):
    p = make(tmp_path, api_config=GEM_CFG)

    def boom(*a, **k):
        raise getattr(ext, exc_name)("x")
    monkeypatch.setattr(pdf_renamer, "extract_doi", boom)
    called = []
    monkeypatch.setattr(pdf_renamer.gemini_client, "extract_metadata_with_gemini",
                        lambda *a, **k: called.append(1))
    src = pdf(tmp_path)
    assert p.process_file(src) is False
    assert not called and not src.exists()
    assert files(p.problematic_dir) == [tag + "a.pdf"]
    assert p.outcome_counts[outcome] == 1 and p.problematic_count == 1


def test_gemini_not_called_without_key_or_when_disabled(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(pdf_renamer.gemini_client, "extract_metadata_with_gemini",
                        lambda *a, **k: called.append(1))
    patch_doi(monkeypatch, None)
    for cfg in ({"gemini": {"enabled": True, "api_key": ""}},
                {"gemini": {"enabled": True, "api_key": "YOUR_GEMINI_API_KEY"}},
                {"gemini": {"enabled": False, "api_key": "k"}}):
        p = make(tmp_path, api_config=cfg)
        assert p.process_file(pdf(tmp_path)) is False
    # client reports disabled
    monkeypatch.setattr(pdf_renamer.gemini_client, "get_status",
                        lambda: {"active_model": None, "disabled_reason": "bad key", "fallback_used": False})
    p = make(tmp_path, api_config=GEM_CFG)
    assert p.process_file(pdf(tmp_path)) is False
    assert not called


def test_stop_skips_files_without_problematic(tmp_path, monkeypatch):
    p = make(tmp_path)
    patch_doi(monkeypatch)
    patch_meta(monkeypatch, crossref_meta())
    stop = {"v": False}
    p.should_stop = lambda: stop["v"]
    a, b, c = pdf(tmp_path, "a.pdf", b"a"), pdf(tmp_path, "b.pdf", b"b"), pdf(tmp_path, "c.pdf", b"c")
    assert p.process_file(a) is True
    stop["v"] = True
    assert p.process_file(b) is False and p.process_file(c) is False
    assert b.exists() and c.exists() and files(p.problematic_dir) == []
    assert p.outcome_counts["skipped_stopped"] == 2
    assert (p.renamed_count, p.problematic_count, p.skipped_count, p.processed_count) == (1, 0, 2, 3)


def test_process_files_case_insensitive_and_counts(tmp_path, monkeypatch):
    p = make(tmp_path)
    patch_doi(monkeypatch)
    patch_meta(monkeypatch, crossref_meta())
    for i, n in enumerate(["a.pdf", "b.PDF", "c.Pdf"]):
        pdf(tmp_path, n, f"c{i}".encode())
    (tmp_path / "notes.txt").write_text("x")
    assert p.process_files() is True
    assert p.processed_count == 3 and p.renamed_count == 3
    assert p.outcome_counts["renamed_doi"] == 3
    assert len(files(p.named_article_dir)) == 3
    assert (tmp_path / "notes.txt").exists()


def test_process_files_stop_midway(tmp_path, monkeypatch):
    p = make(tmp_path, max_workers=1)
    patch_doi(monkeypatch)
    patch_meta(monkeypatch, crossref_meta())
    for i in range(4):
        pdf(tmp_path, f"f{i}.pdf", f"c{i}".encode())
    seen = []
    orig = p._name_from_metadata

    def counting(*a, **k):
        seen.append(1)
        orig(*a, **k)
    p._name_from_metadata = counting
    p.should_stop = lambda: len(seen) >= 2
    p.process_files()
    assert p.renamed_count == 2 and p.skipped_count == 2 and p.problematic_count == 0
    assert p.processed_count == 4
    assert p.outcome_counts["skipped_stopped"] == 2


def test_author_dicts_strings_and_missing_author(tmp_path):
    p = make(tmp_path)
    assert p.format_citation(crossref_meta()) == "(van der Berg, 2020)"
    assert p.format_citation({"authors": ["Jane Smith"], "year": "2021"}) == "(Smith, 2021)"
    assert p.format_citation({"authors": [], "year": "2021"}) == "(Unknown, 2021)"
    assert p.format_citation({"authors": [{"family": "", "given": "X"}], "year": ""}) == "(Unknown, n.d.)"


def test_categorize_by_author_with_crossref_metadata_and_references(tmp_path, monkeypatch):
    opts = {"by_author": True, "by_subject": True, "by_journal": True, "by_year": True}
    p = make(tmp_path, categorize_options=opts, create_references=True)
    patch_doi(monkeypatch)
    patch_meta(monkeypatch, crossref_meta())
    assert p.process_file(pdf(tmp_path)) is True
    cat = p.categorized_dir
    assert files(cat / "by_author" / "van der Berg") == ["(van der Berg, 2020) - A Study of Things.pdf"]
    assert files(cat / "by_subject" / "Biology")
    assert files(cat / "by_journal" / "Nature") and files(cat / "by_year" / "2020")
    assert p.category_counts["author"] == {"van der Berg": 1}
    assert p.categorized_file_count["subject"] == 1
    assert len(p.references) == 1
    ref = p.references[0]
    assert ref["author"] == "van der Berg" and ref["subject"] == "Biology" and ref["doi"] == "10.1/abc"
    assert not (cat / "by_author" / "van der Berg" / "references.txt").exists()  # no per-file call
    p.write_references_file()
    assert (tmp_path / "references.txt").exists()
    assert (cat / "by_subject" / "Biology" / "references.txt").exists()


def test_fallback_named_files_are_categorized_and_referenced(tmp_path, monkeypatch):
    opts = {"by_author": True}
    p = make(tmp_path, api_config=GEM_CFG, categorize_options=opts, create_references=True)
    patch_doi(monkeypatch, None)
    monkeypatch.setattr(pdf_renamer.gemini_client, "extract_metadata_with_gemini", lambda *a, **k: gem_meta())
    monkeypatch.setattr(pdf_renamer, "search_crossref_by_title", lambda **k: None)
    assert p.process_file(pdf(tmp_path)) is True
    assert files(p.categorized_dir / "by_author" / "Smith")
    assert [r["author"] for r in p.references] == ["Smith"]
    assert p.outcome_counts["renamed_fallback_ai"] == 1


def test_api_matched_fallback_goes_to_named_article(tmp_path, monkeypatch):
    p = make(tmp_path, api_config=GEM_CFG, create_references=True)
    patch_doi(monkeypatch, None)
    monkeypatch.setattr(pdf_renamer.gemini_client, "extract_metadata_with_gemini", lambda *a, **k: gem_meta())
    monkeypatch.setattr(pdf_renamer, "search_crossref_by_title", lambda **k: crossref_meta(title="Matched Title Here"))
    assert p.process_file(pdf(tmp_path)) is True
    assert files(p.named_article_dir) == ["(van der Berg, 2020) - Matched Title Here.pdf"]
    assert p.outcome_counts["renamed_fallback_api"] == 1 and len(p.references) == 1
    assert not (tmp_path / "API Matched Article").exists()


def test_separate_ai_folder(tmp_path, monkeypatch):
    p = make(tmp_path, api_config=GEM_CFG, separate_ai_folder=True)
    patch_doi(monkeypatch, None)
    monkeypatch.setattr(pdf_renamer.gemini_client, "extract_metadata_with_gemini", lambda *a, **k: gem_meta())
    monkeypatch.setattr(pdf_renamer, "search_crossref_by_title", lambda **k: None)
    assert p.process_file(pdf(tmp_path)) is True
    assert len(files(p.ai_named_dir)) == 1


def test_gemini_status_authors_are_display_strings(tmp_path, monkeypatch):
    events = []
    p = make(tmp_path, api_config=GEM_CFG)
    p.event_callback = lambda name, data: events.append((name, data))
    patch_doi(monkeypatch, None)
    monkeypatch.setattr(pdf_renamer.gemini_client, "extract_metadata_with_gemini", lambda *a, **k: gem_meta())
    monkeypatch.setattr(pdf_renamer, "search_crossref_by_title", lambda **k: None)
    p.process_file(pdf(tmp_path))
    success = [d for n, d in events if d["status"] == "success"][0]
    assert success["authors"] == ["Sam Smith"]


def test_categorize_failure_after_move_still_counts_renamed(tmp_path, monkeypatch):
    p = make(tmp_path, categorize_options={"by_year": True}, create_references=True)
    patch_doi(monkeypatch)
    patch_meta(monkeypatch, crossref_meta())

    def boom(*a, **k):
        raise RuntimeError("categorize broke")
    monkeypatch.setattr(p, "categorize_file", boom)
    moved_calls = []
    monkeypatch.setattr(p, "_move_to_problematic", lambda *a, **k: moved_calls.append(a))
    src = pdf(tmp_path)
    assert p.process_file(src) is True
    assert not moved_calls and len(files(p.named_article_dir)) == 1
    assert p.renamed_count == 1 and len(p.references) == 1


def test_catch_all_never_moves_already_moved_file(tmp_path, monkeypatch):
    p = make(tmp_path)
    patch_doi(monkeypatch)
    patch_meta(monkeypatch, crossref_meta())

    def boom(*a, **k):
        raise RuntimeError("late failure")
    monkeypatch.setattr(p, "_post_move", boom)
    assert p.process_file(pdf(tmp_path)) is True
    assert files(p.problematic_dir) == [] and len(files(p.named_article_dir)) == 1
    assert p.renamed_count == 1 and p.problematic_count == 0


def test_catch_all_moves_unprocessed_file(tmp_path, monkeypatch):
    p = make(tmp_path)
    patch_doi(monkeypatch)

    def boom(doi, config=None):
        raise RuntimeError("early")
    monkeypatch.setattr(pdf_renamer, "get_metadata_from_multiple_sources", boom)
    assert p.process_file(pdf(tmp_path)) is False
    assert files(p.problematic_dir) == ["ERROR_Metadata_Fetch_Error_a.pdf"]
    assert p.outcome_counts["error_other"] == 1


def test_counters_threadsafe(tmp_path):
    p = make(tmp_path)

    def work():
        for _ in range(500):
            p._record("renamed_doi")
            p._record("skipped_network")
            p._record("error_other")
    threads = [threading.Thread(target=work) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert p.renamed_count == p.skipped_count == p.problematic_count == 4000
    assert p.processed_count == 12000


def test_long_names_fit_path_budget(tmp_path, monkeypatch):
    deep = tmp_path / ("d" * 25) / ("e" * 25)
    deep.mkdir(parents=True)
    p = PDFProcessor(directory=deep, create_backups=False, move_problematic=True)
    patch_doi(monkeypatch)
    patch_meta(monkeypatch, crossref_meta(title="T" * 300))
    assert p.process_file(pdf(deep)) is True
    out = list(p.named_article_dir.iterdir())[0]
    assert len(str(out)) <= 240 and out.suffix == ".pdf"

    long_name = "q" * 200 + ".pdf"
    src = pdf(deep, long_name)
    p._move_to_problematic(src, "Missing_DOI")
    moved = [f for f in p.problematic_dir.iterdir()][0]
    assert moved.name.startswith("ERROR_Missing_DOI_") and moved.suffix == ".pdf"
    assert len(str(moved)) <= 240


def test_fit_filename_to_path_unit(tmp_path):
    d = "x" * 100
    assert fit_filename_to_path(d, "short.pdf") == "short.pdf"
    out = fit_filename_to_path(d, "n" * 300 + ".pdf")
    assert out.endswith(".pdf") and len(d) + 1 + len(out) <= 240


def test_category_folder_names_capped_and_reserved(tmp_path, monkeypatch):
    p = make(tmp_path, categorize_options={"by_journal": True})
    patch_doi(monkeypatch)
    patch_meta(monkeypatch, crossref_meta(journal="J" * 300))
    assert p.process_file(pdf(tmp_path)) is True
    folders = [f.name for f in (p.categorized_dir / "by_journal").iterdir()]
    assert len(folders) == 1 and len(folders[0]) == 100
    assert p._folder_name("CON") == "_CON"


def test_reserved_name_title_is_safe(tmp_path):
    p = make(tmp_path)
    assert p.format_filename("(Doe, 2020)", "CON") == "(Doe, 2020) - CON"
    assert p.format_filename("(Doe, 2020)", "x" * 100).endswith("...")


def test_xlsx_formula_cells_are_escaped(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    p = make(tmp_path)
    refs = [{"reference": "=cmd|' /C calc'!A0", "filename": "+f.pdf", "doi": "@x", "author": "-Evil",
             "journal": "", "year": "2020", "subject": ""},
            {"reference": "Plain ref", "filename": "g.pdf", "doi": "10.1/x", "author": "Doe",
             "journal": "", "year": "2020", "subject": ""}]
    p._create_reference_files(tmp_path, refs, "t")
    ws = openpyxl.load_workbook(tmp_path / "references.xlsx").active
    row = [c.value for c in ws[2]]
    assert row == ["'@x", "'-Evil", "'+f.pdf", "'=cmd|' /C calc'!A0"]
    assert all(c.data_type != "f" for c in ws[2])
    assert [c.value for c in ws[3]] == ["10.1/x", "Doe", "g.pdf", "Plain ref"]


def test_fit_filename_limits_bytes():
    from litorganizer.core.pdf_renamer import fit_filename_to_path, MAX_NAME_BYTES
    name = "(" + "李" * 5 + ", 2020) - " + "中" * 80 + ".pdf"
    fitted = fit_filename_to_path("/tmp/x", name)
    assert len(fitted.encode("utf-8")) <= MAX_NAME_BYTES
    assert fitted.endswith(".pdf")


def test_gemini_transient_error_leaves_file_in_place(tmp_path, monkeypatch):
    p = make(tmp_path, api_config=GEM_CFG)
    patch_doi(monkeypatch, None)
    seen = []

    def busy(*a, **k):
        seen.append(k.get("raise_transient"))
        raise pdf_renamer.gemini_client.GeminiQuotaError("429 quota")
    monkeypatch.setattr(pdf_renamer.gemini_client, "extract_metadata_with_gemini", busy)
    src = pdf(tmp_path)
    assert p.process_file(src) is False
    assert seen == [True]
    assert src.exists()
    assert files(p.problematic_dir) == []
    assert p.outcome_counts["skipped_network"] == 1
    assert (p.renamed_count, p.problematic_count, p.skipped_count) == (0, 0, 1)
