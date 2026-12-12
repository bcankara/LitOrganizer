"""
LitOrganizer: Organize your academic literature quickly and efficiently

This tool helps rename academic PDF files using citation information from DOI metadata.
It extracts DOI from PDFs, queries multiple academic APIs (OpenAlex, Crossref, DataCite, Europe PMC, Semantic Scholar, Scopus, Unpaywall), and renames files using APA7 citation format. When DOI extraction fails, a selectable Google Gemini model (Settings) is used as an AI-powered fallback.
"""

import argparse
import logging
import sys
from pathlib import Path

from litorganizer import __version__  # single version source
from litorganizer.core.pdf_renamer import PDFProcessor
from litorganizer.utils.logging_config import setup_logger



def process_command_line():
    """
    Process command line arguments.
    
    Returns:
        argparse.Namespace: Parsed command line arguments
    """
    parser = argparse.ArgumentParser(
        prog='litorganizer',
        description='LitOrganizer: Organize academic PDFs by extracting citation information',
        epilog='Note: When run without arguments, the program starts the web interface by default.'
    )
    
    parser.add_argument(
        '-d', '--directory',
        default=None,
        help='Directory containing PDF files (default: pdf/ in the current directory) - selects command-line mode'
    )

    parser.add_argument(
        '--cli',
        action='store_true',
        help='Force command-line (batch) mode instead of the web interface'
    )
    
    parser.add_argument(
        '--create-references',
        action='store_true',
        help='Create references.xlsx file with citations - Only used in command-line mode'
    )
    
    parser.add_argument(
        '--no-backups',
        action='store_true',
        help='Do not create backups of original files - Only used in command-line mode'
    )
    
    parser.add_argument(
        '--use-ocr',
        action='store_true',
        help='Use OCR for text extraction (requires pytesseract and pdf2image) - Only used in command-line mode'
    )
    
    parser.add_argument(
        '-w', '--web',
        action='store_true',
        help='Launch web interface in browser (this is the default mode)'
    )
    
    parser.add_argument(
        '-p', '--port',
        type=int,
        default=5000,
        help='Port for the web interface (default: 5000)'
    )
    
    parser.add_argument(
        '-v', '--verbose',
        action='store_true',
        help='Enable verbose logging'
    )
    
    parser.add_argument(
        '--version',
        action='version',
        version=f'LitOrganizer {__version__}'
    )
    
    return parser.parse_args()


def select_mode(args) -> str:
    """
    Decide between web and command-line mode (pure function).

    The web interface is the default. Command-line (batch) mode is used only
    when the user passes a CLI-only action: -d/--directory, --create-references,
    --no-backups, --use-ocr or --cli. --web always wins. --port and -v alone
    keep the web interface.

    Args:
        args: Parsed argparse.Namespace

    Returns:
        'web' or 'cli'
    """
    if getattr(args, 'web', False):
        return 'web'
    cli_actions = (
        getattr(args, 'cli', False),
        getattr(args, 'directory', None) is not None,
        getattr(args, 'create_references', False),
        getattr(args, 'no_backups', False),
        getattr(args, 'use_ocr', False),
    )
    return 'cli' if any(cli_actions) else 'web'


def main():
    """
    Main entry point (console script `litorganizer`, `python -m litorganizer`).
    """
    args = process_command_line()
    
    # Setup logging
    log_level = logging.DEBUG if args.verbose else logging.INFO
    logger = setup_logger('litorganizer', log_level)
    
    logger.debug(f"LitOrganizer v{__version__} starting...")
    
    # Determine mode
    if select_mode(args) == 'web':
        # Default: Web interface mode
        from litorganizer.web.app import launch_web
        launch_web(logger, port=args.port)
    else:
        # Command line mode
        try:
            from litorganizer.utils.pdf_metadata_extractor import load_api_config
            api_config = load_api_config()

            processor = PDFProcessor(
                directory=args.directory or 'pdf',
                use_ocr=args.use_ocr,
                create_references=args.create_references,
                create_backups=not args.no_backups,
                move_problematic=True,  # Always move problematic files
                auto_analyze=False,  # Fixed to False - DOI only mode
                logger=logger,
                api_config=api_config,
            )
            
            # Process files
            result = processor.process_files()
            if not result:
                logger.error("Processing failed.")
                sys.exit(1)
                
        except Exception as e:
            logger.error(f"Error processing files: {e}")
            if args.verbose:
                import traceback
                logger.debug(traceback.format_exc())
            sys.exit(1)


if __name__ == '__main__':
    main()
