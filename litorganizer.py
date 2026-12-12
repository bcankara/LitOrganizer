#!/usr/bin/env python3
"""Compatibility launcher for source checkouts: `python litorganizer.py` (prefer `python -m litorganizer`)."""
from litorganizer.cli import main

if __name__ == '__main__':
    main()
