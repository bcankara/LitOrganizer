"""The version has a single source: modules.__version__."""
import litorganizer
import modules
from modules.utils.file_utils import get_version


def test_single_version_source():
    assert modules.__version__ == '2.1.0'
    assert litorganizer.__version__ is modules.__version__
    assert get_version() == modules.__version__


def test_launchers_and_docs_show_current_version():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    for name in ('start_litorganizer.sh', 'start_litorganizer.bat', 'documents/GUIDE.md'):
        assert f'v{modules.__version__}' in (root / name).read_text(encoding='utf-8'), name
    assert '{{ version }}' in (root / 'modules/web/templates/guide.html').read_text(encoding='utf-8')
