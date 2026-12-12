"""
Locations of the per-installation data directories (settings and logs).

Resolution order for :func:`app_home`:

1. ``LITORGANIZER_HOME`` environment variable, when set.
2. The repository root, when LitOrganizer runs from a source checkout. This
   keeps ``config/`` and ``logs/`` where earlier releases put them.
3. A per-user directory (installed via ``pip``):

   * Windows: ``%APPDATA%\\LitOrganizer``
   * macOS:   ``~/Library/Application Support/LitOrganizer``
   * Linux:   ``$XDG_CONFIG_HOME/litorganizer`` or ``~/.config/litorganizer``
"""

import os
import sys
from pathlib import Path

ENV_HOME = 'LITORGANIZER_HOME'

# Directory that contains the ``litorganizer`` package directory.
PACKAGE_PARENT = Path(__file__).resolve().parent.parent.parent


def is_source_checkout(package_parent: Path = None) -> bool:
    """True when the package sits inside a project checkout (not site-packages)."""
    parent = Path(package_parent) if package_parent is not None else PACKAGE_PARENT
    if not (parent / 'pyproject.toml').is_file():
        return False
    return (parent / '.git').exists() or (parent / 'requirements.txt').is_file()


def user_data_dir() -> Path:
    """Per-user data directory for the current platform."""
    if sys.platform.startswith('win'):
        base = os.environ.get('APPDATA') or str(Path.home() / 'AppData' / 'Roaming')
        return Path(base) / 'LitOrganizer'
    if sys.platform == 'darwin':
        return Path.home() / 'Library' / 'Application Support' / 'LitOrganizer'
    xdg = os.environ.get('XDG_CONFIG_HOME')
    base = Path(xdg).expanduser().resolve() if xdg else Path.home() / '.config'
    return base / 'litorganizer'


def app_home() -> Path:
    """Root directory holding ``config/`` and ``logs/`` (not created here)."""
    env = os.environ.get(ENV_HOME, '').strip()
    if env:
        return Path(env).expanduser().resolve()
    if is_source_checkout():
        return PACKAGE_PARENT
    return user_data_dir()


def config_dir(create: bool = True) -> Path:
    """``<app_home>/config``; created on demand."""
    path = app_home() / 'config'
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def logs_dir(create: bool = True) -> Path:
    """``<app_home>/logs``; created on demand."""
    path = app_home() / 'logs'
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path
