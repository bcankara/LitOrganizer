"""
PDF metadata extraction utilities.

This module provides functions to extract the DOI from PDF files and to fetch
bibliographic metadata (title, authors, year, journal, ...) from external APIs
such as OpenAlex, Crossref, DataCite, Europe PMC, Semantic Scholar and Scopus.

Metadata dictionaries follow one schema (see tests/CONTRACTS.md, C1): authors
are ``{"family", "given"}`` dictionaries, ``subjects`` is a list and
``category`` aliases ``subjects[0]``.
"""

import html
import re
import shutil
import json
import logging
import threading
import time
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path
from typing import Dict, List, Optional, Union, Any, Iterable
from urllib.parse import quote

import requests
import pdfplumber

from litorganizer.utils import paths as _paths

try:
    from pdfminer.pdfdocument import PDFEncryptionError as _PdfminerEncryptionError
except ImportError:  # pragma: no cover - depends on the pdfminer version
    class _PdfminerEncryptionError(Exception):
        pass

# Setup OCR if available (optional dependency)
try:
    import pytesseract
    from pdf2image import convert_from_path
    OCR_AVAILABLE = True
    from pdf2image.exceptions import (
        PDFInfoNotInstalledError as _Pdf2ImageInfoNotInstalled,
        PDFPageCountError as _Pdf2ImagePageCount,
    )
except ImportError:
    OCR_AVAILABLE = False

OCR_MISSING_PACKAGES_WARNING = (
    'OCR is enabled but its packages are not installed. Install them with: '
    'pip install "litorganizer[ocr]" (pipx users: pipx install --force "litorganizer[ocr]"; Tesseract and Poppler must also be installed '
    'on the system). Scanned PDFs will not be read.'
)


# Load API configuration
_PLACEHOLDER_VALUES = {'your@email.com', 'user@example.com', 'info@example.com'}


def _is_placeholder(value: Any) -> bool:
    """Return True for template placeholder keys/emails (e.g. YOUR_API_KEY)."""
    if not isinstance(value, str):
        return False
    v = value.strip().lower()
    return v.startswith('your_') or v in _PLACEHOLDER_VALUES


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """Recursively merge override into a copy of base."""
    result = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


class MetadataNetworkError(requests.exceptions.ConnectionError):
    """Raised when every metadata source was unreachable (transient failures only)."""


class PDFReadError(Exception):
    """Raised when a PDF cannot be opened or read (corrupt, truncated, not a PDF)."""


class PDFAccessError(PDFReadError):
    """The PDF could not be opened for an I/O reason (locked, permission, share offline); not proof of corruption."""


class PDFEncryptedError(Exception):
    """Raised when a PDF is password protected and cannot be read."""


_net = threading.local()


# ---------------------------------------------------------------------------
# DOI and author normalization
# ---------------------------------------------------------------------------

_DOI_PREFIX_RE = re.compile(
    r'^\s*(?:https?://(?:dx\.)?doi\.org/+|(?:dx\.)?doi\.org/+|doi\s*:\s*)', re.IGNORECASE)


def normalize_doi(value: Any) -> str:
    """
    Normalize a DOI string.

    Strips "doi:" / "https://doi.org/" style prefixes and surrounding
    whitespace, removes trailing punctuation (and a trailing ")" or "]" only
    when it is unbalanced) and lowercases the result.

    Returns:
        str: The normalized DOI, or "" when the input is empty / not a string.
    """
    if not value or not isinstance(value, str):
        return ""
    doi = value.strip()
    for _ in range(4):  # handles stacked prefixes such as "doi: https://doi.org/..."
        stripped = _DOI_PREFIX_RE.sub('', doi).strip()
        if stripped == doi:
            break
        doi = stripped
    changed = True
    while doi and changed:
        changed = False
        if doi[-1] in '.,;:':
            doi = doi[:-1].rstrip()
            changed = True
        elif doi[-1] == ')' and doi.count(')') > doi.count('('):
            doi = doi[:-1].rstrip()
            changed = True
        elif doi[-1] == ']' and doi.count(']') > doi.count('['):
            doi = doi[:-1].rstrip()
            changed = True
    return doi.lower()


def _doi_path(doi: str) -> str:
    """URL-encode a DOI for use in an API path segment (keeps '/')."""
    return quote(doi, safe='/')


_NAME_PARTICLES = {
    'van', 'von', 'der', 'den', 'de', 'del', 'della', 'di', 'da', 'dos', 'das', 'do',
    'du', 'la', 'le', 'ter', 'ten', 'op', 'het', 'bin', 'ibn', 'al', 'el', 'y', 'st',
}
_NAME_SUFFIXES = {'jr', 'jr.', 'sr', 'sr.', 'ii', 'iii', 'iv'}


def _split_full_name(name: str) -> Dict[str, str]:
    """
    Split a full author name into {"family", "given"}.

    "Family, Given" is honoured. Otherwise the family name is the last token
    plus any directly preceding lowercase particles (van, der, de, la, ...).
    """
    name = (name or '').strip()
    if not name:
        return {"family": "", "given": ""}
    if ',' in name:
        family, _, given = name.partition(',')
        return {"family": family.strip(), "given": given.strip()}
    tokens = name.split()
    while len(tokens) > 2 and tokens[-1].lower() in _NAME_SUFFIXES:
        tokens.pop()
    if len(tokens) == 1:
        return {"family": tokens[0], "given": ""}
    idx = len(tokens) - 1
    while idx > 1 and tokens[idx - 1] == tokens[idx - 1].lower() \
            and tokens[idx - 1].lower() in _NAME_PARTICLES:
        idx -= 1
    return {"family": " ".join(tokens[idx:]), "given": " ".join(tokens[:idx])}


def _clean_str(value: Any) -> str:
    """Coerce a possibly-None / non-string value to a stripped string."""
    if value is None:
        return ""
    return str(value).strip()


def normalize_authors(raw: Any, surname_only: bool = False) -> List[Dict[str, str]]:
    """
    Convert author data of any supported shape to [{"family", "given"}, ...].

    Accepts a list of dicts ({"family"/"given"}, {"lastName"/"firstName"} or
    {"name"}) or strings ("Given Family" or "Family, Given"), or a single
    ";"-separated string. With surname_only=True every string is taken as a
    family name unchanged. Authors without a family name are dropped.
    """
    if not raw:
        return []
    if isinstance(raw, (str, dict)):
        if isinstance(raw, str) and ';' in raw:
            raw = [part for part in raw.split(';')]
        else:
            raw = [raw]
    authors: List[Dict[str, str]] = []
    for item in raw:
        author = None
        if isinstance(item, dict):
            family = _clean_str(item.get('family') or item.get('lastName') or item.get('surname'))
            given = _clean_str(item.get('given') or item.get('firstName') or item.get('given_name'))
            if family:
                author = {"family": family, "given": given}
            else:
                name = _clean_str(item.get('name'))
                if name:
                    author = {"family": name, "given": ""} if surname_only else _split_full_name(name)
        elif isinstance(item, str):
            text = item.strip()
            if text and text != "Unknown Author":
                author = {"family": text, "given": ""} if surname_only else _split_full_name(text)
        if author and author["family"]:
            authors.append(author)
    return authors


def author_display(author: Any) -> str:
    """Return "Given Family" (or just "Family") for an author dict or string."""
    if isinstance(author, dict):
        family = _clean_str(author.get('family'))
        given = _clean_str(author.get('given'))
        if not family:
            return _clean_str(author.get('name'))
        return f"{given} {family}".strip()
    return _clean_str(author)


def first_author_family(metadata: Any) -> str:
    """Return the family name of the first author with one, or ""."""
    if not isinstance(metadata, dict):
        return ""
    for author in normalize_authors(metadata.get('authors')):
        if author["family"]:
            return author["family"]
    return ""


def _fold(text: str) -> str:
    """Lowercase and fold a name to ASCII (Sahin == Şahin, Yildiz == Yıldız)."""
    text = (text or '').translate(_FOLD_TABLE)
    text = unicodedata.normalize('NFKD', text)
    # Keep letters of non-Latin scripts (Cyrillic, CJK, ...) instead of dropping them;
    # only combining marks are removed.
    text = ''.join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r'[^\w ]+|_', ' ', text.casefold()).strip()


_FOLD_TABLE = str.maketrans({
    'ı': 'i', 'İ': 'I', 'ß': 'ss', 'ø': 'o', 'Ø': 'O', 'đ': 'd', 'Đ': 'D',
    'ł': 'l', 'Ł': 'L', 'æ': 'ae', 'Æ': 'AE', 'œ': 'oe', 'Œ': 'OE',
})


def _family_tokens(family: str) -> set:
    return {t for t in _fold(family).split() if t not in _NAME_PARTICLES and len(t) > 1}


def _families_overlap(a: List[Dict[str, str]], b: List[Dict[str, str]]) -> bool:
    """
    True if any family name in a matches one in b (after folding).

    When one list is written in a non-Latin script and the other in Latin letters
    the names cannot be compared, so no contradiction is reported (True).
    """
    def _non_latin(names):
        return any(not _fold(x["family"]).isascii() for x in names)
    if _non_latin(a) != _non_latin(b):
        return True
    folded_b = {_fold(x["family"]) for x in b}
    tokens_b = set()
    for x in b:
        tokens_b |= _family_tokens(x["family"])
    for x in a:
        if _fold(x["family"]) in folded_b:
            return True
        if _family_tokens(x["family"]) & tokens_b:
            return True
    return False


def _parse_year(value: Any) -> Optional[int]:
    match = re.search(r'\b(1[5-9]\d\d|20\d\d|21\d\d)\b', _clean_str(value))
    return int(match.group(1)) if match else None


# ---------------------------------------------------------------------------
# Network bookkeeping
# ---------------------------------------------------------------------------

def _reset_net() -> None:
    _net.transient = 0
    _net.definitive = 0


def _note_response(resp: Any) -> None:
    """Classify an HTTP response: 429/5xx is transient, anything else definitive."""
    if not hasattr(_net, 'transient'):
        _reset_net()
    status = getattr(resp, 'status_code', None)
    if isinstance(status, int) and (status == 429 or status >= 500):
        _net.transient += 1
    else:
        _net.definitive += 1


def _note_exception(e: BaseException) -> None:
    if not hasattr(_net, 'transient'):
        _reset_net()
    if isinstance(e, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)):
        _net.transient += 1


def load_api_config(config_dir: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    """
    Load API configuration.

    Reads config/settings.local.json if present, else the legacy
    config/api_keys.json, else defaults. The result is always deep-merged over
    the defaults and placeholder keys/emails are blanked. No file is written.

    Args:
        config_dir: Optional config directory (defaults to <app home>/config)

    Returns:
        Dict[str, Any]: Dictionary containing API configuration
    """
    logger = logging.getLogger('litorganizer.parsers')
    if config_dir is None:
        config_dir = _paths.config_dir(create=False)
    config_dir = Path(config_dir)
    
    # Default configuration with all free APIs enabled
    default_config = {
        "crossref": {"enabled": True},
        "openalex": {"enabled": True},
        "datacite": {"enabled": True},
        "europepmc": {"enabled": True},
        "scopus": {"api_key": "", "enabled": False},
        "semantic_scholar": {"api_key": "", "enabled": True},
        "unpaywall": {"email": "", "enabled": False},
        "gemini": {"api_key": "", "model": "", "enabled": False}
    }
    
    config = default_config
    for name in ('settings.local.json', 'api_keys.json'):
        config_path = config_dir / name
        if not config_path.exists():
            continue
        try:
            with open(config_path, 'r', encoding='utf-8') as f:
                loaded = json.load(f)
            if not isinstance(loaded, dict):
                raise ValueError("configuration root must be an object")
            logger.debug(f"Loaded API configuration from {name}")
            config = deep_merge(default_config, loaded)
        except Exception as e:
            logger.error(f"Error loading API configuration from {config_path}: {e}. Trying next configuration source.")
            continue
        break
    else:
        logger.warning(f"No API configuration file found in {config_dir}, using defaults")
    
    # Blank out template placeholders so they are never sent as real credentials
    for service in config.values():
        if isinstance(service, dict):
            for field in ('api_key', 'email'):
                if _is_placeholder(service.get(field)):
                    service[field] = ""
    return config


# ---------------------------------------------------------------------------
# DOI extraction
# ---------------------------------------------------------------------------

# Pages searched for a DOI
_DOI_PAGES = 5

_DOI_CORE = r'10\.[0-9]{4,}(?:\.[0-9]+)*/[a-zA-Z0-9._()\-+/]+'
# Labelled forms: "doi.org/10.x/y", "https://dx.doi.org/10.x/y", "DOI: 10.x/y"
_LABELLED_DOI_RE = re.compile(r'(?:doi\.org/+|\bdoi\s*[:=]?\s*)(' + _DOI_CORE + ')', re.IGNORECASE)
# Bare forms: "10.x/y" not glued to a preceding alphanumeric character
_BARE_DOI_RE = re.compile(r'(?<![a-zA-Z0-9])(' + _DOI_CORE + ')')


def dois_in_text(text: str) -> List[str]:
    """
    All DOIs in a text, best first and without duplicates.

    Labelled DOIs ("DOI:", "doi.org/") come before bare ones; within each
    group the earliest position comes first. Results are normalized.
    """
    found: List[str] = []
    if not text:
        return found
    for regex in (_LABELLED_DOI_RE, _BARE_DOI_RE):
        for match in regex.finditer(text):  # earliest first
            doi = normalize_doi(match.group(1))
            if doi and doi not in found:
                found.append(doi)
    return found


def find_doi_in_pages(pages_text: Iterable[str]) -> Optional[str]:
    """
    Pick the DOI of a document from per-page text.

    The first page that contains any DOI wins. Within a page a labelled DOI
    ("DOI:", "doi.org/") beats a bare one; among equals the earliest position
    wins. The result is normalized.
    """
    for text in pages_text:
        dois = dois_in_text(text)
        if dois:
            return dois[0]
    return None


def reconcile_dois(primary: List[str], secondary: List[str]) -> Optional[str]:
    """
    Choose one page's DOI from two text extractions of the same page.

    ``primary`` comes from pdfplumber, ``secondary`` from PyMuPDF (both as
    returned by :func:`dois_in_text`). pdfplumber orders characters by
    position and can interleave two lines that sit very close together
    ("DOI 10.1108/IM" + "p-ISSN ..."), which cuts or garbles the DOI.
    PyMuPDF follows the content stream and does not mix lines.

    1. The pdfplumber DOI is kept when PyMuPDF also has it.
    2. When it is the start of a longer PyMuPDF DOI, the longer one wins,
       unless the extra part is only letters: PyMuPDF can glue the next word
       to a DOI ("...001Received"), and a word is not a lost DOI tail.
    3. When a PyMuPDF DOI is the start of it, it is kept (PyMuPDF cut it).
    4. Otherwise the pdfplumber DOI is not confirmed and PyMuPDF's first DOI wins.
    """
    if not primary:
        return secondary[0] if secondary else None
    first = primary[0]
    if not secondary or first in secondary:
        return first
    longer = [d for d in secondary if d.startswith(first)]
    if longer:
        best = max(longer, key=len)
        return first if best[len(first):].isalpha() else best
    if any(first.startswith(d) for d in secondary):
        return first
    return secondary[0]


# PyMuPDF is not thread-safe: every use in the package holds this lock
PYMUPDF_LOCK = threading.Lock()


def pymupdf_page_texts(pdf_path: Union[str, Path], max_pages: int) -> List[str]:
    """Text of the first ``max_pages`` pages read with PyMuPDF; [] when PyMuPDF cannot read the file."""
    logger = logging.getLogger('litorganizer.parsers')
    try:
        import pymupdf  # PyMuPDF
    except Exception as e:
        logger.debug(f"PyMuPDF not available: {e}")
        return []
    texts: List[str] = []
    try:
        with PYMUPDF_LOCK:
            with pymupdf.open(str(pdf_path)) as doc:
                for i in range(min(max_pages, doc.page_count)):
                    try:
                        texts.append(doc[i].get_text() or "")
                    except Exception as e:
                        logger.debug(f"PyMuPDF could not read page {i + 1} of {Path(pdf_path).name}: {e}")
                        texts.append("")
    except Exception as e:
        logger.debug(f"PyMuPDF could not open {Path(pdf_path).name}: {e}")
        return []
    return texts


_HTML_TAG_RE = re.compile(r'<[^>]+>')
_TITLE_WORD_MIN_LEN = 4
# Below this much text the PDF cannot be used to judge the title
_TITLE_CHECK_MIN_TEXT = 200
# Title words to check: fewer than this and the word test cannot judge
_TITLE_MIN_WORDS = 3
# Share of title words that must be in the text; below it the title is not there
_TITLE_WORD_SHARE = 0.7
# Pages searched for the title and authors (cover or notice page + first page of the article)
_TITLE_PAGES = 3
# Lines added by download platforms ("Downloaded from https://...", JSTOR notices).
# They are not the article's own text, so they do not count as text to judge by.
_BOILERPLATE_LINE_RE = re.compile(
    r'https?://|www\.|downloaded from|this content downloaded|terms and conditions|all use subject to',
    re.IGNORECASE)
# A title word also counts when a text word is this similar (behaviour/behavior,
# "Ecient" for "Efficient" when a PDF font has no text for its "ffi" ligature)
_TITLE_WORD_SIMILARITY = 0.8
_TITLE_STOPWORDS = frozenset({
    'with', 'from', 'into', 'over', 'that', 'this', 'their', 'than', 'what', 'when',
    'which', 'while', 'about', 'among', 'between', 'through', 'under', 'upon', 'using',
    'does', 'have', 'there', 'these', 'those', 'within', 'without', 'some', 'more',
})


def _compact(text: str) -> str:
    """Folded text with everything but letters and digits removed."""
    return re.sub(r'[\W_]+', '', _fold(text))


def _strip_boilerplate(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not _BOILERPLATE_LINE_RE.search(line))


def _latin_share(text: str) -> float:
    """Share of the letters in ``text`` that are Latin (1.0 when it has no letters)."""
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return 1.0
    return sum(1 for ch in letters if ch <= 'ɏ') / len(letters)


def _title_word_found(word: str, body_words: set, body_c: str) -> bool:
    if word in body_words or (len(word) >= 7 and word in body_c):
        return True
    for candidate in body_words:
        if abs(len(candidate) - len(word)) <= 3 and candidate[:1] == word[:1]:
            matcher = SequenceMatcher(None, word, candidate)
            if matcher.quick_ratio() >= _TITLE_WORD_SIMILARITY and matcher.ratio() >= _TITLE_WORD_SIMILARITY:
                return True
    return False


def title_in_text(title: str, text: str) -> Optional[bool]:
    """
    Whether a metadata title appears in the text of a PDF.

    Spaces, punctuation, hyphenation and line breaks are ignored, and so are
    download-platform lines (URLs, "Downloaded from ..."). The title counts as
    found when the whole title, or its main part before ':' / '?', is in the
    text, or when at least 70% of its words of four or more letters are (a
    word also counts when a text word is very similar to it).

    Returns None when the text cannot judge it: too little text or title, a
    text mostly in another script than the title (a journal that registers
    only an English title), or a title with too few words for the word test.
    False therefore means clear evidence that the PDF is a different work.
    """
    title = html.unescape(_HTML_TAG_RE.sub(' ', title or ''))
    text = _strip_boilerplate(text or '')
    title_c = _compact(title)
    body_c = _compact(text)
    if len(title_c) < 8 or len(body_c) < _TITLE_CHECK_MIN_TEXT:
        return None
    if title_c in body_c:
        return True
    main = re.split(r'[:?!]|\s[-–—]\s', title, maxsplit=1)[0]
    main_c = _compact(main)
    if len(main_c) >= 15 and main_c in body_c:
        return True
    if _latin_share(title) >= 0.5 and _latin_share(text) < 0.5:
        return None
    words = {w for w in _fold(title).split()
             if len(w) >= _TITLE_WORD_MIN_LEN and w not in _TITLE_STOPWORDS}
    if len(words) < _TITLE_MIN_WORDS:
        return None
    body_words = set(_fold(text).split())
    hits = sum(1 for w in words if _title_word_found(w, body_words, body_c))
    return hits / len(words) >= _TITLE_WORD_SHARE


def authors_in_text(authors: Any, text: str, max_authors: int = 3) -> bool:
    """True when the family name of one of the first authors is a word of the text."""
    words = set(_fold(_strip_boilerplate(text or '')).split())
    for author in normalize_authors(authors)[:max_authors]:
        if any(len(t) >= 3 and t in words for t in _family_tokens(author.get('family', ''))):
            return True
    return False


def title_found_in_pdf(pdf_path: Union[str, Path], title: str, max_pages: int = _TITLE_PAGES) -> Optional[bool]:
    """
    Check that ``title`` appears in the first pages of a PDF (see :func:`title_in_text`).

    Returns None when it cannot be checked (no readable text, e.g. a scan); never raises.
    """
    try:
        text = "\n".join(pymupdf_page_texts(pdf_path, max_pages))
        return title_in_text(title, text)
    except Exception as e:
        logging.getLogger('litorganizer.parsers').debug(f"Title check failed for {pdf_path}: {e}")
        return None


def metadata_found_in_pdf(pdf_path: Union[str, Path], metadata: Dict[str, Any],
                          max_pages: int = _TITLE_PAGES) -> Optional[bool]:
    """
    Check that DOI metadata describes this PDF: its title or one of its first authors is in the first pages.

    False only when the title is clearly absent (see :func:`title_in_text`) and none of
    the first three authors' family names appears either; that is the sign of a misread
    DOI that resolved to another work. A title translated by the registry, or a title
    the PDF has as an image, is still accepted through the authors.
    Returns None when it cannot be checked; never raises.
    """
    try:
        text = "\n".join(pymupdf_page_texts(pdf_path, max_pages))
        result = title_in_text(metadata.get('title') or '', text)
        if result is False and authors_in_text(metadata.get('authors'), text):
            return True
        return result
    except Exception as e:
        logging.getLogger('litorganizer.parsers').debug(f"Metadata check failed for {pdf_path}: {e}")
        return None


def _unwrap_error(exc: BaseException) -> BaseException:
    """
    Return the innermost pdfminer/OS error of ``exc``.

    pdfplumber >= 0.11 wraps pdfminer errors in PdfminerException(original).
    """
    seen = 0
    while seen < 5:
        seen += 1
        inner = None
        if type(exc).__name__ == 'PdfminerException' and exc.args and isinstance(exc.args[0], BaseException):
            inner = exc.args[0]
        elif exc.__cause__ is not None and not isinstance(exc, (OSError,)):
            inner = exc.__cause__
        if inner is None:
            break
        exc = inner
    return exc


def _classify_open_error(exc: BaseException, pdf_path: Path) -> Exception:
    """Map an error raised while opening/reading a PDF to PDFEncryptedError / PDFAccessError / PDFReadError."""
    inner = _unwrap_error(exc)
    if isinstance(inner, _PdfminerEncryptionError):
        return PDFEncryptedError(f"PDF is encrypted: {pdf_path.name}")
    if isinstance(inner, OSError) and not isinstance(inner, FileNotFoundError):
        return PDFAccessError(f"Cannot open PDF {pdf_path.name}: {inner}")
    return PDFReadError(f"Cannot read PDF {pdf_path.name}: {exc}")


def extract_doi(pdf_path: Union[str, Path], use_ocr: bool = False) -> Optional[str]:
    """
    Extract the DOI from a PDF file.

    Args:
        pdf_path (Union[str, Path]): Path to the PDF file
        use_ocr (bool): Whether to use OCR for scanned PDFs

    Returns:
        Optional[str]: Normalized DOI, or None when the PDF was read but holds no DOI

    Raises:
        PDFEncryptedError: the PDF is password protected
        PDFReadError: the PDF is corrupt, truncated or otherwise unreadable
    """
    logger = logging.getLogger('litorganizer.parsers')
    pdf_path = Path(pdf_path)

    try:
        pdf = pdfplumber.open(pdf_path)
    except Exception as e:
        raise _classify_open_error(e, pdf_path) from e

    try:
        with pdf:
            meta_doi = ""
            try:
                meta_doi = normalize_doi((pdf.metadata or {}).get('doi'))
            except Exception:
                meta_doi = ""
            if meta_doi.startswith('10.'):
                logger.debug(f"DOI found in metadata: {meta_doi}")
                return meta_doi

            pages_text: List[str] = []
            page_errors = 0
            page_count = len(pdf.pages)
            for i in range(min(_DOI_PAGES, page_count)):
                try:
                    pages_text.append(pdf.pages[i].extract_text() or "")
                except Exception as e:
                    if isinstance(_unwrap_error(e), _PdfminerEncryptionError):
                        raise PDFEncryptedError(f"PDF is encrypted: {pdf_path.name}") from e
                    page_errors += 1
                    logger.debug(f"Could not read page {i + 1} of {pdf_path.name}: {e}")
                    pages_text.append("")
            if page_count and page_errors == min(_DOI_PAGES, page_count):
                raise PDFReadError(f"Cannot read any page of {pdf_path.name}")

            # Second reading of the same pages; see reconcile_dois
            mupdf_text = pymupdf_page_texts(pdf_path, len(pages_text))
            for i, text in enumerate(pages_text):
                plumber_dois = dois_in_text(text)
                mupdf_dois = dois_in_text(mupdf_text[i]) if i < len(mupdf_text) else []
                doi = reconcile_dois(plumber_dois, mupdf_dois)
                if doi:
                    if plumber_dois and doi != plumber_dois[0]:
                        logger.info(f"DOI in {pdf_path.name}: pdfplumber read '{plumber_dois[0]}', "
                                    f"PyMuPDF read '{doi}'; using '{doi}'")
                    logger.debug(f"DOI found in text: {doi}")
                    return doi

            if not any(t.strip() for t in pages_text + mupdf_text) and use_ocr:
                logger.debug("No text extracted, trying OCR...")
                return extract_doi_with_ocr(pdf_path)
    except (PDFReadError, PDFEncryptedError):
        raise
    except Exception as e:
        raise _classify_open_error(e, pdf_path) from e

    logger.debug("No DOI found in PDF")
    return None


def check_ocr_system_tools() -> Optional[str]:
    """
    Check once whether the system programs OCR needs (Tesseract, Poppler) are present.

    Returns a warning text when one is missing, otherwise None. Returns None when the
    Python OCR packages are missing (OCR_MISSING_PACKAGES_WARNING covers that case).
    """
    if not OCR_AVAILABLE:
        return None
    try:
        pytesseract.get_tesseract_version()
    except pytesseract.TesseractNotFoundError:
        return ("OCR is enabled but the Tesseract program was not found. Install Tesseract "
                "and make sure it is on your PATH. Scanned PDFs will not be read.")
    except Exception:
        pass
    try:
        # image_to_string() uses English by default; without its language data OCR fails
        if 'eng' not in pytesseract.get_languages(config=''):
            return ("OCR is enabled but Tesseract has no English language data (eng.traineddata). "
                    "Install the Tesseract language data or set TESSDATA_PREFIX to its tessdata "
                    "folder. Scanned PDFs will not be read.")
    except Exception:
        pass
    if shutil.which('pdftoppm') is None:
        return ("OCR is enabled but Poppler (pdftoppm) was not found. Install Poppler "
                "and make sure it is on your PATH. Scanned PDFs will not be read.")
    return None


def extract_doi_with_ocr(pdf_path: Union[str, Path]) -> Optional[str]:
    """
    Extract the DOI from the first pages of a scanned PDF using OCR.

    Returns:
        Optional[str]: Normalized DOI or None if not found / OCR unavailable
    """
    logger = logging.getLogger('litorganizer.parsers')

    if not OCR_AVAILABLE:
        logger.warning(OCR_MISSING_PACKAGES_WARNING)
        return None

    try:
        logger.debug("Converting PDF to image for OCR...")
        images = convert_from_path(pdf_path, first_page=1, last_page=3)
        pages_text = [pytesseract.image_to_string(img) for img in images]
        doi = find_doi_in_pages(pages_text)
        if doi:
            logger.debug(f"DOI found with OCR: {doi}")
            return doi
        logger.debug("No DOI found with OCR")
        return None
    except pytesseract.TesseractNotFoundError:
        logger.warning(
            "OCR failed: the Tesseract program was not found. Install Tesseract and make sure "
            "it is on your PATH. Scanned PDFs will not be read."
        )
        return None
    except (_Pdf2ImageInfoNotInstalled, _Pdf2ImagePageCount) as e:
        logger.warning(
            "OCR failed: Poppler was not found or could not read the PDF. Install Poppler and make "
            f"sure it is on your PATH. Scanned PDFs will not be read. ({type(e).__name__})"
        )
        return None
    except Exception as e:
        logger.error(f"Error performing OCR: {e}")
        return None


# ---------------------------------------------------------------------------
# Metadata sources
# ---------------------------------------------------------------------------

_USER_AGENT = "LitOrganizer/1.0 (mailto:user@example.com)"


def _new_metadata(doi: str, source: str) -> Dict[str, Any]:
    """Return an empty metadata dict following the C1 schema."""
    return {
        "doi": doi,
        "title": "",
        "authors": [],
        "year": "",
        "journal": "",
        "volume": "",
        "issue": "",
        "pages": "",
        "subjects": [],
        "category": "",
        "source": source,
    }


def _finalize(metadata: Dict[str, Any]) -> Dict[str, Any]:
    """Drop empty subjects and set the ``category`` alias to subjects[0]."""
    subjects = []
    for s in metadata.get("subjects") or []:
        s = _clean_str(s)
        if s and s not in subjects:
            subjects.append(s)
    metadata["subjects"] = subjects
    metadata["category"] = subjects[0] if subjects else ""
    return metadata


def _page_range(first: Any, last: Any) -> str:
    first, last = _clean_str(first), _clean_str(last)
    if first and last and first != last:
        return f"{first}-{last}"
    return first or last


def _resolve_config(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    return config if config is not None else load_api_config()


# Crossref record types of a journal, series or issue rather than one work.
# A DOI cut short by a bad text extraction can land on one (10.1108/IMDS-... -> 10.1108/im).
CONTAINER_RECORD_TYPES = frozenset({
    "journal", "journal-volume", "journal-issue", "book-series", "book-set",
    "proceedings-series", "report-series",
})


def _crossref_year(item: Dict[str, Any]) -> str:
    for field in ("published-print", "published-online", "issued", "created"):
        parts = (item.get(field) or {}).get("date-parts")
        if parts and parts[0] and parts[0][0]:
            return str(parts[0][0])
    return ""


def _parse_crossref_item(item: Dict[str, Any], doi: str, source: str) -> Dict[str, Any]:
    """Convert a Crossref work record to a C1 metadata dict."""
    metadata = _new_metadata(doi, source)
    titles = item.get("title") or []
    metadata["title"] = _clean_str(titles[0]) if titles else ""
    authors = []
    for author in item.get("author") or []:
        family = _clean_str(author.get("family"))
        given = _clean_str(author.get("given"))
        if not family:
            family, given = _clean_str(author.get("name")), ""  # organisation
        if family:
            authors.append({"family": family, "given": given})
    metadata["authors"] = authors
    metadata["year"] = _crossref_year(item)
    containers = item.get("container-title") or []
    metadata["journal"] = _clean_str(containers[0]) if containers else ""
    metadata["volume"] = _clean_str(item.get("volume"))
    metadata["issue"] = _clean_str(item.get("issue"))
    metadata["pages"] = _clean_str(item.get("page"))
    metadata["subjects"] = list(item.get("subject") or [])
    return _finalize(metadata)


def search_crossref_by_title(
    title: str,
    authors: Optional[List[Any]] = None,
    year: Optional[Any] = None,
    config: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Search Crossref by title (query.bibliographic) and validate the result.

    A candidate is accepted only if its title similarity is >= 0.80 and it does
    not clearly contradict what is known: when both years are known they may
    differ by at most 2, and when both author lists are known at least one
    family name must match (after ASCII folding and lowercasing).

    Args:
        title: Title extracted from the PDF content
        authors: Author names (strings or {"family","given"} dicts), optional
        year: Publication year, optional
        config: Already loaded API configuration (loaded when None)

    Returns:
        Metadata dict with source='crossref_title_search', or None. None as
        well when Crossref is disabled in the configuration.
    """
    from difflib import SequenceMatcher

    logger = logging.getLogger('litorganizer.parsers')
    config = _resolve_config(config)

    if not (config.get("crossref") or {}).get("enabled", True):
        logger.debug("Crossref is disabled in configuration, skipping title search.")
        return None

    if not title or len(title.strip()) < 10:
        logger.debug("Title too short for Crossref title search, skipping.")
        return None

    known_authors = normalize_authors(authors)
    known_year = _parse_year(year)

    logger.info(f"[DOI FALLBACK] Searching Crossref by title: {title[:80]}...")

    try:
        time.sleep(0.5)  # rate limiting

        query = title.strip()
        if known_authors:
            query += " " + " ".join(a["family"] for a in known_authors[:2])

        headers = {"User-Agent": _USER_AGENT, "Accept": "application/json"}
        response = requests.get(
            "https://api.crossref.org/works",
            headers=headers,
            params={"query.bibliographic": query, "rows": 5},
            timeout=15,
        )
        if response.status_code != 200:
            logger.warning(f"Crossref title search failed, status: {response.status_code}")
            return None

        items = (response.json().get("message") or {}).get("items") or []
        if not items:
            logger.info("[DOI FALLBACK] No results from Crossref title search.")
            return None

        title_lower = title.strip().lower()
        best, best_ratio, best_top_ratio = None, 0.0, 0.0
        for item in items:
            item_titles = item.get("title") or []
            if not item_titles or item.get("type") in CONTAINER_RECORD_TYPES:
                continue
            ratio = SequenceMatcher(None, title_lower, item_titles[0].lower()).ratio()
            best_top_ratio = max(best_top_ratio, ratio)
            if ratio < 0.80:
                continue
            candidate = _parse_crossref_item(item, _clean_str(item.get("DOI")), "crossref_title_search")
            cand_year = _parse_year(candidate["year"])
            if known_year and cand_year and abs(known_year - cand_year) > 2:
                logger.info(f"[DOI FALLBACK] Rejecting candidate: year {cand_year} vs {known_year}.")
                continue
            if known_authors and candidate["authors"] and \
                    not _families_overlap(known_authors, candidate["authors"]):
                logger.info("[DOI FALLBACK] Rejecting candidate: no common author family name.")
                continue
            if ratio > best_ratio:
                best, best_ratio = candidate, ratio

        if best is None:
            logger.info(f"[DOI FALLBACK] No acceptable match (best similarity {best_top_ratio:.2f}).")
            return None

        best["doi"] = normalize_doi(best["doi"])
        best["match_similarity"] = round(best_ratio, 3)
        logger.info(f"[DOI FALLBACK] Crossref title match found! Similarity: {best_ratio:.2f}")
        return best

    except Exception as e:
        logger.error(f"[DOI FALLBACK] Crossref title search error: {e}")
        return None


def get_metadata_from_crossref(doi: str, config: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """
    Retrieve metadata from the Crossref API using a DOI.

    Args:
        doi (str): Digital Object Identifier
        config: Already loaded API configuration (unused; kept for a uniform signature)

    Returns:
        Optional[Dict[str, Any]]: Metadata dictionary or None if retrieval fails
    """
    logger = logging.getLogger('litorganizer.parsers')
    doi = normalize_doi(doi) or doi
    logger.debug(f"Querying Crossref API for DOI: {doi}")

    try:
        url = f"https://api.crossref.org/works/{_doi_path(doi)}"
        headers = {"User-Agent": _USER_AGENT, "Accept": "application/json"}

        response = requests.get(url, headers=headers, timeout=10)
        _note_response(response)
        if response.status_code != 200:
            logger.warning(f"Failed to retrieve data from Crossref. Status code: {response.status_code}")
            return None
        item = response.json().get("message") or {}
        if item.get("type") in CONTAINER_RECORD_TYPES:
            logger.warning(f"DOI {doi} is a Crossref '{item.get('type')}' record "
                           f"('{_clean_str((item.get('title') or [''])[0])}'), not an article; ignoring it.")
            return None
        metadata = _parse_crossref_item(item, doi, "crossref")
        logger.debug(f"Successfully retrieved metadata from Crossref: {metadata}")
        return metadata

    except Exception as e:
        _note_exception(e)
        logger.error(f"Error querying Crossref API: {e}")
        return None


def get_metadata_from_openalex(doi: str, config: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """
    Retrieve metadata from the OpenAlex API using a DOI.

    Args:
        doi (str): Digital Object Identifier
        config: Already loaded API configuration (loaded when None)

    Returns:
        Optional[Dict[str, Any]]: Metadata dictionary or None if retrieval fails
    """
    logger = logging.getLogger('litorganizer.parsers')
    doi = normalize_doi(doi) or doi
    logger.debug(f"Querying OpenAlex API for DOI: {doi}")

    config = _resolve_config(config)
    email = (config.get("openalex") or {}).get("email", "user@example.com")
    ua = f"LitOrganizer/1.0 (mailto:{email})" if email else "LitOrganizer/1.0"

    try:
        url = f"https://api.openalex.org/works/https://doi.org/{_doi_path(doi)}"
        headers = {"User-Agent": ua, "Accept": "application/json"}

        response = requests.get(url, headers=headers, timeout=10)
        _note_response(response)
        if response.status_code == 404:
            logger.warning(f"DOI {doi} not found in OpenAlex (404).")
            return None
        if response.status_code != 200:
            logger.warning(f"Failed to retrieve data from OpenAlex. Status code: {response.status_code}")
            return None

        data = response.json()
        if (data.get("type_crossref") in CONTAINER_RECORD_TYPES
                or (data.get("type") == "paratext" and not data.get("authorships"))):
            logger.warning(f"DOI {doi} is an OpenAlex '{data.get('type')}' record without authors "
                           f"('{_clean_str(data.get('title'))}'), not an article; ignoring it.")
            return None
        metadata = _new_metadata(doi, "openalex")
        metadata["title"] = _clean_str(data.get("title"))

        authors = []
        for authorship in data.get("authorships") or []:
            name = _clean_str((authorship.get("author") or {}).get("display_name"))
            if name:
                authors.append(_split_full_name(name))
        metadata["authors"] = [a for a in authors if a["family"]]

        pub_date = _clean_str(data.get("publication_date"))
        if pub_date:
            metadata["year"] = pub_date.split("-")[0]
        elif data.get("publication_year"):
            metadata["year"] = _clean_str(data.get("publication_year"))

        source = ((data.get("primary_location") or {}).get("source")) or {}
        journal_name = source.get("display_name") or (data.get("host_venue") or {}).get("display_name")
        metadata["journal"] = _clean_str(journal_name)

        biblio = data.get("biblio") or {}
        metadata["volume"] = _clean_str(biblio.get("volume"))
        metadata["issue"] = _clean_str(biblio.get("issue"))
        metadata["pages"] = _page_range(biblio.get("first_page"), biblio.get("last_page"))

        # Subjects: concepts first (keeps existing by_subject folder names), primary topic as fallback
        subjects: List[str] = []
        concepts = sorted(data.get("concepts") or [], key=lambda c: c.get("score") or 0, reverse=True)
        for concept in concepts:
            if (concept.get("score") or 0) > 0.4 and concept.get("display_name"):
                subjects.append(concept["display_name"])
        if subjects:
            logger.info(f"Subjects from OpenAlex Concepts: {subjects}")
        else:
            topic_name = (data.get("primary_topic") or {}).get("display_name")
            if topic_name:
                subjects.append(topic_name)
                logger.info(f"Subject from OpenAlex Primary Topic: {topic_name}")
            else:
                logger.warning("No category/subject could be determined from OpenAlex data")
        metadata["subjects"] = subjects

        _finalize(metadata)
        logger.debug(f"Parsed OpenAlex metadata: {metadata}")
        return metadata

    except Exception as e:
        _note_exception(e)
        logger.error(f"Error querying OpenAlex API: {e}")
        return None


def _datacite_author(creator: Dict[str, Any]) -> Optional[Dict[str, str]]:
    family = _clean_str(creator.get("familyName"))
    if family:
        return {"family": family, "given": _clean_str(creator.get("givenName"))}
    name = _clean_str(creator.get("name"))
    if not name:
        return None
    if ',' in name and creator.get("nameType") != "Organizational":
        family, _, given = name.partition(',')
        return {"family": family.strip(), "given": given.strip()} if family.strip() else None
    return {"family": name, "given": ""}  # organisation or unsplittable name


def get_metadata_from_datacite(doi: str, config: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """
    Retrieve metadata from the DataCite API using a DOI.

    Args:
        doi (str): Digital Object Identifier
        config: Already loaded API configuration (unused; kept for a uniform signature)

    Returns:
        Optional[Dict[str, Any]]: Metadata dictionary or None if retrieval fails
    """
    logger = logging.getLogger('litorganizer.parsers')
    doi = normalize_doi(doi) or doi
    logger.debug(f"Querying DataCite API for DOI: {doi}")

    try:
        url = f"https://api.datacite.org/dois/{_doi_path(doi)}"
        headers = {"User-Agent": _USER_AGENT, "Accept": "application/vnd.api+json"}

        response = requests.get(url, headers=headers, timeout=10)
        _note_response(response)
        if response.status_code != 200:
            logger.warning(f"Failed to retrieve data from DataCite. Status code: {response.status_code}")
            return None

        data = response.json()
        if "data" not in data or "attributes" not in data["data"]:
            logger.warning("Invalid response format from DataCite API")
            return None
        attributes = data["data"]["attributes"]

        metadata = _new_metadata(doi, "datacite")
        titles = attributes.get("titles") or []
        if titles:
            metadata["title"] = _clean_str(titles[0].get("title"))

        authors = [_datacite_author(c) for c in attributes.get("creators") or []]
        metadata["authors"] = [a for a in authors if a]

        metadata["year"] = _clean_str(attributes.get("publicationYear"))

        container = attributes.get("container") or {}
        metadata["journal"] = _clean_str(container.get("title"))
        metadata["volume"] = _clean_str(container.get("volume"))
        metadata["issue"] = _clean_str(container.get("issue"))
        metadata["pages"] = _page_range(container.get("firstPage"), container.get("lastPage"))

        metadata["subjects"] = [s.get("subject") for s in attributes.get("subjects") or []
                                if isinstance(s, dict) and s.get("subject")]
        _finalize(metadata)
        logger.debug("Successfully retrieved metadata from DataCite")
        return metadata

    except Exception as e:
        _note_exception(e)
        logger.error(f"Error querying DataCite API: {e}")
        return None


def _parse_epmc_author_string(author_string: str) -> List[Dict[str, str]]:
    """Parse Europe PMC authorString ("Smith JA, Doe B.") into author dicts."""
    authors = []
    for part in (author_string or "").split(", "):
        part = part.strip().rstrip('.').strip()
        if not part:
            continue
        tokens = part.split()
        if len(tokens) > 1 and tokens[-1].isalpha() and tokens[-1].isupper() and len(tokens[-1]) <= 4:
            authors.append({"family": " ".join(tokens[:-1]), "given": tokens[-1]})
        else:
            authors.append({"family": part, "given": ""})
    return authors


def get_metadata_from_europepmc(doi: str, config: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """
    Retrieve metadata from the Europe PMC API using a DOI.

    Args:
        doi (str): Digital Object Identifier
        config: Already loaded API configuration (unused; kept for a uniform signature)

    Returns:
        Optional[Dict[str, Any]]: Metadata dictionary or None if retrieval fails
    """
    logger = logging.getLogger('litorganizer.parsers')
    doi = normalize_doi(doi) or doi
    logger.debug(f"Querying Europe PMC API for DOI: {doi}")

    try:
        response = requests.get(
            "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
            params={"query": f"DOI:{doi}", "format": "json", "resultType": "core"},
            timeout=10,
        )
        _note_response(response)
        if response.status_code != 200:
            logger.warning(f"Failed to retrieve data from Europe PMC. Status code: {response.status_code}")
            return None

        results = ((response.json().get("resultList") or {}).get("result")) or []
        if not results:
            logger.warning("No results found in Europe PMC API")
            return None
        result = next((r for r in results if normalize_doi(r.get("doi")) == doi), results[0])

        metadata = _new_metadata(doi, "europepmc")
        metadata["title"] = _clean_str(result.get("title"))

        authors = []
        for author in (result.get("authorList") or {}).get("author") or []:
            family = _clean_str(author.get("lastName"))
            given = _clean_str(author.get("firstName"))
            if not family:
                family, given = _clean_str(author.get("collectiveName")), ""
            if family:
                authors.append({"family": family, "given": given})
        if not authors:
            authors = _parse_epmc_author_string(_clean_str(result.get("authorString")))
        metadata["authors"] = authors

        journal_info = result.get("journalInfo") or {}
        metadata["year"] = _clean_str(result.get("pubYear") or journal_info.get("yearOfPublication"))
        metadata["journal"] = _clean_str(
            result.get("journalTitle") or (journal_info.get("journal") or {}).get("title"))
        metadata["volume"] = _clean_str(result.get("journalVolume") or journal_info.get("volume"))
        metadata["issue"] = _clean_str(result.get("issue") or journal_info.get("issue"))
        metadata["pages"] = _clean_str(result.get("pageInfo"))

        metadata["subjects"] = list((result.get("keywordList") or {}).get("keyword") or [])
        _finalize(metadata)
        logger.debug("Successfully retrieved metadata from Europe PMC")
        return metadata

    except Exception as e:
        _note_exception(e)
        logger.error(f"Error querying Europe PMC API: {e}")
        return None


def _as_list(value: Any) -> List[Any]:
    """Scopus returns a single object instead of a list when there is one item."""
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def get_metadata_from_scopus(doi: str, config: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """
    Retrieve metadata from the Scopus API using a DOI. Requires an API key.

    Args:
        doi (str): Digital Object Identifier
        config: Already loaded API configuration (loaded when None)

    Returns:
        Optional[Dict[str, Any]]: Metadata dictionary or None if retrieval fails
    """
    logger = logging.getLogger('litorganizer.parsers')
    doi = normalize_doi(doi) or doi

    config = _resolve_config(config)
    scopus_cfg = config.get("scopus") or {}
    if not scopus_cfg.get("enabled", False):
        logger.debug("Scopus API is disabled in configuration")
        return None
    api_key = scopus_cfg.get("api_key", "")
    if not api_key:
        logger.warning("Scopus API key is not configured")
        return None

    logger.debug(f"Querying Scopus API for DOI: {doi}")

    try:
        url = f"https://api.elsevier.com/content/abstract/doi/{_doi_path(doi)}"
        headers = {"X-ELS-APIKey": api_key, "Accept": "application/json"}

        response = requests.get(url, headers=headers, timeout=10)
        _note_response(response)
        if response.status_code in (401, 403):
            logger.warning("Authentication failed for Scopus API (invalid API key)")
            return None
        if response.status_code != 200:
            logger.warning(f"Failed to retrieve data from Scopus. Status code: {response.status_code}")
            return None

        data = response.json()
        if "abstracts-retrieval-response" not in data:
            logger.warning("Invalid response format from Scopus API")
            return None
        abstract_data = data["abstracts-retrieval-response"] or {}
        coredata = abstract_data.get("coredata") or {}

        metadata = _new_metadata(doi, "scopus")
        metadata["title"] = _clean_str(coredata.get("dc:title"))

        authors = []
        for author in _as_list((abstract_data.get("authors") or {}).get("author")):
            family = _clean_str(author.get("ce:surname"))
            given = _clean_str(author.get("ce:given-name"))
            if family:
                authors.append({"family": family, "given": given})
        metadata["authors"] = authors

        metadata["year"] = _clean_str(coredata.get("prism:coverDate")).split("-")[0]
        metadata["journal"] = _clean_str(coredata.get("prism:publicationName"))
        metadata["volume"] = _clean_str(coredata.get("prism:volume"))
        metadata["issue"] = _clean_str(coredata.get("prism:issueIdentifier"))
        metadata["pages"] = _clean_str(coredata.get("prism:pageRange"))

        areas = _as_list((abstract_data.get("subject-areas") or {}).get("subject-area"))
        metadata["subjects"] = [a.get("$") for a in areas if isinstance(a, dict) and a.get("$")]
        _finalize(metadata)
        logger.debug("Successfully retrieved metadata from Scopus")
        return metadata

    except Exception as e:
        _note_exception(e)
        logger.error(f"Error querying Scopus API: {e}")
        return None


def get_metadata_from_semantic_scholar(doi: str, config: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """
    Retrieve metadata from the Semantic Scholar API using a DOI.
    An API key is optional (higher rate limits).

    Args:
        doi (str): Digital Object Identifier
        config: Already loaded API configuration (loaded when None)

    Returns:
        Optional[Dict[str, Any]]: Metadata dictionary or None if retrieval fails
    """
    logger = logging.getLogger('litorganizer.parsers')
    doi = normalize_doi(doi) or doi

    config = _resolve_config(config)
    ss_cfg = config.get("semantic_scholar") or {}
    if not ss_cfg.get("enabled", True):
        logger.debug("Semantic Scholar API is disabled in configuration")
        return None
    api_key = ss_cfg.get("api_key", "")

    logger.debug(f"Querying Semantic Scholar API for DOI: {doi}")

    try:
        url = f"https://api.semanticscholar.org/graph/v1/paper/DOI:{_doi_path(doi)}"
        params = {"fields": "title,authors,year,journal,venue,publicationTypes,fieldsOfStudy"}
        headers = {"Accept": "application/json"}
        if api_key:
            headers["x-api-key"] = api_key

        response = requests.get(url, headers=headers, params=params, timeout=10)
        _note_response(response)
        if response.status_code != 200:
            logger.warning(f"Failed to retrieve data from Semantic Scholar. Status code: {response.status_code}")
            return None

        data = response.json()
        metadata = _new_metadata(doi, "semantic_scholar")
        metadata["title"] = _clean_str(data.get("title"))

        authors = [_split_full_name(_clean_str(a.get("name"))) for a in data.get("authors") or []
                   if isinstance(a, dict)]
        metadata["authors"] = [a for a in authors if a["family"]]

        metadata["year"] = _clean_str(data.get("year"))

        journal = data.get("journal") or {}
        metadata["journal"] = _clean_str(journal.get("name")) or _clean_str(data.get("venue"))
        metadata["volume"] = _clean_str(journal.get("volume"))
        metadata["pages"] = _clean_str(journal.get("pages"))

        metadata["subjects"] = list(data.get("fieldsOfStudy") or [])
        _finalize(metadata)
        logger.debug("Successfully retrieved metadata from Semantic Scholar")
        return metadata

    except Exception as e:
        _note_exception(e)
        logger.error(f"Error querying Semantic Scholar API: {e}")
        return None


def get_metadata_from_unpaywall(doi: str, config: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """
    Retrieve (partial) metadata from the Unpaywall API using a DOI. Requires an email.

    Args:
        doi (str): Digital Object Identifier
        config: Already loaded API configuration (loaded when None)

    Returns:
        Optional[Dict[str, Any]]: Metadata dictionary or None if retrieval fails
    """
    logger = logging.getLogger('litorganizer.parsers')
    doi = normalize_doi(doi) or doi

    config = _resolve_config(config)
    up_cfg = config.get("unpaywall") or {}
    if not up_cfg.get("enabled", False):
        logger.debug("Unpaywall API is disabled in configuration")
        return None
    email = up_cfg.get("email", "")
    if not email:
        logger.warning("Unpaywall email is not configured")
        return None

    logger.debug(f"Querying Unpaywall API for DOI: {doi}")

    try:
        url = f"https://api.unpaywall.org/v2/{_doi_path(doi)}"
        response = requests.get(url, params={"email": email}, timeout=10)
        _note_response(response)
        if response.status_code != 200:
            logger.warning(f"Failed to retrieve data from Unpaywall. Status code: {response.status_code}")
            return None

        data = response.json()
        metadata = _new_metadata(doi, "unpaywall")
        metadata["title"] = _clean_str(data.get("title"))
        metadata["year"] = _clean_str(data.get("year"))
        metadata["journal"] = _clean_str(data.get("journal_name"))
        metadata["volume"] = _clean_str(data.get("journal_volume"))
        metadata["issue"] = _clean_str(data.get("journal_issue"))
        metadata["authors"] = normalize_authors(data.get("z_authors"))
        _finalize(metadata)
        logger.debug("Successfully retrieved partial metadata from Unpaywall")
        return metadata

    except Exception as e:
        _note_exception(e)
        logger.error(f"Error querying Unpaywall API: {e}")
        return None


_MERGE_FIELDS = ("authors", "year", "journal", "volume", "issue", "pages", "subjects")


def _metadata_is_complete(metadata: Dict[str, Any]) -> bool:
    """Enough information that further sources are not needed."""
    return bool(
        metadata.get("title") and metadata.get("authors") and metadata.get("year")
        and metadata.get("subjects") and metadata.get("journal")
        and (metadata.get("volume") or metadata.get("pages"))
    )


def get_metadata_from_multiple_sources(doi: str, config: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """
    Retrieve metadata for a DOI from several sources and merge the results.

    Sources are tried in order (OpenAlex, Crossref, DataCite, Europe PMC,
    Semantic Scholar, Scopus, Unpaywall). A source only counts when it returns
    a title. The first such source is the base; later sources fill fields that
    are still empty (authors, year, journal, volume, issue, pages, subjects).
    The chain stops early once the record is complete. ``source`` of the result
    lists the contributing sources joined with '+'.

    Args:
        doi (str): Digital Object Identifier
        config: Already loaded API configuration (loaded when None)

    Returns:
        Optional[Dict[str, Any]]: Merged metadata or None if every source failed

    Raises:
        MetadataNetworkError: no source answered and only transient failures occurred
    """
    logger = logging.getLogger('litorganizer.parsers')
    doi = normalize_doi(doi) or doi
    logger.info(f"Attempting to retrieve metadata for DOI: {doi} from multiple sources")
    _reset_net()

    config = _resolve_config(config)

    # (config key, fetch function, enabled by default, required credential field)
    chain = [
        ("openalex", get_metadata_from_openalex, True, None),
        ("crossref", get_metadata_from_crossref, True, None),
        ("datacite", get_metadata_from_datacite, True, None),
        ("europepmc", get_metadata_from_europepmc, True, None),
        ("semantic_scholar", get_metadata_from_semantic_scholar, True, None),
        ("scopus", get_metadata_from_scopus, False, "api_key"),
        ("unpaywall", get_metadata_from_unpaywall, False, "email"),
    ]

    merged: Optional[Dict[str, Any]] = None
    contributors: List[str] = []

    for name, fetch, default_enabled, credential in chain:
        section = config.get(name) or {}
        if not section.get("enabled", default_enabled):
            continue
        if credential and not section.get(credential):
            continue

        metadata = fetch(doi, config)
        if not metadata or not metadata.get("title"):
            continue
        logger.info(f"Retrieved metadata from {name} for DOI: {doi}")

        if merged is None:
            merged = dict(metadata)
            contributors.append(metadata.get("source") or name)
        else:
            filled = False
            for field in _MERGE_FIELDS:
                if not merged.get(field) and metadata.get(field):
                    merged[field] = metadata[field]
                    filled = True
            if filled:
                contributors.append(metadata.get("source") or name)

        if _metadata_is_complete(merged):
            break

    if merged is not None:
        merged["doi"] = doi
        merged["source"] = "+".join(contributors)
        return _finalize(merged)

    if _net.transient > 0 and _net.definitive == 0:
        logger.error(f"All metadata sources unreachable for DOI: {doi}")
        raise MetadataNetworkError("all metadata sources unreachable")
    logger.warning(f"Failed to retrieve metadata from any source for DOI: {doi}")
    return None


def has_sufficient_metadata(metadata: Optional[Dict[str, Any]]) -> bool:
    """
    Check whether metadata is good enough to name a file.

    A title is required, plus either at least one author with a non-empty
    family name or a (non-empty, digit-containing) year.
    """
    if not metadata or not isinstance(metadata, dict):
        return False
    if not _clean_str(metadata.get('title')):
        return False
    if first_author_family(metadata):
        return True
    return bool(re.search(r'\d', _clean_str(metadata.get('year'))))
