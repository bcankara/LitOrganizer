"""Regression tests for the macOS tester report (port, launchers, OCR, search, statistics)."""
import logging
import re
import socket
from pathlib import Path

import pytest

from litorganizer import cli as litorganizer_cli
from litorganizer.core import pdf_renamer
from litorganizer.utils import pdf_metadata_extractor as extractor
from litorganizer.web import app as web_app

ROOT = Path(__file__).resolve().parent.parent


# ---- default port ---------------------------------------------------------

def test_default_port_is_6062():
    import inspect
    assert web_app.DEFAULT_PORT == 6062
    assert inspect.signature(web_app.launch_web).parameters['port'].default == 6062
    src = Path(litorganizer_cli.__file__).read_text(encoding='utf-8')
    assert 'default=6062' in src and '(default: 6062)' in src


def test_find_port_listeners_detects_busy_port():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(('127.0.0.1', 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    try:
        assert '127.0.0.1' in web_app.find_port_listeners(port)
        text = web_app.port_warning(port, ['127.0.0.1'])
        assert str(port) in text and '--port' in text and 'fail to start' in text and 'localhost' in text
    finally:
        srv.close()
    assert '127.0.0.1' not in web_app.find_port_listeners(port)


def test_port_warning_other_listener_only():
    text = web_app.port_warning(6062, ['::1'])
    assert '6062' in text and '--port' in text and '127.0.0.1' in text
    assert web_app.port_warning(6062, []) == ''


# ---- launchers ------------------------------------------------------------

def test_launchers_forward_arguments():
    sh = (ROOT / 'start_litorganizer.sh').read_text(encoding='utf-8')
    assert 'python -m litorganizer "$@"' in sh
    bat = (ROOT / 'start_litorganizer.bat').read_text(encoding='utf-8')
    assert 'python -m litorganizer %*' in bat
    cmd = (ROOT / 'Start LitOrganizer.command').read_text(encoding='utf-8')
    assert 'start_litorganizer.sh" "$@"' in cmd


# ---- OCR ------------------------------------------------------------------

def test_extract_doi_with_ocr_warns_when_unavailable(monkeypatch, caplog):
    monkeypatch.setattr(extractor, 'OCR_AVAILABLE', False)
    with caplog.at_level(logging.WARNING, logger='litorganizer.parsers'):
        assert extractor.extract_doi_with_ocr('x.pdf') is None
    assert 'litorganizer[ocr]' in caplog.text


def test_scanned_pdf_reaches_ocr_even_without_packages(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(extractor, 'OCR_AVAILABLE', False)
    monkeypatch.setattr(extractor, 'extract_doi_with_ocr', lambda p: calls.append(p) or None)
    import pymupdf
    doc = pymupdf.open()
    doc.new_page()
    pdf = tmp_path / 'scan.pdf'
    doc.save(str(pdf))
    doc.close()
    assert extractor.extract_doi(pdf, True) is None
    assert len(calls) == 1
    calls.clear()
    extractor.extract_doi(pdf, False)
    assert calls == []


def test_processor_warns_once_when_ocr_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(extractor, 'OCR_AVAILABLE', False)
    logger = logging.getLogger('litorganizer.test_ocr_warn')
    records = []

    class H(logging.Handler):
        def emit(self, record):
            records.append(record)
    logger.addHandler(H())
    pdf_renamer.PDFProcessor(directory=tmp_path, use_ocr=True, logger=logger)
    msgs = [r.getMessage() for r in records if r.levelno == logging.WARNING]
    assert msgs.count(extractor.OCR_MISSING_PACKAGES_WARNING) == 1
    records.clear()
    pdf_renamer.PDFProcessor(directory=tmp_path, use_ocr=False, logger=logger)
    assert not [r for r in records if r.levelno == logging.WARNING and 'OCR' in r.getMessage()]


def test_ocr_missing_binaries_give_clear_warning(monkeypatch, caplog):
    pytest.importorskip('pytesseract')
    pytest.importorskip('pdf2image')
    import pytesseract
    from pdf2image.exceptions import PDFInfoNotInstalledError
    monkeypatch.setattr(extractor, 'OCR_AVAILABLE', True)

    def no_poppler(*a, **k):
        raise PDFInfoNotInstalledError('no poppler')
    monkeypatch.setattr(extractor, 'convert_from_path', no_poppler)
    with caplog.at_level(logging.WARNING, logger='litorganizer.parsers'):
        assert extractor.extract_doi_with_ocr('x.pdf') is None
    assert 'Poppler' in caplog.text

    caplog.clear()
    monkeypatch.setattr(extractor, 'convert_from_path', lambda *a, **k: [object()])

    def no_tess(*a, **k):
        raise pytesseract.TesseractNotFoundError()
    monkeypatch.setattr(pytesseract, 'image_to_string', no_tess)
    with caplog.at_level(logging.WARNING, logger='litorganizer.parsers'):
        assert extractor.extract_doi_with_ocr('x.pdf') is None
    assert 'Tesseract' in caplog.text


# ---- search: line-break hyphens ------------------------------------------

def _hits(text, keyword, use_regex=False, exact=False, flags=re.IGNORECASE):
    cleaned = web_app.clean_search_text(text)
    pattern = web_app.build_search_pattern(keyword, use_regex, exact)
    return [s for s in web_app.split_sentences(cleaned)
            if web_app.search_sentence(pattern, s, flags, use_regex)]


def test_joined_query_finds_line_break_hyphenated_word():
    hits = _hits('The relation-\nship was strong. Other text.', 'relationship')
    assert len(hits) == 1
    assert 'relationship' in web_app.strip_soft_hyphens(hits[0])
    assert web_app.SOFT_HYPHEN not in web_app.strip_soft_hyphens(hits[0])


def test_joined_query_exact_and_spaces_around_newline():
    assert len(_hits('a distri- \n bution here.', 'distribution', exact=True)) == 1


def test_hyphenated_query_finds_compound_broken_at_line_end():
    assert len(_hits('This para-\nSocial effect.', 'para-social')) == 1
    assert len(_hits('This para-\nSocial effect.', 'para-social', exact=True)) == 1


def test_no_double_count_per_occurrence():
    # one sentence = one result, whichever form matched
    assert len(_hits('A relation-\nship matters.', 'relationship')) == 1
    assert len(_hits('A relation-\nship matters. A relationship again.', 'relationship')) == 2


def test_ordinary_hyphens_unchanged():
    text = 'A well-known COVID-19 case.'
    assert len(_hits(text, 'well-known', exact=True)) == 1
    assert len(_hits(text, 'COVID-19', exact=True)) == 1
    assert _hits(text, 'wellknown') == []
    assert web_app.clean_search_text('a -\nb') == 'a - b'
    assert web_app.clean_search_text('x\ny') == 'x y'


def test_exact_match_does_not_match_partial_word_across_marker():
    assert _hits('relation-\nship', 'relation', exact=True) == []
    assert _hits('relation-\nship', 'ship', exact=True) == []
    assert len(_hits('relation-\nship', 'relation')) == 1  # substring mode as before


def test_regex_mode_uses_joined_text():
    assert len(_hits('relation-\nship', r'relationship', use_regex=True)) == 1


def test_case_sensitive_flag_respected():
    assert _hits('relation-\nship', 'Relationship', flags=0) == []


# ---- statistics page ------------------------------------------------------

def _render_stats(app, categorized):
    stats = {
        'processed': 6, 'renamed': 6, 'problematic': 0, 'success_rate': 100, 'total_time': 1.0,
        'time_per_file': 0.1, 'speed': 1, 'estimated_memory': 1, 'time_saved': 1, 'skipped': 0,
        'outcomes': {}, 'doi_rename_rate': 100, 'fallback_rename_rate': 0,
        'categorization_quality': 0, 'api_sources': {}, 'errors': {},
        'category_counts': {'year': {}, 'author': {}, 'journal': {}, 'subject': {}},
        'categorized_file_count': categorized,
        'categorize_options': {},
    }
    from flask import render_template
    with app.test_request_context('/statistics'):
        return render_template('statistics.html', version='x', stats=stats)


@pytest.fixture
def flask_app():
    app, _ = web_app.create_app()
    app.config['TESTING'] = True
    return app


def test_statistics_dict_rendered_readably(flask_app):
    html = _render_stats(flask_app, {'journal': 6, 'author': 0, 'year': 6, 'subject': 0})
    assert "{'journal'" not in html and '&#39;journal&#39;' not in html
    assert 'Journal 6 · Year 6' in html
    assert 'Author 0' not in html


@pytest.mark.parametrize('value', [{'journal': 0, 'author': 0, 'year': 0, 'subject': 0}, None, 0, 3])
def test_statistics_zero_none_and_int(flask_app, value):
    html = _render_stats(flask_app, value)
    assert 'Files sorted into category folders' in html
    assert "{'journal'" not in html


def test_ocr_system_tools_check_reports_missing_tesseract(monkeypatch):
    from litorganizer.utils import pdf_metadata_extractor as ex

    class FakePyt:
        class TesseractNotFoundError(Exception):
            pass

        @staticmethod
        def get_tesseract_version():
            raise FakePyt.TesseractNotFoundError()

    monkeypatch.setattr(ex, 'OCR_AVAILABLE', True)
    monkeypatch.setattr(ex, 'pytesseract', FakePyt, raising=False)
    assert 'Tesseract' in ex.check_ocr_system_tools()
    monkeypatch.setattr(ex, 'OCR_AVAILABLE', False)
    assert ex.check_ocr_system_tools() is None


def test_ocr_system_tools_check_reports_missing_language_data(monkeypatch):
    from litorganizer.utils import pdf_metadata_extractor as ex

    class FakePyt:
        class TesseractNotFoundError(Exception):
            pass

        @staticmethod
        def get_tesseract_version():
            return '5.3.1'

        @staticmethod
        def get_languages(config=''):
            return []

    monkeypatch.setattr(ex, 'OCR_AVAILABLE', True)
    monkeypatch.setattr(ex, 'pytesseract', FakePyt, raising=False)
    msg = ex.check_ocr_system_tools()
    assert msg and 'eng.traineddata' in msg

    FakePyt.get_languages = staticmethod(lambda config='': ['eng', 'tur'])
    monkeypatch.setattr(ex.shutil, 'which', lambda name: '/usr/bin/' + name)
    assert ex.check_ocr_system_tools() is None
