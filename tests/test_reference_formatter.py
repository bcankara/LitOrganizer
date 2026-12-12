"""APA7 reference formatting (no network)."""
from litorganizer.utils.reference_formatter import (
    create_apa7_citation, create_apa7_reference, format_author_name, format_authors_for_reference,
)


def A(n):
    return [{"family": f"Fam{i}", "given": f"Given{i}"} for i in range(1, n + 1)]


def test_full_reference():
    md = {"authors": [{"family": "Smith", "given": "Jane Q."}, {"family": "Doe", "given": "John"}],
          "year": "2020", "title": "A study of things", "journal": "Journal of Stuff",
          "volume": "12", "issue": "3", "pages": "45-67", "doi": "10.1000/ABC"}
    assert create_apa7_reference(md) == (
        "Smith, J. Q., & Doe, J. (2020). A study of things. Journal of Stuff, 12(3), 45-67. "
        "https://doi.org/10.1000/abc")


def test_no_double_periods_in_any_combination():
    base = {"authors": [{"family": "Smith", "given": "J"}], "year": "2020", "title": "T."}
    for journal in ("", "Journal"):
        for volume in ("", "5"):
            for issue in ("", "2"):
                for pages in ("", "1-2"):
                    for doi in ("", "10.1/x"):
                        md = dict(base, journal=journal, volume=volume, issue=issue, pages=pages, doi=doi)
                        ref = create_apa7_reference(md)
                        assert ".." not in ref, ref
                        assert ". ." not in ref, ref
                        assert "  " not in ref, ref


def test_journal_without_volume_or_pages():
    md = {"authors": [{"family": "Smith", "given": "J"}], "year": "2020", "title": "Title",
          "journal": "Journal", "doi": "doi:10.1/x"}
    assert create_apa7_reference(md) == "Smith, J. (2020). Title. Journal. https://doi.org/10.1/x"


def test_missing_parts():
    assert create_apa7_reference({}) == "Unknown. (n.d.). Unknown title."
    assert create_apa7_reference({"title": "Only title"}) == "Unknown. (n.d.). Only title."
    assert create_apa7_reference({"authors": ["Jane Smith"], "year": "0000", "title": "T?"}) == \
        "Smith, J. (n.d.). T?"


def test_doi_prefix_is_not_duplicated():
    ref = create_apa7_reference({"authors": [{"family": "S", "given": "J"}], "year": "2020",
                                 "title": "T", "doi": "https://doi.org/10.1/X"})
    assert ref.endswith("https://doi.org/10.1/x")
    assert "doi.org/https" not in ref


def test_author_list_up_to_20_is_complete():
    text = format_authors_for_reference(A(20))
    assert text.count("Fam") == 20
    assert text.endswith(", & Fam20, G.")
    assert "..." not in text and ". . ." not in text


def test_author_list_21_plus_truncated():
    text = format_authors_for_reference(A(25))
    assert text.count("Fam") == 20  # 19 + the last
    assert "Fam19, G." in text and "Fam20" not in text and "Fam24" not in text
    assert text.endswith(", . . . Fam25, G.")
    assert "&" not in text


def test_author_list_21_boundary():
    text = format_authors_for_reference(A(21))
    assert text.endswith(", . . . Fam21, G.")
    assert text.count("Fam") == 20


def test_two_and_one_authors():
    assert format_authors_for_reference(A(1)) == "Fam1, G."
    assert format_authors_for_reference(A(2)) == "Fam1, G., & Fam2, G."
    assert format_authors_for_reference([]) == "Unknown"


def test_strings_and_dicts_mixed():
    text = format_authors_for_reference(["Jane Smith", "Doe, John", {"family": "Kaya", "given": "Ali Veli"}])
    assert text == "Smith, J., Doe, J., & Kaya, A. V."


def test_initials_hyphen_and_particles():
    assert format_author_name({"family": "Dupont", "given": "Jean-Pierre"}) == "Dupont, J.-P."
    assert format_author_name("Vincent van Gogh") == "van Gogh, V."
    assert format_author_name({"family": "Smith", "given": "J.D."}) == "Smith, J. D."
    assert format_author_name({"name": "World Health Organization"}) == "World Health Organization"
    assert format_author_name({"family": "Smith"}) == "Smith"


def test_citation():
    assert create_apa7_citation({"authors": [{"family": "Smith", "given": "J"}], "year": "2020"}) == "(Smith, 2020)"
    assert create_apa7_citation({"authors": ["Jane Smith"], "year": ""}) == "(Smith, n.d.)"
    assert create_apa7_citation({}) == "(Unknown, n.d.)"
