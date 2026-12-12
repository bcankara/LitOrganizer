from litorganizer.core import pdf_renamer
from litorganizer.core.pdf_renamer import PDFProcessor
import pytest


@pytest.fixture(autouse=True)
def _fresh_gemini_session():
    pdf_renamer.gemini_client.reset_session()


def make(tmp_path, **kw):
    return PDFProcessor(directory=tmp_path, **kw)


def test_backup_name_collision_keeps_both(tmp_path, monkeypatch):
    p = make(tmp_path, create_backups=True)
    (p.backup_dir / "x.pdf").write_bytes(b"older-backup")
    src = tmp_path / "x.pdf"
    src.write_bytes(b"newer")
    target = p.named_article_dir
    assert p._move_to_fallback_dir(src, "Named.pdf", "Named", target, "Named Article")
    backups = sorted(f.read_bytes() for f in p.backup_dir.iterdir())
    assert backups == [b"newer", b"older-backup"]
    assert (target / "Named.pdf").read_bytes() == b"newer"
    assert not src.exists()


def test_fallback_move_collision(tmp_path):
    p = make(tmp_path, create_backups=False)
    p.named_article_dir.mkdir(parents=True, exist_ok=True)
    (p.named_article_dir / "Named.pdf").write_bytes(b"existing")
    src = tmp_path / "x.pdf"
    src.write_bytes(b"new")
    assert p._move_to_fallback_dir(src, "Named.pdf", "Named", p.named_article_dir, "Named Article")
    assert (p.named_article_dir / "Named.pdf").read_bytes() == b"existing"
    assert (p.named_article_dir / "Named_1.pdf").read_bytes() == b"new"


def test_fallback_backup_failure_leaves_original(tmp_path, monkeypatch):
    p = make(tmp_path, create_backups=True)
    src = tmp_path / "x.pdf"
    src.write_bytes(b"data")

    def boom(*a, **k):
        raise OSError("no space")
    monkeypatch.setattr(pdf_renamer, "safe_copy", boom)
    assert p._move_to_fallback_dir(src, "Named.pdf", "Named", p.named_article_dir, "Named Article") is None
    assert src.read_bytes() == b"data"
    assert not (p.named_article_dir / "Named.pdf").exists()


def test_move_to_problematic_collision_keeps_both(tmp_path):
    p = make(tmp_path, create_backups=False, move_problematic=True)
    (p.problematic_dir / "ERROR_Missing_DOI_a.pdf").write_bytes(b"first")
    src = tmp_path / "a.pdf"
    src.write_bytes(b"second")
    p._move_to_problematic(src, "Missing_DOI")
    assert not src.exists()
    assert (p.problematic_dir / "ERROR_Missing_DOI_a.pdf").read_bytes() == b"first"
    assert (p.problematic_dir / "ERROR_Missing_DOI_a_1.pdf").read_bytes() == b"second"


def _patch_pipeline(monkeypatch):
    monkeypatch.setattr(pdf_renamer, "extract_doi", lambda *a, **k: "10.1/x")
    monkeypatch.setattr(pdf_renamer, "has_sufficient_metadata", lambda m: True)


def test_process_file_backup_failure_leaves_file(tmp_path, monkeypatch):
    p = make(tmp_path, create_backups=True, move_problematic=True)
    _patch_pipeline(monkeypatch)
    meta = {"title": "T", "authors": [{"family": "Doe", "given": "J"}], "year": 2020, "journal": "J"}
    monkeypatch.setattr(pdf_renamer, "get_metadata_from_multiple_sources", lambda doi, config=None: meta)

    def boom(*a, **k):
        raise OSError("no space")
    monkeypatch.setattr(pdf_renamer, "safe_copy", boom)
    src = tmp_path / "a.pdf"
    src.write_bytes(b"data")
    assert p.process_file(src) is False
    assert src.read_bytes() == b"data"
    assert not list(p.problematic_dir.iterdir())
    assert not list(p.named_article_dir.glob("*")) if p.named_article_dir.exists() else True


def test_process_file_named_collision(tmp_path, monkeypatch):
    p = make(tmp_path, create_backups=False)
    _patch_pipeline(monkeypatch)
    meta = {"title": "T", "authors": [{"family": "Doe", "given": "J"}], "year": 2020, "journal": "J"}
    monkeypatch.setattr(pdf_renamer, "get_metadata_from_multiple_sources", lambda doi, config=None: meta)
    contents = []
    for i in range(2):
        s = tmp_path / f"in{i}.pdf"
        s.write_bytes(f"c{i}".encode())
        contents.append(f"c{i}".encode())
        assert p.process_file(s) is True
    got = sorted(f.read_bytes() for f in p.named_article_dir.iterdir())
    assert got == sorted(contents)


def _fallback_setup(tmp_path, monkeypatch, **kw):
    p = make(tmp_path, move_problematic=True,
             api_config={"gemini": {"enabled": True, "api_key": "k"}}, **kw)
    monkeypatch.setattr(pdf_renamer, "extract_doi", lambda *a, **k: None)
    gem = {"title": "A sufficiently long title here", "authors": [{"family": "Doe", "given": "J"}],
           "year": 2020, "journal": "J"}
    monkeypatch.setattr(pdf_renamer.gemini_client, "extract_metadata_with_gemini", lambda *a, **k: gem)
    monkeypatch.setattr(pdf_renamer, "search_crossref_by_title", lambda **k: dict(gem))
    src = tmp_path / "a.pdf"
    src.write_bytes(b"data")
    return p, src


def test_fallback_backup_failure_not_moved_to_problematic(tmp_path, monkeypatch):
    p, src = _fallback_setup(tmp_path, monkeypatch, create_backups=True)

    def boom(*a, **k):
        raise OSError("no space")
    monkeypatch.setattr(pdf_renamer, "safe_copy", boom)
    assert p.process_file(src) is False
    assert src.read_bytes() == b"data"
    assert not list(p.problematic_dir.iterdir())


def test_fallback_move_failure_not_moved_to_problematic(tmp_path, monkeypatch):
    p, src = _fallback_setup(tmp_path, monkeypatch, create_backups=False)

    def boom(*a, **k):
        raise OSError("denied")
    monkeypatch.setattr(pdf_renamer, "safe_move", boom)
    assert p.process_file(src) is False
    assert src.read_bytes() == b"data"
    assert not list(p.problematic_dir.iterdir())


def test_fallback_nothing_found_goes_to_problematic(tmp_path, monkeypatch):
    p, src = _fallback_setup(tmp_path, monkeypatch, create_backups=False)
    monkeypatch.setattr(pdf_renamer.gemini_client, "extract_metadata_with_gemini", lambda *a, **k: None)
    assert p.process_file(src) is False
    assert not src.exists()
    assert len(list(p.problematic_dir.iterdir())) == 1


def test_named_move_failure_leaves_file(tmp_path, monkeypatch):
    p = make(tmp_path, create_backups=False, move_problematic=True)
    _patch_pipeline(monkeypatch)
    meta = {"title": "T", "authors": [{"family": "Doe", "given": "J"}], "year": 2020, "journal": "J"}
    monkeypatch.setattr(pdf_renamer, "get_metadata_from_multiple_sources", lambda doi, config=None: meta)

    def boom(*a, **k):
        raise OSError("denied")
    monkeypatch.setattr(pdf_renamer, "safe_move", boom)
    src = tmp_path / "a.pdf"
    src.write_bytes(b"data")
    assert p.process_file(src) is False
    assert src.read_bytes() == b"data"
    assert not list(p.problematic_dir.iterdir())
