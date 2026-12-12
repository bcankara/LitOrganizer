"""Tests for litorganizer/utils/gemini_client.py (no network)."""
import json

import pytest
import requests

from litorganizer.utils import gemini_client as gc

KEY = "AIzaSyTESTKEY1234567890abcdefghijkl"


class FakeResp:
    def __init__(self, status=200, data=None, text=None, headers=None):
        self.status_code = status
        self._data = data if data is not None else {}
        self.text = text if text is not None else json.dumps(self._data)
        self.headers = headers or {}

    def json(self):
        return self._data


def model(name, methods=("generateContent",)):
    return {"name": "models/" + name, "displayName": name,
            "supportedGenerationMethods": list(methods),
            "inputTokenLimit": 1000, "outputTokenLimit": 100}


def gen_resp(obj, extra_parts=None, finish="STOP"):
    parts = list(extra_parts or []) + [{"text": json.dumps(obj)}]
    return FakeResp(200, {"candidates": [{"content": {"parts": parts}, "finishReason": finish}]})


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    gc.reset_session()
    gc._next_start = 0.0
    monkeypatch.setattr(gc.time, "sleep", lambda s: None)
    monkeypatch.setattr(gc, "_read_pdf_text", lambda p: "x" * 200)
    yield
    gc.reset_session()


LISTING = {"models": [
    model("gemini-2.0-flash"), model("gemini-2.5-flash"), model("gemini-2.5-flash-lite"),
    model("gemini-3-flash-preview"), model("gemini-2.5-pro"),
    model("gemini-embedding-001", ("embedContent",)), model("gemini-2.5-flash-image"),
    model("gemini-2.5-flash-preview-tts"), model("gemma-3-27b"),
    model("gemini-1.5-flash", ("countTokens",)),
]}


def test_list_filters_and_sorts_default(monkeypatch):
    calls = []

    def fake_get(url, headers=None, params=None, timeout=None):
        calls.append((url, headers, params))
        return FakeResp(200, LISTING)

    monkeypatch.setattr(gc.requests, "get", fake_get)
    ids = [m["id"] for m in gc.list_gemini_models(KEY)]
    assert ids == ["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash"]
    assert all(m["recommended"] for m in gc.list_gemini_models(KEY))
    url, headers, params = calls[0]
    assert KEY not in url and "key=" not in url
    assert headers["x-goog-api-key"] == KEY
    assert params["pageSize"] == 1000


def test_list_include_all(monkeypatch):
    monkeypatch.setattr(gc.requests, "get", lambda *a, **k: FakeResp(200, LISTING))
    models = gc.list_gemini_models(KEY, include_all=True)
    ids = [m["id"] for m in models]
    assert "gemini-2.5-pro" in ids and "gemini-3-flash-preview" in ids
    for bad in ("embedding", "image", "tts"):
        assert not any(bad in i for i in ids)
    assert "gemma-3-27b" not in ids and "gemini-1.5-flash" not in ids
    assert ids[0] == "gemini-3-flash-preview"
    rec = {m["id"]: m["recommended"] for m in models}
    assert rec["gemini-2.5-flash"] and not rec["gemini-2.5-pro"]


def test_list_pagination(monkeypatch):
    seen = []

    def fake_get(url, headers=None, params=None, timeout=None):
        seen.append(dict(params))
        if "pageToken" not in params:
            return FakeResp(200, {"models": [model("gemini-2.0-flash")], "nextPageToken": "T2"})
        return FakeResp(200, {"models": [model("gemini-2.5-flash")]})

    monkeypatch.setattr(gc.requests, "get", fake_get)
    ids = [m["id"] for m in gc.list_gemini_models(KEY)]
    assert ids == ["gemini-2.5-flash", "gemini-2.0-flash"]
    assert seen[1]["pageToken"] == "T2"


@pytest.mark.parametrize("resp,exc", [
    (FakeResp(400, text='{"error":{"message":"API key not valid. Please pass"}}'), gc.GeminiAuthError),
    (FakeResp(401), gc.GeminiAuthError),
    (FakeResp(403), gc.GeminiAuthError),
    (FakeResp(429), gc.GeminiQuotaError),
    (FakeResp(503), gc.GeminiQuotaError),
    (FakeResp(500), gc.GeminiError),
])
def test_list_error_mapping(monkeypatch, resp, exc):
    monkeypatch.setattr(gc.requests, "get", lambda *a, **k: resp)
    with pytest.raises(exc):
        gc.list_gemini_models(KEY)


@pytest.mark.parametrize("err", [requests.exceptions.ConnectionError("boom"),
                                 requests.exceptions.Timeout("slow")])
def test_list_network_errors(monkeypatch, err):
    def fake_get(*a, **k):
        raise err
    monkeypatch.setattr(gc.requests, "get", fake_get)
    with pytest.raises(gc.GeminiNetworkError):
        gc.list_gemini_models(KEY)


def test_error_message_masks_key(monkeypatch):
    monkeypatch.setattr(gc.requests, "get",
                        lambda *a, **k: FakeResp(403, text="bad key " + KEY))
    with pytest.raises(gc.GeminiAuthError) as ei:
        gc.list_gemini_models(KEY)
    assert KEY not in str(ei.value)


def test_choose_default_model():
    def m(*ids):
        return [{"id": i} for i in ids]
    assert gc.choose_default_model(m("gemini-2.0-flash", "gemini-2.5-flash", "gemini-2.5-flash-lite")) == "gemini-2.5-flash"
    assert gc.choose_default_model(m("gemini-3-flash-preview", "gemini-2.5-flash")) == "gemini-2.5-flash"
    assert gc.choose_default_model(m("gemini-2.0-flash-lite", "gemini-2.5-flash-lite")) == "gemini-2.5-flash-lite"
    assert gc.choose_default_model(m("gemini-flash-latest", "gemini-2.5-pro", "gemini-3-flash-exp")) is None
    assert gc.choose_default_model([]) is None
    assert gc.choose_default_model(m("gemini-10-flash", "gemini-9-flash")) == "gemini-10-flash"


def test_extract_success_authors_and_header(monkeypatch):
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append((url, headers, json))
        return gen_resp({"title": "A Title", "year": 2020,
                         "authors": [{"family": "Smith", "given": "John"}, "Jane Q Doe",
                                     "Roe, Rich", {"family": "", "given": "X"}]})

    monkeypatch.setattr(gc.requests, "post", fake_post)
    r = gc.extract_metadata_with_gemini("x.pdf", KEY, "gemini-2.5-flash")
    assert r["title"] == "A Title" and r["year"] == "2020" and r["source"] == "gemini_ai"
    assert r["authors"] == [{"family": "Smith", "given": "John"},
                            {"family": "Doe", "given": "Jane Q"},
                            {"family": "Roe", "given": "Rich"}]
    for k in ("journal", "volume", "issue", "pages", "category", "doi"):
        assert r[k] == ""
    assert r["subjects"] == []
    url, headers, body = calls[0]
    assert KEY not in url and "key=" not in url
    assert headers["x-goog-api-key"] == KEY
    cfg = body["generationConfig"]
    assert cfg["maxOutputTokens"] == 2048 and cfg["temperature"] == 0.1
    assert cfg["responseMimeType"] == "application/json" and "responseSchema" in cfg
    assert url.endswith("/models/gemini-2.5-flash:generateContent")


def test_thought_parts_skipped_and_fences(monkeypatch):
    resp = FakeResp(200, {"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [
        {"text": "thinking {not json", "thought": True},
        {"text": "```json\n{\"title\": \"T\", \"authors\": [], \"year\": \"1999\"}\n```"}]}}]})
    monkeypatch.setattr(gc.requests, "post", lambda *a, **k: resp)
    r = gc.extract_metadata_with_gemini("x.pdf", KEY, "gemini-2.5-flash")
    assert r["title"] == "T" and r["year"] == "1999" and r["authors"] == []


def test_schema_rejection_retries_without_schema(monkeypatch):
    bodies = []

    def fake_post(url, headers=None, json=None, timeout=None):
        bodies.append(json["generationConfig"])
        if "responseSchema" in json["generationConfig"]:
            return FakeResp(400, text="Invalid JSON payload: responseSchema unsupported")
        return gen_resp({"title": "T", "authors": [], "year": "2001"})

    monkeypatch.setattr(gc.requests, "post", fake_post)
    r = gc.extract_metadata_with_gemini("x.pdf", KEY, "gemini-2.5-flash")
    assert r["title"] == "T"
    assert len(bodies) == 2 and "responseSchema" not in bodies[1]


def test_404_falls_back_once(monkeypatch):
    used = []

    def fake_post(url, headers=None, json=None, timeout=None):
        used.append(url)
        if "/gemini-old:" in url:
            return FakeResp(404, text='{"error":{"status":"NOT_FOUND"}}')
        return gen_resp({"title": "T", "authors": [], "year": "2001"})

    gets = []

    def fake_get(*a, **k):
        gets.append(1)
        return FakeResp(200, LISTING)

    monkeypatch.setattr(gc.requests, "post", fake_post)
    monkeypatch.setattr(gc.requests, "get", fake_get)
    assert gc.extract_metadata_with_gemini("x.pdf", KEY, "gemini-old")["title"] == "T"
    assert used[-1].endswith("gemini-2.5-flash:generateContent")
    st = gc.get_status()
    assert st["fallback_used"] and st["active_model"] == "gemini-2.5-flash"
    # second call reuses the fallback without listing or hitting the old model again
    used.clear()
    assert gc.extract_metadata_with_gemini("x.pdf", KEY, "gemini-old") is not None
    assert len(gets) == 1 and len(used) == 1 and "gemini-old" not in used[0]


def test_empty_model_uses_default_cached(monkeypatch):
    gets = []
    monkeypatch.setattr(gc.requests, "get", lambda *a, **k: (gets.append(1), FakeResp(200, LISTING))[1])
    urls = []

    def fake_post(url, **k):
        urls.append(url)
        return gen_resp({"title": "T", "authors": [], "year": ""})

    monkeypatch.setattr(gc.requests, "post", fake_post)
    gc.extract_metadata_with_gemini("a.pdf", KEY, "")
    gc.extract_metadata_with_gemini("b.pdf", KEY, None)
    assert len(gets) == 1
    assert all("gemini-2.5-flash:" in u for u in urls)


def test_list_failure_uses_last_resort(monkeypatch):
    def boom(*a, **k):
        raise requests.exceptions.ConnectionError("down")
    monkeypatch.setattr(gc.requests, "get", boom)
    urls = []
    monkeypatch.setattr(gc.requests, "post",
                        lambda url, **k: (urls.append(url), gen_resp({"title": "T"}))[1])
    assert gc.extract_metadata_with_gemini("a.pdf", KEY, "")["title"] == "T"
    assert "gemini-flash-latest:" in urls[0]


def test_auth_error_disables_session(monkeypatch):
    n = []
    monkeypatch.setattr(gc.requests, "post",
                        lambda *a, **k: (n.append(1), FakeResp(400, text="API key not valid"))[1])
    assert gc.extract_metadata_with_gemini("a.pdf", KEY, "gemini-2.5-flash") is None
    assert gc.get_status()["disabled_reason"]
    assert gc.extract_metadata_with_gemini("b.pdf", KEY, "gemini-2.5-flash") is None
    assert len(n) == 1
    gc.reset_session()
    assert gc.get_status()["disabled_reason"] is None


def test_quota_retry_honours_retry_after(monkeypatch):
    sleeps = []
    monkeypatch.setattr(gc.time, "sleep", lambda s: sleeps.append(s))
    seq = [FakeResp(429, headers={"Retry-After": "7"}),
           FakeResp(503, headers={"Retry-After": "100"}),
           gen_resp({"title": "T", "authors": [], "year": ""})]
    monkeypatch.setattr(gc.requests, "post", lambda *a, **k: seq.pop(0))
    assert gc.extract_metadata_with_gemini("a.pdf", KEY, "gemini-2.5-flash")["title"] == "T"
    assert 7 in sleeps and 30 in sleeps and max(sleeps) <= 30


def test_quota_gives_up_after_three(monkeypatch):
    n = []
    monkeypatch.setattr(gc.requests, "post", lambda *a, **k: (n.append(1), FakeResp(429))[1])
    assert gc.extract_metadata_with_gemini("a.pdf", KEY, "gemini-2.5-flash") is None
    assert len(n) == 3
    assert gc.get_status()["disabled_reason"] is None


def test_network_error_returns_none(monkeypatch):
    def boom(*a, **k):
        raise requests.exceptions.Timeout("t")
    monkeypatch.setattr(gc.requests, "post", boom)
    assert gc.extract_metadata_with_gemini("a.pdf", KEY, "gemini-2.5-flash") is None


def test_no_title_returns_none(monkeypatch):
    monkeypatch.setattr(gc.requests, "post", lambda *a, **k: gen_resp({"title": "", "authors": []}))
    assert gc.extract_metadata_with_gemini("a.pdf", KEY, "gemini-2.5-flash") is None


def _post_ok(monkeypatch):
    urls = []
    monkeypatch.setattr(gc.requests, "post",
                        lambda url, **k: (urls.append(url), gen_resp({"title": "T", "year": "Spring 2020-03"}))[1])
    return urls


def test_year_is_cleaned(monkeypatch):
    _post_ok(monkeypatch)
    assert gc.extract_metadata_with_gemini("a.pdf", KEY, "gemini-2.5-flash")["year"] == "2020"
    monkeypatch.setattr(gc.requests, "post", lambda *a, **k: gen_resp({"title": "T", "year": "Vol. 12"}))
    assert gc.extract_metadata_with_gemini("a.pdf", KEY, "gemini-2.5-flash")["year"] == ""


def test_raise_transient_flag(monkeypatch):
    monkeypatch.setattr(gc.requests, "post", lambda *a, **k: FakeResp(429))
    assert gc.extract_metadata_with_gemini("a.pdf", KEY, "gemini-2.5-flash") is None
    with pytest.raises(gc.GeminiQuotaError):
        gc.extract_metadata_with_gemini("a.pdf", KEY, "gemini-2.5-flash", raise_transient=True)

    def boom(*a, **k):
        raise requests.exceptions.ConnectionError("down")
    monkeypatch.setattr(gc.requests, "post", boom)
    with pytest.raises(gc.GeminiNetworkError):
        gc.extract_metadata_with_gemini("a.pdf", KEY, "gemini-2.5-flash", raise_transient=True)


def test_empty_saved_default_404_fallback_is_cached(monkeypatch):
    used = []

    def fake_post(url, **k):
        used.append(url)
        if "gemini-flash-latest:" in url:
            return FakeResp(404, text='{"error":{"status":"NOT_FOUND"}}')
        return gen_resp({"title": "T"})

    def fake_get(*a, **k):
        raise requests.exceptions.ConnectionError("down")

    monkeypatch.setattr(gc.requests, "post", fake_post)
    monkeypatch.setattr(gc.requests, "get", fake_get)
    # first listing fails -> last resort -> 404 -> listing still down -> same model, no fallback
    assert gc.extract_metadata_with_gemini("a.pdf", KEY, "") is None
    monkeypatch.setattr(gc.requests, "get", lambda *a, **k: FakeResp(200, LISTING))
    assert gc.extract_metadata_with_gemini("b.pdf", KEY, "") is not None
    used.clear()
    assert gc.extract_metadata_with_gemini("c.pdf", KEY, "") is not None
    assert len(used) == 1 and "gemini-2.5-flash:" in used[0]


def test_transient_list_failure_not_cached_forever(monkeypatch):
    state = {"up": False}

    def fake_get(*a, **k):
        if not state["up"]:
            raise requests.exceptions.ConnectionError("down")
        return FakeResp(200, LISTING)

    urls = _post_ok(monkeypatch)
    monkeypatch.setattr(gc.requests, "get", fake_get)
    gc.extract_metadata_with_gemini("a.pdf", KEY, "")
    state["up"] = True
    gc.extract_metadata_with_gemini("b.pdf", KEY, "")
    assert "gemini-flash-latest:" in urls[0] and "gemini-2.5-flash:" in urls[1]


@pytest.mark.parametrize("text", ['{"error":{"status":"API_KEY_INVALID"}}',
                                  "API key expired. Please renew",
                                  "FAILED_PRECONDITION: User location is not supported"])
def test_more_auth_style_400s(monkeypatch, text):
    monkeypatch.setattr(gc.requests, "get", lambda *a, **k: FakeResp(400, text=text))
    with pytest.raises(gc.GeminiAuthError):
        gc.list_gemini_models(KEY)


def test_list_500_is_plain_error_and_404_maps(monkeypatch):
    monkeypatch.setattr(gc.requests, "get", lambda *a, **k: FakeResp(500))
    with pytest.raises(gc.GeminiError) as ei:
        gc.list_gemini_models(KEY)
    assert type(ei.value) is gc.GeminiError


def test_non_latin1_key_disables_session(monkeypatch):
    def bad(*a, **k):
        raise UnicodeEncodeError("latin-1", "\u2019", 0, 1, "bad")
    monkeypatch.setattr(gc.requests, "post", bad)
    assert gc.extract_metadata_with_gemini("a.pdf", "k\u2019x", "gemini-2.5-flash") is None
    assert gc.get_status()["disabled_reason"]


def test_key_masked_in_logs(monkeypatch, caplog):
    monkeypatch.setattr(gc.requests, "post", lambda *a, **k: FakeResp(500, text="oops " + KEY))
    with caplog.at_level("DEBUG", logger="litorganizer.gemini"):
        gc.extract_metadata_with_gemini("a.pdf", KEY, "gemini-2.5-flash")
    assert KEY not in caplog.text and "oops" in caplog.text
