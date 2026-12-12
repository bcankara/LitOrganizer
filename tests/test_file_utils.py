import logging
import os

import pytest

from litorganizer.utils import file_utils, logging_config
from litorganizer.utils.file_utils import sanitize_filename


@pytest.mark.parametrize("name", ["CON", "con", "NUL", "prn", "AUX", "COM1", "lpt9", "CON.txt", "nul.tar.gz", "COM3.pdf"])
def test_reserved_device_names_are_prefixed(name):
    assert sanitize_filename(name) == "_" + name


@pytest.mark.parametrize("name", ["Comet", "console", "COM10", "LPT0", "Conference.pdf"])
def test_similar_names_are_untouched(name):
    assert sanitize_filename(name) == name


def test_control_chars_and_trailing_dots_spaces():
    assert sanitize_filename("a\x00b\x1fc\x7fd") == "a b c d"
    assert sanitize_filename("name. . ") == "name"
    assert sanitize_filename("Neurosci.") == "Neurosci"
    assert sanitize_filename("a<b>c:d\"e/f\\g|h?i*j") == "a_b_c_d_e_f_g_h_i_j"


def test_length_cap_keeps_extension():
    out = sanitize_filename("x" * 400 + ".pdf")
    assert len(out) == 240 and out.endswith(".pdf")
    assert len(sanitize_filename("y" * 400, max_length=100)) == 100


def _own_handlers(logger):
    return [h for h in logger.handlers if getattr(h, "_litorganizer_kind", None)]


def test_file_utils_setup_logger_no_duplicates(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    logger = logging.getLogger("pdf_citation_tool")
    for h in list(logger.handlers):
        logger.removeHandler(h)
    try:
        file_utils.setup_logger()
        file_utils.setup_logger(debug=True)
        handlers = _own_handlers(logger)
        assert sorted(h._litorganizer_kind for h in handlers) == ["console", "file"]
        file_handler = [h for h in handlers if h._litorganizer_kind == "file"][0]
        assert file_handler.encoding == "utf-8"
        logger.info("Türkçe şğı")
        file_handler.flush()
    finally:
        for h in list(logger.handlers):
            h.close()
            logger.removeHandler(h)


def test_logging_config_setup_logger_no_duplicates_and_utf8(tmp_path):
    name = "litorganizer_test_logger"
    logger = logging.getLogger(name)
    for h in list(logger.handlers):
        logger.removeHandler(h)
    log_file = tmp_path / "logs" / "a.log"
    try:
        logging_config.setup_logger(name, log_file=str(log_file))
        logging_config.setup_logger(name, log_file=str(log_file))
        handlers = _own_handlers(logger)
        assert len(handlers) == 2
        file_handler = [h for h in handlers if h._litorganizer_kind == "file"][0]
        assert file_handler.encoding == "utf-8"
        logger.warning("şüğ")
        file_handler.flush()
        assert "şüğ" in log_file.read_text(encoding="utf-8")
    finally:
        for h in list(logger.handlers):
            h.close()
            logger.removeHandler(h)
