"""The web UI must not load scripts, styles or fonts from the internet."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "litorganizer" / "web" / "templates"
STATIC = ROOT / "litorganizer" / "web" / "static"


def test_templates_load_no_remote_assets():
    pattern = re.compile(r'<(script|link)[^>]+(src|href)\s*=\s*"https?://', re.I)
    for tpl in TEMPLATES.glob("*.html"):
        assert not pattern.search(tpl.read_text(encoding="utf-8")), tpl.name


def test_vendored_files_referenced_by_base_exist():
    base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
    refs = re.findall(r"url_for\('static', filename='(vendor/[^']+)'\)", base)
    assert {"vendor/socket.io/socket.io.min.js", "vendor/fonts/fonts.css"} <= set(refs)
    assert any(r.startswith("vendor/tailwind/") for r in refs)
    for ref in refs:
        assert (STATIC / ref).is_file(), ref


def test_font_css_points_to_local_files():
    css_path = STATIC / "vendor" / "fonts" / "fonts.css"
    css = css_path.read_text(encoding="utf-8")
    assert "fonts.gstatic.com" not in css and "googleapis" not in css
    urls = re.findall(r"url\(([^)]+)\)", css)
    assert urls
    for url in urls:
        assert (css_path.parent / url).resolve().is_file(), url
