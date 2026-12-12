"""Author normalization helpers (no network)."""
from litorganizer.utils.pdf_metadata_extractor import (
    author_display, first_author_family, normalize_authors, has_sufficient_metadata,
)


def test_dicts_pass_through():
    raw = [{"family": "Smith", "given": "Jane"}, {"family": "Doe"}]
    assert normalize_authors(raw) == [
        {"family": "Smith", "given": "Jane"}, {"family": "Doe", "given": ""}]


def test_full_name_strings():
    assert normalize_authors(["Jane Q. Smith"]) == [{"family": "Smith", "given": "Jane Q."}]
    assert normalize_authors(["Smith, Jane"]) == [{"family": "Smith", "given": "Jane"}]
    assert normalize_authors(["Madonna"]) == [{"family": "Madonna", "given": ""}]


def test_particles_stay_in_family():
    assert normalize_authors(["Vincent van Gogh"]) == [{"family": "van Gogh", "given": "Vincent"}]
    assert normalize_authors(["Jan van der Berg"]) == [{"family": "van der Berg", "given": "Jan"}]
    assert normalize_authors(["Maria de la Cruz"]) == [{"family": "de la Cruz", "given": "Maria"}]


def test_suffix_is_not_the_family_name():
    assert normalize_authors(["John Smith Jr."])[0]["family"] == "Smith"


def test_surname_only_keeps_string_whole():
    assert normalize_authors(["van der Berg", "Smith"], surname_only=True) == [
        {"family": "van der Berg", "given": ""}, {"family": "Smith", "given": ""}]


def test_alternative_keys_and_organisation():
    assert normalize_authors([{"lastName": "Kaya", "firstName": "Ali"}]) == [{"family": "Kaya", "given": "Ali"}]
    assert normalize_authors([{"name": "World Health Organization"}], surname_only=True) == [
        {"family": "World Health Organization", "given": ""}]


def test_empty_and_junk_dropped():
    assert normalize_authors(None) == []
    assert normalize_authors([]) == []
    assert normalize_authors(["", "  ", "Unknown Author", {"family": "", "given": "X"}, 5]) == []


def test_semicolon_string():
    assert [a["family"] for a in normalize_authors("Smith, J.; Doe, A.")] == ["Smith", "Doe"]


def test_author_display():
    assert author_display({"family": "Smith", "given": "Jane"}) == "Jane Smith"
    assert author_display({"family": "Smith", "given": ""}) == "Smith"
    assert author_display("  Jane Smith ") == "Jane Smith"
    assert author_display(None) == ""


def test_first_author_family():
    assert first_author_family({"authors": [{"family": "Smith", "given": "J"}]}) == "Smith"
    assert first_author_family({"authors": [{"family": "", "given": "J"}, {"family": "Doe"}]}) == "Doe"
    assert first_author_family({"authors": []}) == ""
    assert first_author_family({}) == ""
    assert first_author_family({"authors": ["Jane Smith"]}) == "Smith"


def test_has_sufficient_metadata():
    assert has_sufficient_metadata({"title": "T", "authors": [{"family": "S", "given": ""}]})
    assert has_sufficient_metadata({"title": "T", "authors": [], "year": "2020"})
    assert not has_sufficient_metadata({"title": "T", "authors": [], "year": ""})
    assert not has_sufficient_metadata({"title": "T", "authors": [{"family": "", "given": "J"}], "year": ""})
    assert not has_sufficient_metadata({"title": "", "authors": [{"family": "S"}], "year": "2020"})
    assert not has_sufficient_metadata({"title": "T", "authors": [], "year": "None"})
    assert not has_sufficient_metadata(None)
    assert not has_sufficient_metadata({})
