"""Request-level security helpers for the local web interface."""

import ipaddress
import os
import re
from typing import Iterable, Optional, Set


def parse_hosts_env(value: Optional[str]) -> Set[str]:
    """Parse a comma-separated host list into a lowercase set."""
    if not value:
        return set()
    return {h.strip().lower() for h in value.split(',') if h.strip()}


def _extract_hostname(host: str) -> str:
    """Strip the port from a Host header value (handles IPv6 literals)."""
    host = (host or '').strip().lower()
    if host.startswith('['):
        end = host.find(']')
        if end != -1:
            return host[1:end]
        return host.lstrip('[')
    # A bare IPv6 literal without brackets contains several colons: keep as is
    if host.count(':') == 1:
        host = host.split(':', 1)[0]
    return host.rstrip('.')


class HostGuardMiddleware:
    """WSGI middleware rejecting requests with an unexpected Host header.

    Protects against DNS rebinding: only localhost, *.localhost, IP literals
    and explicitly allowed hosts are served. The guard itself ignores
    X-Forwarded-Host. If HTTP_HOST is empty it falls back to SERVER_NAME.
    Host values containing '@', '/', backslash, '#', '?', ',', whitespace or
    more than one ':' outside an IPv6 bracket form are rejected.
    """

    _FORBIDDEN_CHARS = set('@/\\#?,')

    def __init__(self, wsgi_app, extra_hosts: Optional[Iterable[str]] = None):
        self.wsgi_app = wsgi_app
        if extra_hosts is None:
            extra_hosts = parse_hosts_env(os.environ.get('LITORGANIZER_ALLOWED_HOSTS'))
        self.extra_hosts = {str(h).strip().lower() for h in extra_hosts if str(h).strip()}

    def is_allowed(self, host: str) -> bool:
        raw = host or ''
        if any(c in self._FORBIDDEN_CHARS or c.isspace() for c in raw):
            return False
        if raw.startswith('['):
            end = raw.find(']')
            if end == -1 or (raw[end + 1:] and not re.fullmatch(r':\d*', raw[end + 1:])):
                return False
        elif raw.count(':') > 1:
            return False
        name = _extract_hostname(host)
        if not name:
            return False
        if name == 'localhost' or name.endswith('.localhost'):
            return True
        try:
            ipaddress.ip_address(name)
            return True
        except ValueError:
            pass
        return name in self.extra_hosts

    def __call__(self, environ, start_response):
        host = environ.get('HTTP_HOST') or environ.get('SERVER_NAME', '')
        if not self.is_allowed(host):
            body = (b'Forbidden host. If you open LitOrganizer through a host name, '
                    b'add it to the LITORGANIZER_ALLOWED_HOSTS environment variable.')
            start_response('403 Forbidden', [
                ('Content-Type', 'text/plain'),
                ('Content-Length', str(len(body))),
            ])
            return [body]
        return self.wsgi_app(environ, start_response)
