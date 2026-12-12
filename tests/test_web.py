"""Tests for the web app helpers and routes (no network)."""
import types

import pytest

from litorganizer import cli as litorganizer_cli
from litorganizer.web import app as web_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(web_app, 'load_api_config',
                        lambda *a, **k: {'gemini': {'api_key': 'REAL_KEY', 'model': 'gemini-2.5-flash'}})
    app, _socketio = web_app.create_app()
    app.config['TESTING'] = True
    return app.test_client()


# ---- Excel escaping -------------------------------------------------------

@pytest.mark.parametrize('value,expected', [
    ('=SUM(A1)', "'=SUM(A1)"), ('+1', "'+1"), ('-1', "'-1"), ('@x', "'@x"),
    ('\tx', "'\tx"), ('\rx', "'\rx"), ('normal', 'normal'), ('', ''), (3, 3), (None, None),
])
def test_excel_safe(value, expected):
    assert web_app.excel_safe(value) == expected


# ---- PDF discovery --------------------------------------------------------

def _touch(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'%PDF-1.4')


def test_toplevel_case_insensitive(tmp_path):
    for n in ('a.pdf', 'b.PDF', 'c.Pdf', 'd.txt'):
        _touch(tmp_path / n)
    _touch(tmp_path / 'sub' / 'e.pdf')
    names = sorted(p.name for p in web_app.find_pdfs_toplevel(tmp_path))
    assert names == ['a.pdf', 'b.PDF', 'c.Pdf']


def test_recursive_skips_only_backups_and_categorized(tmp_path):
    _touch(tmp_path / 'top.PDF')
    _touch(tmp_path / 'Named Article' / 'n.pdf')
    _touch(tmp_path / 'backups' / 'b.pdf')
    _touch(tmp_path / 'Categorized Article' / 'c.pdf')
    names = sorted(p.name for p in web_app.find_pdfs_recursive(tmp_path))
    assert names == ['n.pdf', 'top.PDF']


def test_recursive_keeps_selected_backups_root(tmp_path):
    _touch(tmp_path / 'backups' / 'b.pdf')
    names = [p.name for p in web_app.find_pdfs_recursive(tmp_path / 'backups')]
    assert names == ['b.pdf']


def test_validate_dir_modes(client, tmp_path):
    _touch(tmp_path / 'a.PDF')
    _touch(tmp_path / 'sub' / 'b.pdf')
    r = client.post('/api/validate_dir', json={'path': str(tmp_path)}).get_json()
    assert r['valid'] and r['pdf_count'] == 1
    r = client.post('/api/validate_dir', json={'path': str(tmp_path), 'mode': 'search'}).get_json()
    assert r['pdf_count'] == 2
    assert client.post('/api/validate_dir', json={'path': ''}).get_json()['valid'] is False


def test_clean_search_text_joins_lines_with_spaces():
    assert web_app.clean_search_text('first line\nsecond\tline\x00end') == 'first line second line end'


def test_clear_search_results_endpoint(client):
    assert client.post('/api/clear_search_results', data='x').status_code == 415
    assert client.post('/api/clear_search_results', json={}).get_json()['success'] is True


# ---- Folder dialog interpretation (3.8) -----------------------------------

def test_dialog_macos_cancel_only_on_minus_128():
    f = web_app.interpret_dialog_result
    assert f('Darwin', 1, '', 'execution error: User canceled. (-128)')['cancelled']
    r = f('Darwin', 1, '', 'not allowed assistive access (-1743)')
    assert r['needs_fallback'] and not r['cancelled']
    assert f('Darwin', 0, '/Users/x/\n', '')['path'] == '/Users/x/'


def test_dialog_linux_cancel_vs_error():
    f = web_app.interpret_dialog_result
    assert f('Linux', 1, '', '')['cancelled']
    r = f('Linux', 1, '', 'cannot open display')
    assert r['needs_fallback'] and not r['cancelled']
    assert f('Linux', 5, '', '')['needs_fallback']


# ---- processing_error / stats helpers --------------------------------------

def test_processing_error_payload():
    assert web_app.build_processing_error_payload(ValueError('boom')) == {'message': 'ValueError: boom'}
    assert web_app.build_processing_error_payload(RuntimeError()) == {'message': 'RuntimeError'}


def test_error_breakdown_from_outcomes():
    out = {'renamed_doi': 5, 'unnamed_missing_doi': 2, 'error_encrypted': 1, 'skipped_stopped': 3}
    assert web_app.build_error_breakdown(out) == {
        'Missing DOI': 2, 'PDF Encrypted': 1, 'Skipped (Stopped)': 3}
    assert web_app.build_error_breakdown({}) == {}


def test_gemini_run_summary():
    mod = types.SimpleNamespace(get_status=lambda: {'disabled_reason': 'invalid key'})
    assert 'invalid key' in web_app.gemini_run_summary(mod)
    mod = types.SimpleNamespace(get_status=lambda: {'fallback_used': True, 'active_model': 'gemini-x'})
    assert 'gemini-x' in web_app.gemini_run_summary(mod)
    mod = types.SimpleNamespace(get_status=lambda: {})
    assert web_app.gemini_run_summary(mod) is None
    assert web_app.gemini_run_summary(None) is None


# ---- /api/gemini/models -----------------------------------------------------

def test_models_requires_json(client):
    assert client.post('/api/gemini/models', data='x').status_code == 415


def test_models_success(client, monkeypatch):
    calls = {}

    def fake_list(key, include_all=False, timeout=10):
        calls['key'] = key
        return [{'id': 'gemini-2.5-flash', 'display_name': 'F', 'recommended': True}]

    monkeypatch.setattr(web_app, 'list_gemini_models', fake_list)
    monkeypatch.setattr(web_app, 'choose_default_model', lambda m: 'gemini-2.5-flash')
    r = client.post('/api/gemini/models', json={'api_key': 'ABC'}).get_json()
    assert r['success'] and r['default'] == 'gemini-2.5-flash' and r['saved'] == 'gemini-2.5-flash'
    assert calls['key'] == 'ABC'
    # key from saved config when body has none
    client.post('/api/gemini/models', json={})
    assert calls['key'] == 'REAL_KEY'


@pytest.mark.parametrize('exc_name,error_type', [
    ('GeminiAuthError', 'auth'), ('GeminiQuotaError', 'quota'),
    ('GeminiNetworkError', 'network'), ('GeminiError', 'other'),
])
def test_models_error_types(client, monkeypatch, exc_name, error_type):
    exc = getattr(web_app, exc_name)

    def boom(*a, **k):
        raise exc('nope')

    monkeypatch.setattr(web_app, 'list_gemini_models', boom)
    r = client.post('/api/gemini/models', json={'api_key': 'ABC'}).get_json()
    assert r['success'] is False and r['error_type'] == error_type and r['error']


@pytest.mark.parametrize('key', ['', '   ', 'YOUR_GEMINI_API_KEY', 'your_key'])
def test_models_placeholder_key_does_not_call_google(client, monkeypatch, key):
    monkeypatch.setattr(web_app, 'load_api_config', lambda *a, **k: {'gemini': {}})

    def fail(*a, **k):
        raise AssertionError('must not be called')

    monkeypatch.setattr(web_app, 'list_gemini_models', fail)
    r = client.post('/api/gemini/models', json={'api_key': key}).get_json()
    assert r['success'] is False and r['error_type'] == 'auth'


# ---- CLI mode selection (3.7) ----------------------------------------------

def _args(argv):
    import argparse
    import sys
    old = sys.argv
    sys.argv = ["litorganizer"] + argv
    try:
        return litorganizer_cli.process_command_line()
    finally:
        sys.argv = old


@pytest.mark.parametrize('argv,mode', [
    ([], 'web'), (['--port', '5001'], 'web'), (['-v'], 'web'), (['-p', '8000', '-v'], 'web'),
    (['--web'], 'web'), (['-d', 'pdfs'], 'cli'), (['--directory', 'x'], 'cli'), (['--cli'], 'cli'),
    (['--create-references'], 'cli'), (['--no-backups'], 'cli'), (['--use-ocr'], 'cli'),
    (['-d', 'x', '--web'], 'web'),
])
def test_select_mode(argv, mode):
    assert litorganizer_cli.select_mode(_args(argv)) == mode


# ---- processing_error end to end (Socket.IO test client) ---------------------

def test_processing_failure_emits_processing_error(tmp_path, monkeypatch):
    import time as _time
    _touch(tmp_path / 'a.pdf')

    class Boom:
        def __init__(self, *a, **k):
            raise RuntimeError('boom')

    monkeypatch.setattr(web_app, 'PDFProcessor', Boom)
    monkeypatch.setattr(web_app, 'load_api_config', lambda *a, **k: {})
    app, socketio = web_app.create_app()
    sio = socketio.test_client(app)
    sio.emit('start_processing', {'directory': str(tmp_path)})
    names = []
    for _ in range(50):
        names += [e['name'] for e in sio.get_received()]
        if 'processing_error' in names:
            break
        _time.sleep(0.1)
    assert 'processing_error' in names
    assert 'processing_complete' not in names


def test_start_without_pdfs_emits_processing_error(tmp_path):
    app, socketio = web_app.create_app()
    sio = socketio.test_client(app)
    sio.emit('start_processing', {'directory': str(tmp_path)})
    names = [e['name'] for e in sio.get_received()]
    assert 'processing_error' in names


# ---- review fixes ---------------------------------------------------------

def test_save_settings_rejects_non_object_section(tmp_path, monkeypatch):
    app, _ = web_app.create_app()
    app.config['APP_ROOT'] = str(tmp_path)
    real = web_app.load_api_config
    monkeypatch.setattr(web_app, 'load_api_config', lambda d=None: real(d))
    r = app.test_client().post('/settings/save', json={'gemini': 'x'})
    assert r.status_code == 400
    assert not (tmp_path / 'config' / 'settings.local.json').exists()


def test_open_folder_and_download_tolerate_odd_bodies(client):
    assert client.post('/api/open_folder', json=[1]).status_code == 400
    assert client.post('/api/open_folder', json={'path': 5}).status_code == 400
    r = client.post('/api/download_search_results', json={'filename': 5})
    assert r.status_code == 400  # no results, but no crash


def test_skipped_flag_in_file_processed(tmp_path, monkeypatch):
    import time as _time
    _touch(tmp_path / 'a.pdf')

    class FakeProc:
        processed_count = 0
        renamed_count = 0
        problematic_count = 0
        skipped_count = 0
        outcome_counts = {}
        category_counts = {}
        categorized_file_count = 0
        should_stop = None
        event_callback = None

        def __init__(self, *a, **k):
            pass

        def process_file(self, p):
            return False  # file stays in place -> skipped

        def process_files(self):
            self.process_file(tmp_path / 'a.pdf')
            return True

    monkeypatch.setattr(web_app, 'PDFProcessor', FakeProc)
    monkeypatch.setattr(web_app, 'load_api_config', lambda *a, **k: {})
    app, socketio = web_app.create_app()
    sio = socketio.test_client(app)
    sio.emit('start_processing', {'directory': str(tmp_path)})
    events = []
    for _ in range(50):
        events += sio.get_received()
        if any(e['name'] in ('processing_complete', 'processing_error') for e in events):
            break
        _time.sleep(0.1)
    fp = [e['args'][0] for e in events if e['name'] == 'file_processed']
    assert fp and fp[0]['skipped'] is True and fp[0]['success'] is False
