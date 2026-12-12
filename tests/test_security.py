"""Tests for the Host guard, Socket.IO origin handling and native_browse."""
import pytest

from litorganizer.web.security import HostGuardMiddleware


def _ok_app(environ, start_response):
    start_response('200 OK', [('Content-Type', 'text/plain')])
    return [b'ok']


def _call(mw, host, **extra):
    environ = {'REQUEST_METHOD': 'GET', 'PATH_INFO': '/', 'SERVER_NAME': 'fallback.invalid'}
    if host is not None:
        environ['HTTP_HOST'] = host
    environ.update(extra)
    status = {}

    def start_response(s, headers, exc_info=None):
        status['s'] = s
    body = b''.join(mw(environ, start_response))
    return status['s'], body


@pytest.fixture
def guard():
    return HostGuardMiddleware(_ok_app, extra_hosts=['Lit.Example.Org'])


@pytest.mark.parametrize('host', [
    'localhost', 'localhost:5000', '127.0.0.1:5000', '[::1]:5000', '[::1]',
    '192.168.1.20:5000', 'foo.localhost', 'foo.localhost:5000', 'LOCALHOST:5000',
    'lit.example.org', 'lit.example.org:8080',
])
def test_allowed_hosts(guard, host):
    status, body = _call(guard, host)
    assert status.startswith('200')


@pytest.mark.parametrize('host', [
    'evil.example.com', 'evil.example.com:5000', 'localhost.evil.com',
    'localhost:80@evil.com', 'localhost/evil', 'localhost\\evil', 'localhost#x',
    'localhost?x', 'localhost,evil.com', 'local host', 'localhost:1:2',
])
def test_rejected_hosts(guard, host):
    status, body = _call(guard, host)
    assert status.startswith('403')
    assert body.startswith(b'Forbidden host.')
    assert b'LITORGANIZER_ALLOWED_HOSTS' in body


def test_empty_host_falls_back_to_server_name(guard):
    # Empty HTTP_HOST falls back to SERVER_NAME
    assert _call(guard, '', SERVER_NAME='127.0.0.1')[0].startswith('200')
    assert _call(guard, '', SERVER_NAME='fallback.invalid')[0].startswith('403')


def test_x_forwarded_host_ignored(guard):
    status, _ = _call(guard, 'evil.example.com', HTTP_X_FORWARDED_HOST='localhost')
    assert status.startswith('403')


def test_server_name_fallback():
    mw = HostGuardMiddleware(_ok_app)
    status, _ = _call(mw, None, SERVER_NAME='localhost')
    assert status.startswith('200')


def test_env_allowed_hosts(monkeypatch):
    monkeypatch.setenv('LITORGANIZER_ALLOWED_HOSTS', 'a.example, B.example')
    mw = HostGuardMiddleware(_ok_app)
    assert _call(mw, 'b.example')[0].startswith('200')
    assert _call(mw, 'c.example')[0].startswith('403')


@pytest.fixture
def client():
    from litorganizer.web.app import create_app
    app, _ = create_app()
    return app.test_client()


def test_route_host_guard(client):
    assert client.get('/api/status', headers={'Host': 'evil.example.com'}).status_code == 403
    assert client.get('/api/status', headers={'Host': 'localhost'}).status_code == 200


def test_socketio_polling_host_guard(client):
    url = '/socket.io/?EIO=4&transport=polling'
    assert client.get(url, headers={'Host': 'evil.example.com'}).status_code == 403
    assert client.get(url, headers={'Host': 'localhost'}).status_code == 200


def test_native_browse_requires_json(client):
    r = client.post('/api/native_browse', data='x=1',
                    content_type='application/x-www-form-urlencoded')
    assert r.status_code == 415
    r = client.post('/api/native_browse')
    assert r.status_code == 415


def test_socketio_origin_check(client):
    url = '/socket.io/?EIO=4&transport=polling'
    r = client.get(url, headers={'Host': 'localhost', 'Origin': 'http://evil.example.com'})
    assert r.status_code == 400
    r = client.get(url, headers={'Host': 'localhost', 'Origin': 'http://localhost'})
    assert r.status_code == 200


def test_cors_origins_env(monkeypatch):
    monkeypatch.setenv('LITORGANIZER_CORS_ORIGINS', 'http://a.test,http://b.test')
    from litorganizer.web.app import create_app
    app, _ = create_app()
    c = app.test_client()
    url = '/socket.io/?EIO=4&transport=polling'
    assert c.get(url, headers={'Host': 'localhost', 'Origin': 'http://a.test'}).status_code == 200
    assert c.get(url, headers={'Host': 'localhost', 'Origin': 'http://b.test'}).status_code == 200
    assert c.get(url, headers={'Host': 'localhost', 'Origin': 'http://evil.example.com'}).status_code == 400


def test_save_settings_requires_json(client):
    r = client.post('/settings/save', data='{}', content_type='text/plain')
    assert r.status_code == 415
