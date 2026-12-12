import requests

from litorganizer.core import pdf_renamer
from litorganizer.core.pdf_renamer import PDFProcessor
from litorganizer.utils import pdf_metadata_extractor as ext


class FakeResp:
    def __init__(self, status):
        self.status_code = status
        self.text = ""

    def json(self):
        return {}


def _setup(tmp_path, monkeypatch):
    p = PDFProcessor(directory=tmp_path, create_backups=False, move_problematic=True)
    monkeypatch.setattr(pdf_renamer, "extract_doi", lambda *a, **k: "10.1/x")
    cfg = {"openalex": {"enabled": True}, "crossref": {"enabled": True},
           "datacite": {"enabled": True}, "europepmc": {"enabled": True},
           "semantic_scholar": {"enabled": True}}
    monkeypatch.setattr(ext, "load_api_config", lambda *a, **k: cfg)
    src = tmp_path / "a.pdf"
    src.write_bytes(b"data")
    return p, src


def test_network_error_leaves_file_in_place(tmp_path, monkeypatch):
    p, src = _setup(tmp_path, monkeypatch)

    def down(*a, **k):
        raise requests.exceptions.ConnectionError("down")
    monkeypatch.setattr(ext.requests, "get", down)
    assert p.process_file(src) is False
    assert src.read_bytes() == b"data"
    assert not list(p.problematic_dir.iterdir())


def test_timeouts_and_5xx_are_transient(tmp_path, monkeypatch):
    p, src = _setup(tmp_path, monkeypatch)
    calls = []

    def flaky(*a, **k):
        calls.append(1)
        if len(calls) % 2:
            raise requests.exceptions.Timeout("slow")
        return FakeResp(503)
    monkeypatch.setattr(ext.requests, "get", flaky)
    try:
        ext.get_metadata_from_multiple_sources("10.1/x")
        assert False, "expected MetadataNetworkError"
    except ext.MetadataNetworkError:
        pass
    assert p.process_file(src) is False
    assert src.exists()


def test_404_everywhere_does_not_raise(tmp_path, monkeypatch):
    p, src = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(ext.requests, "get", lambda *a, **k: FakeResp(404))
    assert ext.get_metadata_from_multiple_sources("10.1/x") is None
    assert p.process_file(src) is False
    assert not src.exists()
    assert len(list(p.problematic_dir.iterdir())) == 1


def test_mixed_transient_and_404_does_not_raise(tmp_path, monkeypatch):
    p, src = _setup(tmp_path, monkeypatch)
    calls = []

    def mixed(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise requests.exceptions.ConnectionError("down")
        return FakeResp(404)
    monkeypatch.setattr(ext.requests, "get", mixed)
    assert ext.get_metadata_from_multiple_sources("10.1/x") is None
