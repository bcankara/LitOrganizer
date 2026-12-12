"""
Logging configuration utilities for LitOrganizer.

This module provides functions to set up and configure logging for the application,
including console and file logging with proper formatting.
"""

import logging
import sys
from pathlib import Path


def setup_logger(name='litorganizer', level=logging.INFO, log_file=None):
    """
    Set up and configure a logger.
    
    Args:
        name (str): Logger name
        level (int): Logging level
        log_file (str, optional): Log file path
        
    Returns:
        logging.Logger: Configured logger
    """
    # Create logger
    logger = logging.getLogger(name)
    logger.setLevel(level)
    
    # Create formatter
    formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s', 
                                 datefmt='%Y-%m-%d %H:%M:%S')
    
    # Reuse handlers from earlier calls so repeated calls never duplicate output
    console_handler = None
    file_handlers = {}
    for h in logger.handlers:
        kind = getattr(h, '_litorganizer_kind', None)
        if kind == 'console':
            console_handler = h
        elif kind == 'file':
            file_handlers[getattr(h, '_litorganizer_path', None)] = h

    if console_handler is None:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler._litorganizer_kind = 'console'
        console_handler.setFormatter(formatter)
        logger.addHandler(console_handler)

    # Create file handler if log_file is specified
    if log_file:
        log_path = Path(log_file)
        path_key = str(log_path.resolve())
        if path_key not in file_handlers:
            # Create log directory if it doesn't exist
            log_path.parent.mkdir(parents=True, exist_ok=True)
            file_handler = logging.FileHandler(log_file, encoding='utf-8')
            file_handler._litorganizer_kind = 'file'
            file_handler._litorganizer_path = path_key
            file_handler.setFormatter(formatter)
            logger.addHandler(file_handler)

    return logger 