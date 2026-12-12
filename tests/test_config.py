"""Tests for configuration loading and saving (no network)."""
import json

import pytest

from litorganizer.utils.pdf_metadata_extractor import _is_placeholder, load_api_config


def _write(path, data):
    path.write_text(json.dumps(data), encoding='utf-8')


def test_is_placeholder():
    assert _is_placeholder('YOUR_GEMINI_API_KEY')
    assert _is_placeholder('your_x')
    assert _is_placeholder('your@email.com')
    assert _is_placeholder('User@Example.com')
    assert _is_placeholder('info@example.com')
    assert not _is_placeholder('AIzaRealKey')
    assert not _is_placeholder('me@lab.org')
    assert not _is_placeholder(None)


def test_placeholders_blanked(tmp_path):
    _write(tmp_path / 'api_keys.json', {
        'semantic_scholar': {'api_key': 'YOUR_SEMANTIC_SCHOLAR_API_KEY', 'enabled': True},
        'openalex': {'email': 'your@email.com', 'enabled': True},
        'scopus': {'api_key': 'real-key', 'enabled': True},
    })
    cfg = load_api_config(tmp_path)
    assert cfg['semantic_scholar']['api_key'] == ''
    assert cfg['openalex']['email'] == ''
    assert cfg['scopus']['api_key'] == 'real-key'
    # file on disk is untouched
    on_disk = json.loads((tmp_path / 'api_keys.json').read_text(encoding='utf-8'))
    assert on_disk['semantic_scholar']['api_key'] == 'YOUR_SEMANTIC_SCHOLAR_API_KEY'


def test_settings_local_preferred(tmp_path):
    _write(tmp_path / 'api_keys.json', {'scopus': {'api_key': 'legacy', 'enabled': True}})
    _write(tmp_path / 'settings.local.json', {'scopus': {'api_key': 'local', 'enabled': True}})
    assert load_api_config(tmp_path)['scopus']['api_key'] == 'local'


def test_legacy_used_when_no_local(tmp_path):
    _write(tmp_path / 'api_keys.json', {'scopus': {'api_key': 'legacy'}})
    assert load_api_config(tmp_path)['scopus']['api_key'] == 'legacy'


def test_deep_merge_adds_model(tmp_path):
    _write(tmp_path / 'settings.local.json', {'gemini': {'api_key': 'k', 'enabled': True}})
    cfg = load_api_config(tmp_path)
    assert cfg['gemini']['model'] == ''
    assert cfg['gemini']['api_key'] == 'k'
    assert cfg['crossref']['enabled'] is True


def test_missing_files_create_nothing(tmp_path):
    cfg = load_api_config(tmp_path)
    assert cfg['gemini']['enabled'] is False
    assert list(tmp_path.iterdir()) == []


def test_save_settings_merges_and_writes_local(tmp_path, monkeypatch):
    from litorganizer.web import app as webapp
    app, _ = webapp.create_app()
    app.config['APP_ROOT'] = str(tmp_path)
    cfg_dir = tmp_path / 'config'
    cfg_dir.mkdir()
    legacy = {'gemini': {'api_key': 'old', 'model': 'm1', 'enabled': True}}
    _write(cfg_dir / 'api_keys.json', legacy)
    before = (cfg_dir / 'api_keys.json').read_bytes()

    # load_api_config inside save_settings must read the temp dir
    real = webapp.load_api_config
    monkeypatch.setattr(webapp, 'load_api_config', lambda d=None: real(d))

    r = app.test_client().post('/settings/save', json={'gemini': {'api_key': 'new'}})
    assert r.status_code == 200
    saved = json.loads((cfg_dir / 'settings.local.json').read_text(encoding='utf-8'))
    assert saved['gemini']['api_key'] == 'new'
    assert saved['gemini']['model'] == 'm1'      # not posted, preserved
    assert saved['crossref']['enabled'] is True  # defaults merged in
    assert (cfg_dir / 'api_keys.json').read_bytes() == before
    assert not [p for p in cfg_dir.iterdir() if p.suffix == '.tmp']
