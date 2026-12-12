"""Metadata sources, source chain and Crossref title search (network mocked)."""

from litorganizer.utils import pdf_metadata_extractor as ext

CFG = {
    "openalex": {"enabled": True}, "crossref": {"enabled": True}, "datacite": {"enabled": True},
    "europepmc": {"enabled": True}, "semantic_scholar": {"enabled": True},
    "scopus": {"enabled": False, "api_key": ""}, "unpaywall": {"enabled": False, "email": ""},
}


class Resp:
    def __init__(self, payload=None, status=200):
        self._payload = payload if payload is not None else {}
        self.status_code = status

    def json(self):
        return self._payload


def route(monkeypatch, routes):
    """routes: list of (url substring, payload-or-Resp). Records calls in the returned list."""
    calls = []

    def fake_get(url, *a, **k):
        calls.append((url, k))
        for needle, payload in routes:
            if needle in url:
                return payload if isinstance(payload, Resp) else Resp(payload)
        return Resp(status=404)
    monkeypatch.setattr(ext.requests, "get", fake_get)
    monkeypatch.setattr(ext.time, "sleep", lambda *_: None)
    return calls


def test_crossref_schema(monkeypatch):
    route(monkeypatch, [("api.crossref.org/works/", {"message": {
        "title": ["T"], "author": [{"family": "Smith", "given": "Jane"}, {"name": "WHO"}, {"given": "x"}],
        "issued": {"date-parts": [[2019]]}, "container-title": ["J"], "volume": "3", "issue": "2",
        "page": "1-9", "subject": ["Biology", "Genetics"]}})])
    m = ext.get_metadata_from_crossref("DOI:10.1/X", CFG)
    assert m["doi"] == "10.1/x" and m["source"] == "crossref"
    assert m["authors"] == [{"family": "Smith", "given": "Jane"}, {"family": "WHO", "given": ""}]
    assert (m["year"], m["journal"], m["volume"], m["issue"], m["pages"]) == ("2019", "J", "3", "2", "1-9")
    assert m["subjects"] == ["Biology", "Genetics"] and m["category"] == "Biology"


def test_openalex_schema_concepts_first_and_names(monkeypatch):
    payload = {
        "title": "T", "publication_date": "2020-05-01",
        "authorships": [{"author": {"display_name": "Jan van der Berg"}},
                        {"author": {"display_name": "Ayse Sahin"}}, {"author": {}}],
        "primary_location": {"source": {"display_name": "Nature"}},
        "biblio": {"volume": "5", "issue": None, "first_page": "10", "last_page": "20"},
        "concepts": [{"display_name": "Low", "score": 0.2}, {"display_name": "B", "score": 0.5},
                     {"display_name": "A", "score": 0.9}],
        "primary_topic": {"display_name": "Topic"},
    }
    route(monkeypatch, [("api.openalex.org", payload)])
    m = ext.get_metadata_from_openalex("10.1/x", CFG)
    assert m["authors"] == [{"family": "van der Berg", "given": "Jan"}, {"family": "Sahin", "given": "Ayse"}]
    assert m["subjects"] == ["A", "B"] and m["category"] == "A"
    assert (m["year"], m["journal"], m["volume"], m["issue"], m["pages"]) == ("2020", "Nature", "5", "", "10-20")
    assert "None" not in str(m)


def test_openalex_primary_topic_fallback(monkeypatch):
    route(monkeypatch, [("api.openalex.org", {"title": "T", "concepts": [], "primary_topic": {"display_name": "Topic"}})])
    m = ext.get_metadata_from_openalex("10.1/x", CFG)
    assert m["subjects"] == ["Topic"] and m["category"] == "Topic"


def test_datacite_authors(monkeypatch):
    route(monkeypatch, [("api.datacite.org", {"data": {"attributes": {
        "titles": [{"title": "T"}], "publicationYear": 2021,
        "creators": [{"name": "Smith, Jane"}, {"givenName": "Ali", "familyName": "Kaya", "name": "Kaya, Ali"},
                     {"name": "CERN", "nameType": "Organizational"}],
        "subjects": [{"subject": "Physics"}]}}})])
    m = ext.get_metadata_from_datacite("10.1/x", CFG)
    assert m["authors"] == [{"family": "Smith", "given": "Jane"}, {"family": "Kaya", "given": "Ali"},
                            {"family": "CERN", "given": ""}]
    assert m["year"] == "2021" and m["subjects"] == ["Physics"]


def test_europepmc_core_and_author_list(monkeypatch):
    calls = route(monkeypatch, [("europepmc", {"resultList": {"result": [{
        "doi": "10.1/X", "title": "T", "pubYear": "2018",
        "authorList": {"author": [{"lastName": "Kaya", "firstName": "Ali"}]},
        "journalInfo": {"volume": "7", "issue": "1", "journal": {"title": "J"}}, "pageInfo": "5-6",
        "keywordList": {"keyword": ["k1", "k2"]}}]}})])
    m = ext.get_metadata_from_europepmc("10.1/x", CFG)
    assert calls[0][1]["params"]["resultType"] == "core"
    assert m["authors"] == [{"family": "Kaya", "given": "Ali"}]
    assert (m["journal"], m["volume"], m["issue"], m["pages"]) == ("J", "7", "1", "5-6")
    assert m["subjects"] == ["k1", "k2"]


def test_europepmc_author_string_fallback(monkeypatch):
    route(monkeypatch, [("europepmc", {"resultList": {"result": [{
        "doi": "10.1/x", "title": "T", "authorString": "Smith JA, Doe B, Consortium."}]}})])
    m = ext.get_metadata_from_europepmc("10.1/x", CFG)
    assert m["authors"] == [{"family": "Smith", "given": "JA"}, {"family": "Doe", "given": "B"},
                            {"family": "Consortium", "given": ""}]


def test_scopus_authors_and_subjects(monkeypatch):
    route(monkeypatch, [("elsevier.com", {"abstracts-retrieval-response": {
        "coredata": {"dc:title": "T", "prism:coverDate": "2017-03-01", "prism:publicationName": "J"},
        "authors": {"author": {"ce:surname": "Kaya", "ce:given-name": "Ali"}},
        "subject-areas": {"subject-area": [{"$": "Medicine"}]}}})])
    cfg = dict(CFG, scopus={"enabled": True, "api_key": "k"})
    m = ext.get_metadata_from_scopus("10.1/x", cfg)
    assert m["authors"] == [{"family": "Kaya", "given": "Ali"}]
    assert m["year"] == "2017" and m["subjects"] == ["Medicine"]


def test_semantic_scholar_fields_and_nulls(monkeypatch):
    calls = route(monkeypatch, [("semanticscholar.org", {
        "title": "T", "year": None, "journal": None, "venue": "",
        "authors": [{"name": "Jane Smith"}, {"name": "Vincent van Gogh"}], "fieldsOfStudy": None})])
    m = ext.get_metadata_from_semantic_scholar("10.1/x", CFG)
    fields = calls[0][1]["params"]["fields"].split(",")
    assert "volume" not in fields and "topics" not in fields
    assert m["year"] == "" and m["journal"] == "" and m["subjects"] == []
    assert m["authors"] == [{"family": "Smith", "given": "Jane"}, {"family": "van Gogh", "given": "Vincent"}]
    assert "None" not in str(m)


def test_semantic_scholar_journal_volume(monkeypatch):
    route(monkeypatch, [("semanticscholar.org", {
        "title": "T", "year": 2020, "journal": {"name": "J", "volume": "4", "pages": "1-3"},
        "fieldsOfStudy": ["Computer Science"]})])
    m = ext.get_metadata_from_semantic_scholar("10.1/x", CFG)
    assert (m["year"], m["journal"], m["volume"], m["pages"]) == ("2020", "J", "4", "1-3")
    assert m["category"] == "Computer Science"


def test_sources_use_passed_config_without_loading(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("config must not be re-read")
    monkeypatch.setattr(ext, "load_api_config", boom)
    route(monkeypatch, [("api.openalex.org", {"title": "T", "authorships": [{"author": {"display_name": "A B"}}],
                                              "publication_year": 2020})])
    assert ext.get_metadata_from_openalex("10.1/x", CFG)["title"] == "T"
    assert ext.get_metadata_from_semantic_scholar("10.1/x", dict(CFG, semantic_scholar={"enabled": False})) is None
    ext.get_metadata_from_multiple_sources("10.1/x", CFG)


def test_chain_keeps_title_only_source_and_fills_from_later(monkeypatch):
    route(monkeypatch, [
        ("api.openalex.org", {"title": "T", "authorships": [], "publication_date": None}),
        ("api.crossref.org/works/", {"message": {
            "title": ["Other title"], "author": [{"family": "Smith", "given": "J"}],
            "issued": {"date-parts": [[2020]]}, "container-title": ["J"], "volume": "1", "page": "1-2",
            "subject": ["Bio"]}}),
    ])
    m = ext.get_metadata_from_multiple_sources("10.1/x", CFG)
    assert m["title"] == "T"  # base source keeps its title
    assert m["authors"] == [{"family": "Smith", "given": "J"}]
    assert (m["year"], m["journal"], m["volume"], m["pages"]) == ("2020", "J", "1", "1-2")
    assert m["subjects"] == ["Bio"] and m["category"] == "Bio"
    assert m["source"] == "openalex+crossref"
    assert ext.has_sufficient_metadata(m)


def test_chain_stops_when_complete(monkeypatch):
    calls = route(monkeypatch, [("api.openalex.org", {
        "title": "T", "publication_date": "2020-01-01", "authorships": [{"author": {"display_name": "A B"}}],
        "primary_location": {"source": {"display_name": "J"}}, "biblio": {"volume": "1"},
        "concepts": [{"display_name": "C", "score": 0.9}]})])
    m = ext.get_metadata_from_multiple_sources("10.1/x", CFG)
    assert m["source"] == "openalex"
    assert len(calls) == 1


def test_chain_skips_sources_without_title_and_respects_disabled(monkeypatch):
    calls = route(monkeypatch, [("api.crossref.org/works/", {"message": {"title": ["T"]}})])
    cfg = dict(CFG, openalex={"enabled": False}, datacite={"enabled": False},
               europepmc={"enabled": False}, semantic_scholar={"enabled": False})
    m = ext.get_metadata_from_multiple_sources("10.1/x", cfg)
    assert m["source"] == "crossref"
    assert len(calls) == 1


def test_chain_normalizes_prefixed_doi(monkeypatch):
    calls = route(monkeypatch, [("api.openalex.org", {"title": "T"})])
    m = ext.get_metadata_from_multiple_sources("doi.org/10.1/X.", dict(CFG, crossref={"enabled": False},
                                                                      datacite={"enabled": False},
                                                                      europepmc={"enabled": False},
                                                                      semantic_scholar={"enabled": False}))
    assert m["doi"] == "10.1/x"
    assert calls[0][0].endswith("https://doi.org/10.1/x")


# ----- Crossref title search ------------------------------------------------

TITLE = "Deep learning for protein structure prediction"


def item(title=TITLE, year=2020, authors=(("Smith", "Jane"),), doi="10.1/Found"):
    return {"title": [title], "DOI": doi, "issued": {"date-parts": [[year]]},
            "author": [{"family": f, "given": g} for f, g in authors], "container-title": ["J"]}


def test_title_search_disabled_returns_none_without_request(monkeypatch):
    calls = route(monkeypatch, [("crossref", {"message": {"items": [item()]}})])
    assert ext.search_crossref_by_title(TITLE, config=dict(CFG, crossref={"enabled": False})) is None
    assert calls == []


def test_title_search_accepts_match(monkeypatch):
    route(monkeypatch, [("crossref", {"message": {"items": [item()]}})])
    m = ext.search_crossref_by_title(TITLE, authors=["Jane Smith"], year="2021", config=CFG)
    assert m["doi"] == "10.1/found" and m["source"] == "crossref_title_search"
    assert m["authors"] == [{"family": "Smith", "given": "Jane"}]
    assert m["match_similarity"] >= 0.8


def test_title_search_rejects_low_similarity(monkeypatch):
    route(monkeypatch, [("crossref", {"message": {"items": [item(title="Completely different words here")]}})])
    assert ext.search_crossref_by_title(TITLE, config=CFG) is None


def test_title_search_rejects_year_contradiction(monkeypatch):
    route(monkeypatch, [("crossref", {"message": {"items": [item(year=2010)]}})])
    assert ext.search_crossref_by_title(TITLE, year="2020", config=CFG) is None
    # within 2 years is fine, and unknown year never contradicts
    route(monkeypatch, [("crossref", {"message": {"items": [item(year=2018)]}})])
    assert ext.search_crossref_by_title(TITLE, year="2020", config=CFG) is not None
    assert ext.search_crossref_by_title(TITLE, config=CFG) is not None


def test_title_search_rejects_author_contradiction(monkeypatch):
    route(monkeypatch, [("crossref", {"message": {"items": [item()]}})])
    assert ext.search_crossref_by_title(TITLE, authors=[{"family": "Brown", "given": "T"}], config=CFG) is None


def test_title_search_author_match_is_unicode_folded(monkeypatch):
    route(monkeypatch, [("crossref", {"message": {"items": [item(authors=(("Sahin", "Ayse"),))]}})])
    assert ext.search_crossref_by_title(TITLE, authors=[{"family": "Şahin", "given": "Ayşe"}],
                                        config=CFG) is not None
    route(monkeypatch, [("crossref", {"message": {"items": [item(authors=(("Yıldız", "A"),))]}})])
    assert ext.search_crossref_by_title(TITLE, authors=["Ali Yildiz"], config=CFG) is not None


def test_title_search_picks_acceptable_candidate_over_rejected_best(monkeypatch):
    items = [item(year=2005, doi="10.1/old"), item(title=TITLE + " revisited", year=2020, doi="10.1/new")]
    route(monkeypatch, [("crossref", {"message": {"items": items}})])
    m = ext.search_crossref_by_title(TITLE, year="2020", config=CFG)
    assert m["doi"] == "10.1/new"


def test_title_search_short_title_skipped(monkeypatch):
    calls = route(monkeypatch, [("crossref", {"message": {"items": [item()]}})])
    assert ext.search_crossref_by_title("short", config=CFG) is None
    assert calls == []
