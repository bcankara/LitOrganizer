"""Packaging: single-sourced version, data directory rules, shipped web assets."""
import re
import sys
from pathlib import Path

import pytest

import litorganizer
from litorganizer.utils import paths

PKG = Path(litorganizer.__file__).resolve().parent
ROOT = PKG.parent


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ('LITORGANIZER_HOME', 'XDG_CONFIG_HOME', 'APPDATA'):
        monkeypatch.delenv(name, raising=False)


def test_version_is_single_sourced():
    pyproject = ROOT / 'pyproject.toml'
    if not pyproject.exists():
        pytest.skip('pyproject.toml not available')
    text = pyproject.read_text(encoding='utf-8')
    assert re.search(r'^dynamic\s*=\s*\["version"\]', text, re.M)
    assert not re.search(r'^version\s*=', text, re.M)
    assert 'path = "litorganizer/__init__.py"' in text


def test_env_var_wins(monkeypatch, tmp_path):
    monkeypatch.setenv('LITORGANIZER_HOME', str(tmp_path))
    assert paths.app_home() == tmp_path
    assert paths.config_dir() == tmp_path / 'config'
    assert paths.logs_dir() == tmp_path / 'logs'
    assert (tmp_path / 'config').is_dir() and (tmp_path / 'logs').is_dir()


def test_source_checkout_detection(tmp_path):
    assert not paths.is_source_checkout(tmp_path)
    (tmp_path / 'pyproject.toml').write_text('', encoding='utf-8')
    assert not paths.is_source_checkout(tmp_path)  # pyproject alone is not enough
    (tmp_path / 'requirements.txt').write_text('', encoding='utf-8')
    assert paths.is_source_checkout(tmp_path)
    other = tmp_path / 'other'
    other.mkdir()
    (other / 'pyproject.toml').write_text('', encoding='utf-8')
    (other / '.git').mkdir()
    assert paths.is_source_checkout(other)


def test_source_checkout_keeps_repo_root(monkeypatch):
    monkeypatch.setattr(paths, 'is_source_checkout', lambda parent=None: True)
    assert paths.app_home() == paths.PACKAGE_PARENT


def test_user_dir_when_installed(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, 'is_source_checkout', lambda parent=None: False)
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))

    monkeypatch.setattr(sys, 'platform', 'win32')
    monkeypatch.setenv('APPDATA', str(tmp_path / 'roaming'))
    assert paths.app_home() == tmp_path / 'roaming' / 'LitOrganizer'

    monkeypatch.setattr(sys, 'platform', 'darwin')
    assert paths.app_home() == tmp_path / 'Library' / 'Application Support' / 'LitOrganizer'

    monkeypatch.setattr(sys, 'platform', 'linux')
    assert paths.app_home() == tmp_path / '.config' / 'litorganizer'
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path / 'xdg'))
    assert paths.app_home() == tmp_path / 'xdg' / 'litorganizer'


def test_templates_reference_existing_static_files():
    static = PKG / 'web' / 'static'
    refs = set()
    for tpl in (PKG / 'web' / 'templates').glob('*.html'):
        refs.update(re.findall(r"url_for\(\s*'static'\s*,\s*filename\s*=\s*'([^']+)'", tpl.read_text(encoding='utf-8')))
    assert refs
    missing = sorted(r for r in refs if not (static / r).is_file())
    assert not missing


def test_resources_route_serves_packaged_files():
    from litorganizer.web.app import create_app
    app, _ = create_app()
    client = app.test_client()
    for name in ('favicon.png', 'logo_v2.svg', 'logo_bibewxpy.webp'):
        assert (PKG / 'web' / 'resources' / name).is_file()
        resp = client.get(f'/resources/{name}')
        assert resp.status_code == 200, name
        resp.close()
    assert client.get('/resources/does-not-exist.png').status_code == 404
    assert client.get('/resources/../app.py').status_code == 404


def test_module_entry_point_exists():
    assert (PKG / '__main__.py').is_file()
    from litorganizer.cli import main
    assert callable(main)
