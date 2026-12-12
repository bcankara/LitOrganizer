"""
Google Gemini client for LitOrganizer.

Provides model listing, default model selection and metadata extraction from
PDF text. The API key is only ever sent in the ``x-goog-api-key`` header and is
masked in every log line and exception message.
"""

import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import pdfplumber
import requests

logger = logging.getLogger('litorganizer.gemini')

BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
LAST_RESORT_MODEL = "gemini-flash-latest"
MIN_REQUEST_INTERVAL = 0.5     # seconds between request starts (process wide)
MAX_QUOTA_ATTEMPTS = 3
MAX_BACKOFF = 30.0

_ALLOWLIST_RE = re.compile(r'^gemini-\d+(\.\d+)?-flash(-lite)?$')
_STABLE_FLASH_RE = re.compile(r'^gemini-\d+(\.\d+)?-flash$')
_STABLE_FLASH_LITE_RE = re.compile(r'^gemini-\d+(\.\d+)?-flash-lite$')
_VERSION_RE = re.compile(r'^gemini-(\d+(?:\.\d+)?)')
_EXCLUDED_WORDS = ("embedding", "imagen", "veo", "tts", "image", "audio",
                   "live", "aqa", "robotics", "computer-use")
_UNSTABLE_WORDS = ("preview", "exp", "latest")


# --------------------------------------------------------------------------
# Exceptions
# --------------------------------------------------------------------------

class GeminiError(Exception):
    """Base class for Gemini client errors."""


class GeminiAuthError(GeminiError):
    """Invalid API key or missing permission."""


class GeminiQuotaError(GeminiError):
    """Rate limit / quota exceeded or service overloaded."""

    def __init__(self, message: str = "", retry_after: Optional[float] = None):
        super().__init__(message)
        self.retry_after = retry_after


class GeminiModelNotFound(GeminiError):
    """The requested model does not exist or is unavailable."""


class GeminiNetworkError(GeminiError):
    """Network level failure (connection error, timeout)."""


class _SchemaRejected(GeminiError):
    """Request rejected because of responseSchema (internal)."""


# --------------------------------------------------------------------------
# Session state (module level, guarded by _lock)
# --------------------------------------------------------------------------

_lock = threading.Lock()
_discover_lock = threading.Lock()         # serialises model listing (network)
_rate_lock = threading.Lock()
_next_start = 0.0
_default_model: Optional[str] = None      # auto-chosen model for this session
_fallbacks: Dict[str, str] = {}           # saved model -> replacement
_active_model: Optional[str] = None
_disabled_reason: Optional[str] = None
_fallback_used = False
_list_failures = 0                        # consecutive failed model listings
MAX_LIST_FAILURES = 3                     # after this, stick to LAST_RESORT_MODEL


def reset_session() -> None:
    """Clear per-run state (call at the start of each processing run)."""
    global _default_model, _fallbacks, _active_model, _disabled_reason, _fallback_used
    global _list_failures
    with _lock:
        _default_model = None
        _fallbacks = {}
        _active_model = None
        _disabled_reason = None
        _fallback_used = False
        _list_failures = 0


def get_status() -> Dict[str, Any]:
    with _lock:
        return {
            "active_model": _active_model,
            "disabled_reason": _disabled_reason,
            "fallback_used": _fallback_used,
        }


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def _mask(text: Any, api_key: Optional[str]) -> str:
    s = str(text)
    if api_key:
        s = s.replace(api_key, "***")
    s = re.sub(r'([?&]key=)[^&\s]+', r'\1***', s)
    s = re.sub(r'AIza[0-9A-Za-z_\-]{20,}', '***', s)
    return s


def _headers(api_key: str) -> Dict[str, str]:
    return {"x-goog-api-key": api_key, "Content-Type": "application/json"}


def _rate_limit() -> None:
    """Allow at most one request start per MIN_REQUEST_INTERVAL across threads."""
    global _next_start
    with _rate_lock:
        now = time.monotonic()
        wait = _next_start - now
        start = max(now, _next_start)
        _next_start = start + MIN_REQUEST_INTERVAL
        if wait > 0:
            time.sleep(wait)


def _error_text(resp) -> str:
    try:
        return resp.text or ""
    except Exception:
        return ""


def _parse_retry_after(resp) -> Optional[float]:
    try:
        value = resp.headers.get("Retry-After")
    except Exception:
        return None
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return None


def _raise_for_response(resp, api_key: str, model: Optional[str] = None) -> None:
    """Map a non-200 response to a Gemini exception (no-op for 200)."""
    status = resp.status_code
    if status == 200:
        return
    body = _mask(_error_text(resp), api_key)
    snippet = body[:300]
    lower = body.lower()
    if status == 401 or status == 403 or (status == 400 and (
            "api key not valid" in lower or "api_key_invalid" in lower
            or "api key expired" in lower or "failed_precondition" in lower)):
        raise GeminiAuthError(f"HTTP {status}: {snippet}")
    if status in (429, 503):
        raise GeminiQuotaError(f"HTTP {status}: {snippet}", _parse_retry_after(resp))
    if model is not None:
        if status == 400 and ("responseschema" in lower or "response_schema" in lower):
            raise _SchemaRejected(f"HTTP {status}: {snippet}")
        if status == 404 or (status == 400 and "not_found" in lower):
            raise GeminiModelNotFound(f"HTTP {status}: {snippet}")
    raise GeminiError(f"HTTP {status}: {snippet}")


def _http(method: str, url: str, api_key: str, timeout: float, **kwargs):
    """Perform a request, mapping network exceptions."""
    try:
        if method == "GET":
            return requests.get(url, headers=_headers(api_key), timeout=timeout, **kwargs)
        return requests.post(url, headers=_headers(api_key), timeout=timeout, **kwargs)
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
        raise GeminiNetworkError(_mask(e, api_key)) from None
    except requests.exceptions.RequestException as e:
        raise GeminiError(_mask(e, api_key)) from None
    except (UnicodeError, ValueError):
        # e.g. a non-Latin-1 character (smart quote) pasted into the key header
        raise GeminiAuthError("The API key contains invalid characters") from None


def _version_of(model_id: str):
    m = _VERSION_RE.match(model_id)
    if not m:
        return (0,)
    return tuple(int(p) for p in m.group(1).split("."))


def _sort_key(item: Dict[str, Any]):
    mid = item["id"]
    ver = _version_of(mid)
    # negate for descending version; flash before flash-lite; stable before unstable
    neg = tuple(-v for v in ver) + (0,) * (3 - len(ver))
    lite = 1 if "flash-lite" in mid else 0
    unstable = 1 if any(w in mid for w in _UNSTABLE_WORDS) else 0
    return (neg, lite, unstable, mid)


# --------------------------------------------------------------------------
# Model listing
# --------------------------------------------------------------------------

def list_gemini_models(api_key: str, include_all: bool = False, timeout: float = 10) -> List[Dict[str, Any]]:
    """List Gemini models that support generateContent."""
    if not api_key:
        raise GeminiAuthError("No API key provided")

    models: List[Dict[str, Any]] = []
    page_token: Optional[str] = None
    deadline = time.monotonic() + max(float(timeout), 1.0) * 2  # total budget
    for _ in range(20):  # hard cap on pages
        if time.monotonic() > deadline:
            raise GeminiNetworkError("Timed out while listing models")
        params = {"pageSize": 1000}
        if page_token:
            params["pageToken"] = page_token
        resp = _http("GET", f"{BASE_URL}/models", api_key, timeout, params=params)
        _raise_for_response(resp, api_key)
        try:
            data = resp.json()
        except ValueError:
            raise GeminiError("Invalid JSON in model list response") from None

        for raw in data.get("models", []) or []:
            name = str(raw.get("name", ""))
            mid = name[len("models/"):] if name.startswith("models/") else name
            methods = raw.get("supportedGenerationMethods") or raw.get("supportedActions") or []
            if "generateContent" not in methods:
                continue
            recommended = bool(_ALLOWLIST_RE.match(mid))
            if include_all:
                if not mid.startswith("gemini-"):
                    continue
                if any(w in mid for w in _EXCLUDED_WORDS):
                    continue
            elif not recommended:
                continue
            models.append({
                "id": mid,
                "display_name": raw.get("displayName", mid),
                "description": raw.get("description", ""),
                "input_token_limit": raw.get("inputTokenLimit"),
                "output_token_limit": raw.get("outputTokenLimit"),
                "recommended": recommended,
            })

        page_token = data.get("nextPageToken")
        if not page_token:
            break

    models.sort(key=_sort_key)
    return models


def choose_default_model(models: List[Dict[str, Any]]) -> Optional[str]:
    """Newest stable flash, else newest stable flash-lite; None if nothing."""
    ids = [m["id"] if isinstance(m, dict) else str(m) for m in models or []]
    ids = [i for i in ids if not any(w in i for w in _UNSTABLE_WORDS)]
    for pattern in (_STABLE_FLASH_RE, _STABLE_FLASH_LITE_RE):
        candidates = [i for i in ids if pattern.match(i)]
        if candidates:
            candidates.sort(key=lambda i: _version_of(i), reverse=True)
            return candidates[0]
    return None


# --------------------------------------------------------------------------
# Model resolution
# --------------------------------------------------------------------------

def _disable(reason: str) -> None:
    global _disabled_reason
    with _lock:
        first = _disabled_reason is None
        if first:
            _disabled_reason = reason
    if first:
        logger.error(f"[GEMINI] Disabled for this session: {reason}")


def _discover_default(api_key: str) -> str:
    """Return the session default model, listing models at most once."""
    global _default_model, _active_model, _list_failures
    with _lock:
        if _default_model:
            return _default_model
    with _discover_lock:  # network call; do not hold _lock
        with _lock:
            if _default_model:
                return _default_model
        chosen = None
        failed = False
        try:
            chosen = choose_default_model(list_gemini_models(api_key))
        except GeminiAuthError:
            raise
        except GeminiError as e:
            failed = True
            logger.warning(f"[GEMINI] Could not list models ({_mask(e, api_key)}); using {LAST_RESORT_MODEL}")
        with _lock:
            result = chosen or LAST_RESORT_MODEL
            if failed:
                _list_failures += 1
            # a transient listing failure is retried on later files
            if not failed or _list_failures >= MAX_LIST_FAILURES:
                _default_model = result
            _active_model = result
        logger.info(f"[GEMINI] Using model {result} for this session")
        return result


def _effective_model(saved: Optional[str], api_key: str) -> str:
    global _active_model
    saved = (saved or "").strip()
    if not saved:
        return _discover_default(api_key)
    with _lock:
        replacement = _fallbacks.get(saved)
        if replacement:
            return replacement
        _active_model = saved
    return saved


def _fallback_for(saved: str, failed: str, api_key: str) -> Optional[str]:
    """Pick a replacement for an unavailable model (once per session)."""
    global _fallback_used, _active_model, _default_model
    with _lock:
        existing = _fallbacks.get(saved) if saved else None
        if existing and existing != failed:
            return existing
        if not saved and _default_model and _default_model != failed:
            return _default_model
    with _discover_lock:  # network call; do not hold _lock
        with _lock:
            existing = _fallbacks.get(saved) if saved else None
            if existing and existing != failed:
                return existing
            if not saved and _default_model and _default_model != failed:
                return _default_model
        try:
            chosen = choose_default_model(list_gemini_models(api_key))
        except GeminiAuthError:
            raise
        except GeminiError as e:
            logger.warning(f"[GEMINI] Could not list models for fallback: {_mask(e, api_key)}")
            chosen = None
        chosen = chosen or LAST_RESORT_MODEL
        if chosen == failed:
            return None
        with _lock:
            if saved:
                _fallbacks[saved] = chosen
            else:
                _default_model = chosen
            _fallback_used = True
            _active_model = chosen
        logger.warning(f"[GEMINI] Model '{failed}' is unavailable; using '{chosen}' "
                       f"for this session (settings are not changed)")
        return chosen


# --------------------------------------------------------------------------
# Metadata extraction
# --------------------------------------------------------------------------

_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "title": {"type": "STRING"},
        "authors": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {"family": {"type": "STRING"}, "given": {"type": "STRING"}},
            },
        },
        "year": {"type": "STRING"},
    },
}


def _build_prompt(text: str) -> str:
    return (
        "You are an academic metadata extraction assistant. "
        "Extract the following information from this scientific paper text and return ONLY a JSON object:\n"
        "- title: the full title of the paper\n"
        "- authors: an array of author objects, each with \"family\" (family name) and \"given\" (given names, "
        "or empty string if unknown)\n"
        "- year: the publication year as a string\n\n"
        "Return ONLY valid JSON, no explanation, no markdown. Example:\n"
        '{"title": "Example Title", "authors": [{"family": "Smith", "given": "John"}, '
        '{"family": "Jones", "given": "A."}], "year": "2024"}\n\n'
        "Paper text:\n" + text
    )


def _read_pdf_text(pdf_path: Union[str, Path]) -> str:
    text = ""
    with pdfplumber.open(str(pdf_path)) as pdf:
        for page in pdf.pages[:2]:
            page_text = page.extract_text()
            if page_text:
                text += page_text + "\n"
    return text


def _generate_once(model: str, api_key: str, prompt: str, use_schema: bool, timeout: float = 30) -> str:
    """One generateContent call with quota retry. Returns response text."""
    gen_config: Dict[str, Any] = {
        "temperature": 0.1,
        "maxOutputTokens": 2048,
        "responseMimeType": "application/json",
    }
    if use_schema:
        gen_config["responseSchema"] = _RESPONSE_SCHEMA
    payload = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": gen_config}
    url = f"{BASE_URL}/models/{model}:generateContent"

    last_quota: Optional[GeminiQuotaError] = None
    for attempt in range(MAX_QUOTA_ATTEMPTS):
        _rate_limit()
        resp = _http("POST", url, api_key, timeout, json=payload)
        try:
            _raise_for_response(resp, api_key, model=model)
        except GeminiQuotaError as e:
            last_quota = e
            if attempt + 1 >= MAX_QUOTA_ATTEMPTS:
                break
            delay = e.retry_after if e.retry_after is not None else 2.0 * (2 ** attempt)
            delay = min(delay, MAX_BACKOFF)
            logger.warning(f"[GEMINI] Quota/overload, retrying in {delay:.1f}s "
                           f"(attempt {attempt + 1}/{MAX_QUOTA_ATTEMPTS})")
            time.sleep(delay)
            continue
        return _extract_text(resp)
    raise last_quota  # type: ignore[misc]


def _extract_text(resp) -> str:
    try:
        data = resp.json()
    except ValueError:
        raise GeminiError("Invalid JSON in response") from None
    candidates = data.get("candidates") or []
    if not candidates:
        raise GeminiError("No candidates in response")
    cand = candidates[0]
    if cand.get("finishReason") == "MAX_TOKENS":
        logger.warning("[GEMINI] Response truncated (finishReason=MAX_TOKENS)")
    parts = (cand.get("content") or {}).get("parts") or []
    texts = [p.get("text", "") for p in parts if not p.get("thought") and p.get("text")]
    return "".join(texts)


def _parse_json(text: str) -> Optional[Dict[str, Any]]:
    cleaned = (text or "").strip()
    if not cleaned:
        return None
    if cleaned.startswith("```"):
        lines = [l for l in cleaned.split("\n") if not l.strip().startswith("```")]
        cleaned = "\n".join(lines).strip()
    try:
        result = json.loads(cleaned)
    except json.JSONDecodeError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start == -1 or end <= start:
            return None
        try:
            result = json.loads(cleaned[start:end + 1])
        except json.JSONDecodeError:
            return None
    return result if isinstance(result, dict) else None


def _normalize_authors(raw: Any) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    if not isinstance(raw, list):
        return out
    for a in raw:
        family = given = ""
        if isinstance(a, dict):
            family = str(a.get("family") or a.get("lastName") or "").strip()
            given = str(a.get("given") or a.get("firstName") or "").strip()
        elif isinstance(a, str):
            s = a.strip()
            if "," in s:
                family, _, given = s.partition(",")
                family, given = family.strip(), given.strip()
            else:
                parts = s.split()
                if parts:
                    family = parts[-1]
                    given = " ".join(parts[:-1])
        if family:
            out.append({"family": family, "given": given})
    return out


def _clean_year(value: Any) -> str:
    """Return a 4-digit year (1500-2099) found in value, else an empty string."""
    m = re.search(r'(?<!\d)(1[5-9]\d{2}|20\d{2})(?!\d)', str(value or ""))
    return m.group(1) if m else ""


def extract_metadata_with_gemini(pdf_path: Union[str, Path], api_key: str,
                                 model: Optional[str] = None,
                                 raise_transient: bool = False) -> Optional[Dict[str, Any]]:
    """
    Extract title, authors and year from the first two pages of a PDF using
    Gemini. Returns a metadata dict (source="gemini_ai") or None. Never raises
    for API problems; they are logged (with the key masked).

    With ``raise_transient=True``, temporary failures (GeminiQuotaError,
    GeminiNetworkError) are re-raised so the caller can leave the file in
    place and retry on a later run instead of treating it as "no result".
    """
    if not api_key:
        logger.debug("[GEMINI] No API key provided, skipping.")
        return None
    with _lock:
        if _disabled_reason:
            return None

    name = Path(pdf_path).name
    try:
        text = _read_pdf_text(pdf_path)
    except Exception as e:
        logger.error(f"[GEMINI] Error reading PDF {name}: {_mask(e, api_key)}")
        return None
    if not text or len(text.strip()) < 50:
        logger.info(f"[GEMINI] Insufficient text extracted from {name}")
        return None
    prompt = _build_prompt(text[:4000])

    saved = (model or "").strip()
    try:
        current = _effective_model(saved, api_key)
        logger.info(f"[GEMINI] Extracting metadata from {name} with {current}...")
        use_schema = True
        fell_back = False
        while True:
            try:
                response_text = _generate_once(current, api_key, prompt, use_schema)
                break
            except _SchemaRejected:
                if not use_schema:
                    raise
                logger.info("[GEMINI] responseSchema rejected; retrying without it")
                use_schema = False
            except GeminiModelNotFound:
                if fell_back:
                    raise
                fell_back = True
                replacement = _fallback_for(saved, current, api_key)
                if not replacement:
                    raise
                current = replacement
    except GeminiAuthError as e:
        _disable(f"Gemini rejected the API key ({_mask(e, api_key)})")
        return None
    except GeminiError as e:
        logger.warning(f"[GEMINI] Request failed for {name}: {_mask(e, api_key)}")
        if raise_transient and isinstance(e, (GeminiQuotaError, GeminiNetworkError)):
            raise
        return None
    except Exception as e:
        logger.error(f"[GEMINI] Unexpected error: {_mask(e, api_key)}")
        return None

    result = _parse_json(response_text)
    if result is None:
        logger.warning(f"[GEMINI] Could not parse JSON response for {name}")
        return None
    title = str(result.get("title") or "").strip()
    if not title:
        logger.info("[GEMINI] No title in Gemini response.")
        return None
    year = result.get("year")
    metadata = {
        "title": title,
        "authors": _normalize_authors(result.get("authors")),
        "year": _clean_year(year),
        "journal": "",
        "volume": "",
        "issue": "",
        "pages": "",
        "subjects": [],
        "category": "",
        "doi": "",
        "source": "gemini_ai",
    }
    logger.info(f"[GEMINI] Extracted: title='{title[:60]}', authors={len(metadata['authors'])}, year={metadata['year']}")
    return metadata
