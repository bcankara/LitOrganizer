import json

from litorganizer.utils.pdf_metadata_extractor import load_api_config


def test_corrupt_local_settings_falls_back_to_legacy(tmp_path):
    (tmp_path / "settings.local.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "api_keys.json").write_text(
        json.dumps({"scopus": {"api_key": "REALKEY", "enabled": True}}), encoding="utf-8")
    cfg = load_api_config(tmp_path)
    assert cfg["scopus"]["api_key"] == "REALKEY"
    assert cfg["crossref"]["enabled"] is True


def test_corrupt_everything_gives_defaults(tmp_path):
    (tmp_path / "settings.local.json").write_text("[]", encoding="utf-8")
    cfg = load_api_config(tmp_path)
    assert cfg["scopus"]["enabled"] is False
