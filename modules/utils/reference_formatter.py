"""
Reference and citation formatting utilities for academic papers.

This module provides functions to format references and citations in APA7 style
for academic papers and articles.
"""

from typing import Dict, List, Union

from .pdf_metadata_extractor import normalize_authors, normalize_doi


def create_apa7_citation(metadata: Dict) -> str:
    """
    Create an APA7 in-text citation from metadata.

    Args:
        metadata (Dict): Metadata dictionary containing author and year information

    Returns:
        str: APA7 formatted citation (e.g., "(Smith, 2020)")
    """
    # Handle missing or invalid metadata
    if not metadata or not isinstance(metadata, dict):
        return "(Unknown, n.d.)"

    # Get author information
    authors = metadata.get("authors", [])
    if not authors or not isinstance(authors, list) or authors[0] == "Unknown Author":
        author_text = "Unknown"
    else:
        # Use the first author's last name
        author_text = extract_last_name(authors[0])

    # Get year information
    year = metadata.get("year", "")
    if not year or year == "0000":
        year = "n.d."  # n.d. = no date

    return f"({author_text}, {year})"


def _with_period(text: str) -> str:
    """Terminate a reference element with a period unless it already ends in punctuation."""
    text = text.strip()
    if not text:
        return ""
    return text if text[-1] in ".?!" else text + "."


def create_apa7_reference(metadata: Dict) -> str:
    """
    Create a complete APA7 reference from metadata.

    The reference is built from the parts that are available, so missing
    journal/volume/pages/DOI never leave doubled or dangling punctuation.

    Args:
        metadata (Dict): Metadata dictionary containing author, year, title, etc.

    Returns:
        str: APA7 formatted reference
    """
    # Handle missing or invalid metadata
    if not metadata or not isinstance(metadata, dict):
        return "Unknown. (n.d.). Unknown title."

    author_text = format_authors_for_reference(metadata.get("authors") or [])

    year = str(metadata.get("year") or "").strip()
    if not year or year == "0000":
        year = "n.d."  # n.d. = no date

    title = str(metadata.get("title") or "").strip() or "Unknown title"
    journal = str(metadata.get("journal") or "").strip()
    volume = str(metadata.get("volume") or "").strip()
    issue = str(metadata.get("issue") or "").strip()
    pages = str(metadata.get("pages") or "").strip()
    doi = normalize_doi(str(metadata.get("doi") or ""))

    parts = [f"{_with_period(author_text)} ({year}).", _with_period(title)]

    # Source element: Journal, volume(issue), pages.
    if journal:
        source = journal
        if volume:
            source += f", {volume}"
            if issue:
                source += f"({issue})"
        elif issue:
            source += f" ({issue})"
        if pages:
            source += f", {pages}"
        parts.append(_with_period(source))

    if doi:
        parts.append(f"https://doi.org/{doi}")

    return " ".join(parts)


def format_authors_for_reference(authors: List[Union[Dict, str]]) -> str:
    """
    Format a list of authors for an APA7 reference.
    Handles lists containing strings or dictionaries.

    APA7: up to 20 authors are all listed ("A, B, & C"); with 21 or more the
    first 19 are listed, then ", . . . ", then the last author.

    Args:
        authors (List[Union[Dict, str]]): List of author data (strings or dicts)

    Returns:
        str: Formatted author string for APA7 reference
    """
    if not authors or not isinstance(authors, list):
        return "Unknown"

    formatted = [format_author_name(a) for a in authors if a and a != "Unknown Author"]
    formatted = [f for f in formatted if f and f != "Unknown"]
    if not formatted:
        return "Unknown"

    if len(formatted) == 1:
        return formatted[0]
    if len(formatted) <= 20:
        return ", ".join(formatted[:-1]) + ", & " + formatted[-1]
    return ", ".join(formatted[:19]) + ", . . . " + formatted[-1]


def _initials(given: str) -> str:
    """Initials for a given name: "Jean-Pierre Albert" -> "J.-P. A."."""
    out = []
    for token in given.replace(".", " ").split():
        parts = [p for p in token.split("-") if p]
        if parts:
            out.append("-".join(p[0].upper() + "." for p in parts))
    return " ".join(out)


def format_author_name(author_data: Union[Dict, str]) -> str:
    """
    Format a single author name (from dict or string) for APA7 reference.

    Args:
        author_data (Union[Dict, str]): Author data (dict with 'family', 'given' or string)

    Returns:
        str: Formatted author name (e.g., Smith, J. D.)
    """
    if isinstance(author_data, dict):
        if not str(author_data.get('family') or author_data.get('lastName') or '').strip():
            # No family name: an organisation or a bare full name
            return str(author_data.get('name') or '').strip() or "Unknown"
        normalized = normalize_authors([author_data])
    elif isinstance(author_data, str):
        normalized = normalize_authors([author_data])
    else:
        return "Unknown"

    if not normalized:
        return "Unknown"
    family = normalized[0]["family"]
    initials = _initials(normalized[0]["given"])
    return f"{family}, {initials}" if initials else family


def extract_last_name(author_data: Union[Dict, str]) -> str:
    """
    Extract the last name from an author dictionary or string.
    Handles both dictionary format {'family': '...'} and simple string format.

    Args:
        author_data (Union[Dict, str]): Author information (dictionary or string)

    Returns:
        str: Last name
    """
    if isinstance(author_data, dict):
        family = str(author_data.get('family') or '').strip()
        if family:
            return family
    elif not isinstance(author_data, str):
        return "Unknown"
    normalized = normalize_authors([author_data])
    return normalized[0]["family"] if normalized else "Unknown"
