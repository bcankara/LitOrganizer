"""
File handling and general utility functions.

This module provides helper functions for file operations, path handling, 
directory creation, filename sanitization, and other common utility functions.
"""

import os
import re
import sys
import logging
from pathlib import Path
from datetime import datetime


def setup_logger(debug=False):
    """
    Configure and return a logger for the application.
    
    Args:
        debug (bool): Whether to enable debug logging
        
    Returns:
        logging.Logger: Configured logger instance
    """
    # Create logger
    logger = logging.getLogger('pdf_citation_tool')
    logger.setLevel(logging.DEBUG if debug else logging.INFO)
    
    # Reuse handlers from earlier calls so repeated calls never duplicate output
    console_handler = None
    file_handler = None
    for h in logger.handlers:
        kind = getattr(h, '_litorganizer_kind', None)
        if kind == 'console':
            console_handler = h
        elif kind == 'file':
            file_handler = h

    formatter = logging.Formatter(
        '%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    )

    if console_handler is None:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler._litorganizer_kind = 'console'
        console_handler.setFormatter(formatter)
        logger.addHandler(console_handler)
    console_handler.setLevel(logging.DEBUG if debug else logging.INFO)

    if file_handler is None:
        from litorganizer.utils.paths import logs_dir
        log_dir = logs_dir()
        log_file = log_dir / f"pdf_citation_tool_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
        file_handler = logging.FileHandler(log_file, encoding='utf-8')
        file_handler._litorganizer_kind = 'file'
        file_handler.setLevel(logging.DEBUG)  # Always log debug to file
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

    return logger


def get_version():
    """
    Get the version of the application.
    
    Returns:
        str: Version string
    """
    try:
        from litorganizer import __version__
        return __version__
    except ImportError:
        return "0.0.0"


def get_app_path():
    """
    Get the path where the application is running from.
    
    Returns:
        Path: Path to the application directory
    """
    if getattr(sys, 'frozen', False):
        # Running as compiled executable
        return Path(sys.executable).parent
    else:
        # Running from source or an installed package: the data home
        from litorganizer.utils.paths import app_home
        return app_home()


def ensure_dir(directory):
    """
    Ensure that the specified directory exists.
    
    Args:
        directory (str or Path): Directory to ensure exists
        
    Returns:
        Path: Path object for the directory
    """
    dir_path = Path(directory)
    dir_path.mkdir(parents=True, exist_ok=True)
    return dir_path


_WINDOWS_RESERVED_NAMES = frozenset(
    ['CON', 'PRN', 'AUX', 'NUL']
    + [f'COM{i}' for i in range(1, 10)]
    + [f'LPT{i}' for i in range(1, 10)]
)

_CONTROL_CHARS_RE = re.compile(r'[\x00-\x1f\x7f]')


def sanitize_filename(filename, max_length=240):
    """
    Make a string safe to use as a file or folder name on all platforms.

    Replaces characters that are invalid on Windows, drops control characters,
    collapses whitespace, strips trailing dots/spaces, prefixes Windows reserved
    device names (CON, NUL, COM1, ... also when followed by an extension) with
    an underscore and caps the length (the extension is kept).

    Args:
        filename (str): Filename to sanitize
        max_length (int): Maximum length of the result

    Returns:
        str: Sanitized filename
    """
    filename = '' if filename is None else str(filename)
    filename = _CONTROL_CHARS_RE.sub(' ', filename)

    # Replace invalid characters with underscore
    for char in ['<', '>', ':', '"', '/', '\\', '|', '?', '*']:
        filename = filename.replace(char, '_')

    # Replace multiple spaces with a single space
    filename = ' '.join(filename.split())

    # Cap the length, keeping a short extension
    if len(filename) > max_length:
        name, ext = os.path.splitext(filename)
        if len(ext) > 10:
            name, ext = filename, ''
        filename = name[:max(1, max_length - len(ext))] + ext

    # Windows silently drops trailing dots and spaces
    filename = filename.rstrip('. ')

    # Windows reserved device names are invalid with or without an extension
    if filename.split('.', 1)[0].rstrip(' ').upper() in _WINDOWS_RESERVED_NAMES:
        filename = '_' + filename

    return filename
