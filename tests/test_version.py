"""The version has a single source: litorganizer.__version__."""
import litorganizer
from litorganizer.utils.file_utils import get_version


def test_single_version_source():
    assert litorganizer.__version__ == '2.1.3'
    assert get_version() == litorganizer.__version__


def test_launchers_and_docs_show_current_version():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    if not (root / 'start_litorganizer.sh').exists():
        import pytest
        pytest.skip('repository files not available (sdist)')
    for name in ('start_litorganizer.sh', 'start_litorganizer.bat', 'documents/GUIDE.md'):
        assert f'v{litorganizer.__version__}' in (root / name).read_text(encoding='utf-8'), name
    assert '{{ version }}' in (root / 'litorganizer/web/templates/guide.html').read_text(encoding='utf-8')
