"""
PDF renaming and processing module.

This module handles the main PDF processing functionality, including
metadata extraction, file detection, and renaming operations based on
bibliographic information such as authors, year, and title.
"""

import os
import logging
import threading
from pathlib import Path
from typing import Dict, List, Optional, Union, Any, Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests

from litorganizer.utils.file_utils import ensure_dir, sanitize_filename
from litorganizer.utils.safe_fs import safe_move, safe_copy
from litorganizer.utils import pdf_metadata_extractor as pdf_extractor
from litorganizer.utils import gemini_client
from litorganizer.utils.pdf_metadata_extractor import (
    extract_doi,
    get_metadata_from_multiple_sources,
    has_sufficient_metadata,
    search_crossref_by_title,
    metadata_found_in_pdf,
    first_author_family,
    author_display,
    normalize_authors,
)
from litorganizer.utils.reference_formatter import create_apa7_citation, create_apa7_reference


# Outcome counters (contract C3)
OUTCOME_KEYS = (
    'renamed_doi', 'renamed_fallback_api', 'renamed_fallback_ai',
    'unnamed_missing_doi', 'unnamed_insufficient', 'unnamed_title_mismatch',
    'skipped_network', 'skipped_backup_failure', 'skipped_move_failure', 'skipped_stopped',
    'error_pdf_read', 'error_encrypted', 'error_other',
)

# Target maximum length of a full path (Windows MAX_PATH is 260)
MAX_PATH_LEN = 240
# Room kept for a "_N" collision suffix and the ".<name>.partial" temp file of safe_fs
PATH_RESERVE = 16
# Category folder names are capped so deep category paths stay valid
MAX_FOLDER_NAME_LEN = 100


# Most file systems (ext4, APFS, Docker volumes) limit one name to 255 bytes.
# 9 bytes are kept for the ".partial" temp suffix of safe_fs plus 8 for "_N".
MAX_NAME_BYTES = 255 - 9 - 8


def _truncate_bytes(text: str, max_bytes: int) -> str:
    """Cut ``text`` to at most ``max_bytes`` UTF-8 bytes without splitting a character."""
    if max_bytes <= 0:
        return ''
    return text.encode('utf-8')[:max_bytes].decode('utf-8', 'ignore')


def fit_filename_to_path(target_dir: Union[str, Path], filename: str,
                         max_path: int = MAX_PATH_LEN, reserve: int = PATH_RESERVE) -> str:
    """
    Shorten ``filename`` (keeping its extension) so that ``target_dir / filename``,
    plus room for a collision suffix, stays within ``max_path`` characters and
    the name itself within the per-name byte limit of the file system.
    """
    limit = max_path - len(os.path.abspath(str(target_dir))) - 1 - reserve
    if len(filename) <= limit and len(filename.encode('utf-8')) <= MAX_NAME_BYTES:
        return filename
    stem, ext = os.path.splitext(filename)
    keep = max(limit - len(ext), 10)
    stem = stem[:keep]
    stem = _truncate_bytes(stem, MAX_NAME_BYTES - len(ext.encode('utf-8')))
    return stem.rstrip(' .') + ext


def _xlsx_safe(value: Any) -> Any:
    """Escape text that Excel would otherwise interpret as a formula."""
    if isinstance(value, str) and value[:1] in ('=', '+', '-', '@', '\t', '\r'):
        return "'" + value
    return value


def _first_subject(metadata: Dict[str, Any]) -> str:
    """Return the first subject of a C1 metadata dict ("" if none)."""
    subjects = metadata.get('subjects')
    if isinstance(subjects, str):
        subjects = [subjects]
    if isinstance(subjects, (list, tuple)):
        for subject in subjects:
            if isinstance(subject, str) and subject.strip():
                return subject.strip()
    category = metadata.get('category')
    return category.strip() if isinstance(category, str) else ''


class PDFProcessor:
    """
    Process PDF files to extract metadata and rename according to citation format.
    """

    def __init__(
        self,
        directory: Union[str, Path] = "pdf",
        use_ocr: bool = False,
        create_references: bool = False,
        create_backups: bool = True,
        move_problematic: bool = False,
        problematic_dir: Optional[Union[str, Path]] = None,
        auto_analyze: bool = False,
        categorize_options: Optional[Dict[str, bool]] = None,
        max_workers: int = 4,
        logger: Optional[logging.Logger] = None,
        api_config: Optional[Dict[str, Any]] = None,
        separate_ai_folder: bool = False
    ):
        """
        Initialize a new PDFProcessor instance.

        Args:
            directory (Union[str, Path]): Directory containing PDF files to process
            use_ocr (bool): Whether to use OCR for text extraction
            create_references (bool): Whether to create a references file
            create_backups (bool): Whether to create backups of original files
            move_problematic (bool): Whether to move Unnamed Article files to separate directory
            problematic_dir (Optional[Union[str, Path]]): Directory to move Unnamed Article files to
            auto_analyze (bool): Whether to automatically analyze the content of PDFs
            categorize_options (Optional[Dict[str, bool]]): Options for categorizing files by metadata
            max_workers (int): Maximum number of worker threads
            logger (Optional[logging.Logger]): Logger instance
            api_config (Optional[Dict[str, Any]]): API configuration dict (loaded once by the caller)
            separate_ai_folder (bool): Whether to place AI-named files in a separate folder
        """
        # Convert to Path objects
        self.directory = Path(directory)
        self.use_ocr = use_ocr
        self.create_references = create_references
        self.references = []
        self.move_problematic = move_problematic
        self.problematic_dir = Path(problematic_dir) if problematic_dir else self.directory / "Unnamed Article"
        self.auto_analyze = auto_analyze
        self.created_references_file = False
        self.logger = logger or logging.getLogger('litorganizer.processor')

        # Tell the user once (not per file) when OCR was requested but cannot work
        if self.use_ocr and not pdf_extractor.OCR_AVAILABLE:
            self.logger.warning(pdf_extractor.OCR_MISSING_PACKAGES_WARNING)
        elif self.use_ocr:
            tools_warning = pdf_extractor.check_ocr_system_tools()
            if tools_warning:
                self.logger.warning(tools_warning)

        # Fix backup directory settings - use only a single backup folder
        self.backup_dir = self.directory / "backups" if create_backups else None

        # Debug: Log backup configuration
        if logger:
            logger.info(f"[BACKUP CONFIG] create_backups={create_backups}, backup_dir={self.backup_dir}")

        # Set up Categorized Article directory
        self.categorized_dir = self.directory / "Categorized Article"

        # Set up Named Article directory (DOI-named and API-matched files)
        self.named_article_dir = self.directory / "Named Article"

        # Folder for AI-named files (only used when separate_ai_folder is set)
        self.ai_named_dir = self.directory / "AI Named Content"
        self.separate_ai_folder = separate_ai_folder

        self.create_backups = create_backups
        self.max_workers = max_workers
        self.api_config = api_config or {}
        self.event_callback = None  # Optional callback for UI events (e.g. Gemini status)
        # Optional callable polled before each file; True means "stop, skip the rest"
        self.should_stop: Optional[Callable[[], bool]] = None

        # Set default categorize options if none provided
        self.categorize_options = categorize_options or {}

        # Guards all shared counters and lists below
        self._lock = threading.RLock()

        # Stats counters
        self.processed_count = 0
        self.renamed_count = 0
        self.problematic_count = 0
        self.skipped_count = 0
        self.outcome_counts: Dict[str, int] = {key: 0 for key in OUTCOME_KEYS}

        # Categorization statistics dictionaries
        self.category_counts = {
            'journal': {},
            'author': {},
            'year': {},
            'subject': {}
        }
        self.categorized_file_count = {
            'journal': 0,
            'author': 0,
            'year': 0,
            'subject': 0
        }

        # Make sure directories exist
        ensure_dir(self.directory)
        if self.move_problematic:
            ensure_dir(self.problematic_dir)
        if self.create_backups:
            ensure_dir(self.backup_dir)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _config_kwargs(self) -> Dict[str, Any]:
        """Pass the already loaded config to metadata functions (they load it themselves otherwise)."""
        return {'config': self.api_config} if self.api_config else {}

    def _emit(self, event: str, data: Dict[str, Any]) -> None:
        if self.event_callback:
            try:
                self.event_callback(event, data)
            except Exception as e:
                self.logger.debug(f"Event callback failed for {event}: {e}")

    def _stop_requested(self) -> bool:
        if not self.should_stop:
            return False
        try:
            return bool(self.should_stop())
        except Exception as e:
            self.logger.debug(f"should_stop callback failed: {e}")
            return False

    def _record(self, outcome: str) -> None:
        """Count one finished file under the lock (contract C3)."""
        with self._lock:
            self.outcome_counts[outcome] = self.outcome_counts.get(outcome, 0) + 1
            if outcome.startswith('renamed'):
                self.renamed_count += 1
            elif outcome.startswith('skipped'):
                self.skipped_count += 1
            else:
                self.problematic_count += 1
            self.processed_count = self.renamed_count + self.problematic_count + self.skipped_count

    def _find_pdfs(self) -> List[Path]:
        """Top-level PDF files, matched case-insensitively (.pdf, .PDF, .Pdf)."""
        try:
            return sorted(
                (p for p in self.directory.iterdir() if p.is_file() and p.suffix.lower() == '.pdf'),
                key=lambda p: p.name.lower(),
            )
        except OSError as e:
            self.logger.error(f"Cannot list directory {self.directory}: {e}")
            return []

    @staticmethod
    def _folder_name(value: Any) -> str:
        return sanitize_filename(str(value), max_length=MAX_FOLDER_NAME_LEN)

    def _fit_filename(self, target_dir: Path, filename: str) -> str:
        fitted = fit_filename_to_path(target_dir, filename)
        if fitted != filename:
            self.logger.info(f"Shortened file name to keep the path short: {filename} -> {fitted}")
        return fitted

    # ------------------------------------------------------------------
    # Batch processing
    # ------------------------------------------------------------------

    def process_files(self) -> bool:
        """
        Process all PDF files in the directory.

        Returns:
            bool: True if processing was successful, False otherwise
        """
        self.logger.info(f"Starting PDF processing in directory: {self.directory}")

        # Get all PDF files
        pdf_files = self._find_pdfs()

        if not pdf_files:
            self.logger.warning(f"No PDF files found in {self.directory}")
            return False

        self.logger.info(f"Found {len(pdf_files)} PDF files to process")

        # Reset counters
        with self._lock:
            self.processed_count = 0
            self.renamed_count = 0
            self.problematic_count = 0
            self.skipped_count = 0
            self.outcome_counts = {key: 0 for key in OUTCOME_KEYS}
            self.references = []
            for key in self.category_counts:
                self.category_counts[key] = {}
                self.categorized_file_count[key] = 0

        # Use thread pool to process files in parallel. process_file records the
        # outcome of every file itself, so nothing is counted here.
        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            futures = [executor.submit(self.process_file, pdf_file) for pdf_file in pdf_files]
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception as e:
                    self.logger.error(f"Error in worker thread: {str(e)}")

        # Summary
        self.logger.info("-" * 40)
        self.logger.info(f"Processing complete. Files processed: {self.processed_count}")
        self.logger.info(f"Files successfully renamed: {self.renamed_count}")
        self.logger.info(f"Problematic files (not renamed): {self.problematic_count}")
        self.logger.info(f"Files skipped (left in place): {self.skipped_count}")

        # Write references file if requested
        if self.create_references and self.references:
            self.write_references_file()

        return True

    # ------------------------------------------------------------------
    # Single file
    # ------------------------------------------------------------------

    def process_file(self, file_path: Path) -> bool:
        """
        Process a single PDF file and record its outcome.

        Args:
            file_path (Path): Path to the PDF file

        Returns:
            bool: True if the file was renamed, False otherwise (problematic or skipped)
        """
        file_path = Path(file_path)
        logger = self.logger

        if self._stop_requested():
            logger.info(f"Stop requested: skipping {file_path.name}")
            self._record('skipped_stopped')
            return False

        ctx: Dict[str, Any] = {}
        try:
            self._process_file_inner(file_path, ctx)
        except Exception as e_main:  # General catch-all
            logger.error(f"Unexpected Error processing file {file_path.name}: {e_main}", exc_info=True)
            # Never touch a file that was already moved and named
            if not ctx.get('outcome'):
                ctx['outcome'] = 'error_other'
                if file_path.exists():
                    self._move_to_problematic(file_path, f"Unexpected_{type(e_main).__name__}")

        outcome = ctx.get('outcome') or 'error_other'
        self._record(outcome)
        return outcome.startswith('renamed')

    def _process_file_inner(self, file_path: Path, ctx: Dict[str, Any]) -> None:
        """Run the pipeline for one file; sets ctx['outcome'] when the file's fate is final."""
        logger = self.logger
        filename = file_path.name

        logger.info(f"Processing file: {filename}")

        # Step 1: Extract DOI from PDF
        try:
            doi = extract_doi(file_path, self.use_ocr)
        except pdf_extractor.PDFAccessError as e_access:
            # Locked, permission denied, share offline: not a corrupt PDF, so leave it alone
            logger.error(f"Cannot open {filename}: {e_access}. File left in place; it will be retried on the next run.")
            ctx['outcome'] = 'skipped_move_failure'
            return
        except pdf_extractor.PDFReadError as e_pdf_read:
            logger.error(f"PDF Processing Error (read): Failed to process {filename}: {e_pdf_read}")
            ctx['outcome'] = 'error_pdf_read'
            self._move_to_problematic(file_path, "PDF_Read")
            return
        except pdf_extractor.PDFEncryptedError as e_pdf_encrypt:
            logger.error(f"PDF Processing Error (encrypted): File {filename} is encrypted: {e_pdf_encrypt}")
            ctx['outcome'] = 'error_encrypted'
            self._move_to_problematic(file_path, "Encrypted")
            return
        except Exception as e_doi_extract:  # Other DOI extraction errors
            logger.error(f"Error extracting DOI from {filename}: {e_doi_extract}", exc_info=True)
            ctx['outcome'] = 'error_other'
            self._move_to_problematic(file_path, f"DOI_Extract_Error_{type(e_doi_extract).__name__}")
            return

        metadata = None
        unnamed_outcome = 'unnamed_missing_doi'
        unnamed_tag = "Missing_DOI"

        if not doi:
            logger.warning(f"No DOI found in {filename}. Attempting content-based fallback...")
        else:
            logger.info(f"Found DOI: {doi}")

            # Step 2: Get metadata using multiple API strategy
            try:
                metadata = get_metadata_from_multiple_sources(doi, **self._config_kwargs())
            except requests.exceptions.RequestException as e_api:
                logger.error(f"API Error (network/http): Failed to fetch metadata for DOI {doi}: {e_api}")
                # Transient network/API problem: leave the file in place so it is retried on the next run
                logger.warning(f"Network error for {filename} (DOI {doi}): file left in place, NOT moved to Unnamed Article; it will be retried on the next run.")
                ctx['outcome'] = 'skipped_network'
                return
            except Exception as e_meta_fetch:
                logger.error(f"Error fetching metadata for DOI {doi}: {e_meta_fetch}", exc_info=True)
                ctx['outcome'] = 'error_other'
                self._move_to_problematic(file_path, "Metadata_Fetch_Error")
                return

            if metadata and has_sufficient_metadata(metadata):
                # A misread DOI can resolve to another work: its title or authors must be in the PDF
                title_match = metadata_found_in_pdf(file_path, metadata)
                if title_match is not False:
                    source = metadata.get('source', 'Unknown API')
                    logger.debug(f"Sufficient metadata found for {filename} via {source}")
                    self._name_from_metadata(file_path, metadata, doi, ctx)
                    return
                logger.warning(f"Neither the title ('{str(metadata.get('title'))[:80]}') nor the authors "
                               f"of DOI {doi} appear in the first pages of {filename}. The DOI was probably "
                               f"misread; not using it. Attempting content-based fallback...")
                unnamed_outcome = 'unnamed_title_mismatch'
                unnamed_tag = "DOI_Title_Mismatch"
                doi = None
            else:
                logger.warning(f"Insufficient or no metadata found for DOI: {doi}. Attempting content-based fallback...")
                unnamed_outcome = 'unnamed_insufficient'
                unnamed_tag = "Insufficient_Metadata"

        # Content-based fallback (Gemini + Crossref title search)
        fallback_result = self._process_doi_fallback(file_path, ctx, known_doi=doi or '')
        if fallback_result is True:
            self._post_move(ctx['path'], ctx['metadata'])
            return
        if fallback_result is None:
            # Backup or move failed: file is still in its original place; retry next run
            failure = ctx.get('failure')
            if failure == 'network':
                ctx['outcome'] = 'skipped_network'
                return
            logger.error(f"Could not back up or move {filename}. File left in place; it will be retried on the next run.")
            ctx['outcome'] = ('skipped_backup_failure' if failure == 'backup'
                              else 'skipped_move_failure')
            return

        logger.warning(f"No usable metadata for {filename}. Moving to Unnamed.")
        ctx['outcome'] = unnamed_outcome
        self._move_to_problematic(file_path, unnamed_tag)

    def _name_from_metadata(self, file_path: Path, metadata: Dict[str, Any], doi: str,
                            ctx: Dict[str, Any]) -> None:
        """Rename/move a file into Named Article using sufficient DOI-based metadata."""
        citation = self.format_citation(metadata)
        title = metadata.get('title') or 'Untitled'
        new_filename_base = self.format_filename(citation, title)
        new_filename = new_filename_base + file_path.suffix

        result: Dict[str, Any] = {}
        moved = self._move_to_fallback_dir(file_path, new_filename, new_filename_base,
                                           self.named_article_dir, "Named Article", result)
        if not moved:
            ctx['outcome'] = ('skipped_backup_failure' if result.get('failure') == 'backup'
                              else 'skipped_move_failure')
            return

        # From here on the file is renamed, whatever happens to categorization/references
        ctx['outcome'] = 'renamed_doi'
        ctx['path'] = result['path']
        if not metadata.get('doi'):
            metadata = dict(metadata, doi=doi)
        self._post_move(result['path'], metadata)

    def _post_move(self, final_path: Path, metadata: Dict[str, Any]) -> None:
        """Categorize and add references after a successful move. Never raises."""
        logger = self.logger

        if any(self.categorize_options.values()):
            try:
                if self.categorize_file(final_path, metadata, final_path.name):
                    logger.info(f"Categorization process completed for {final_path.name} (at least one category created).")
            except Exception as e_cat:
                logger.error(f"Categorization failed for {final_path.name}: {e_cat}", exc_info=True)

        if self.create_references:
            try:
                reference_entry = create_apa7_reference(metadata)
                entry = {
                    'reference': reference_entry,
                    'filename': final_path.name,
                    'doi': metadata.get('doi') or '',
                    'author': first_author_family(metadata),
                    'journal': metadata.get('journal') or '',
                    'year': str(metadata.get('year') or ''),
                    'subject': _first_subject(metadata),
                }
                with self._lock:
                    self.references.append(entry)
            except Exception as e_ref:
                logger.error(f"Error generating reference for {final_path.name}: {e_ref}", exc_info=True)

    def format_citation(self, metadata: Dict[str, Any]) -> str:
        """
        Formats the citation string based on metadata.

        Args:
            metadata (Dict[str, Any]): Metadata dictionary

        Returns:
            str: Formatted citation string, e.g. "(Smith, 2020)"
        """
        if not isinstance(metadata, dict):
            return create_apa7_citation(metadata)
        family = first_author_family(metadata)
        prepared = dict(metadata)
        prepared['authors'] = [{'family': family, 'given': ''}] if family else []
        return create_apa7_citation(prepared)

    def format_filename(self, citation: str, title: str) -> str:
        """
        Creates a sanitized filename from citation and title.

        Args:
            citation (str): Formatted citation string
            title (str): Article title

        Returns:
            str: Sanitized filename string (excluding extension)
        """
        # Basic format: Citation - Title
        # Ensure title is also somewhat limited in length if needed
        max_title_len = 80
        title = str(title or '')
        short_title = title[:max_title_len] + '...' if len(title) > max_title_len else title

        base_filename = f"{citation} - {short_title}"

        # Sanitize the entire string as if it carried its extension, so that the
        # "..." of a shortened title is not treated as trailing dots.
        sanitized_filename = sanitize_filename(base_filename + '.pdf')[:-4]

        # Optional: Further length check on the final sanitized name
        max_total_len = 150 # Example limit
        if len(sanitized_filename) > max_total_len:
            sanitized_filename = sanitized_filename[:max_total_len]

        return sanitized_filename

    # ------------------------------------------------------------------
    # References
    # ------------------------------------------------------------------

    def write_references_file(self) -> None:
        """
        Write references to file in APA7 format.

        Creates both an Excel file (references.xlsx) and a text file (references.txt).
        Format: Author - Filename - Bibliography(APA7)

        Also creates reference files sorted by categories.
        """
        with self._lock:
            references = list(self.references)
        if not references:
            self.logger.info("No references to write.")
            return

        try:
            # 1. Create main reference file
            self._create_reference_files(self.directory, references, "All References")

            # 2. Create reference files by categories
            groups = (
                ('by_subject', 'subject'),
                ('by_journal', 'journal'),
                ('by_author', 'author'),
                ('by_year', 'year'),
            )
            for option, key in groups:
                if not self.categorize_options.get(option, False):
                    continue
                # Group by the folder the value maps to (case-insensitively), so two
                # values sharing one folder never overwrite each other's files
                grouped: Dict[str, list] = {}
                labels: Dict[str, str] = {}
                for ref in references:
                    value = str(ref.get(key) or '')
                    if not value.strip():
                        continue
                    folder = self._folder_name(value)
                    if not folder:
                        continue
                    grouped.setdefault(folder.casefold(), []).append(ref)
                    labels.setdefault(folder.casefold(), value)
                for folder_key, refs in grouped.items():
                    value = labels[folder_key]
                    folder = self._folder_name(value)
                    group_dir = ensure_dir(self.categorized_dir / option / folder)
                    self._create_reference_files(group_dir, refs, f"References for {value}")

        except Exception as e:
            self.logger.error(f"Error writing references file: {e}")

    def _create_reference_files(self, directory: Path, references: list, title: str = "References") -> None:
        """
        Creates reference files for the given references in the specified directory.

        Args:
            directory (Path): Directory where the files will be created
            references (list): List of references
            title (str, optional): Title for the references. Defaults to "References".
        """
        try:
            # Excel format using pandas
            try:
                import pandas as pd

                # Create DataFrame with required columns; text that starts with
                # = + - @ is escaped so Excel never treats it as a formula
                data = []
                for ref_item in references:
                    data.append({
                        'DOI': _xlsx_safe(ref_item['doi']),
                        'Author': _xlsx_safe(ref_item['author']),
                        'Filename': _xlsx_safe(ref_item['filename']),
                        'Bibliography (APA7)': _xlsx_safe(ref_item['reference'])
                    })

                df = pd.DataFrame(data)

                # Save to Excel
                excel_path = directory / "references.xlsx"
                df.to_excel(excel_path, index=False)
                self.logger.info(f"References saved to Excel: {excel_path}")
            except ImportError:
                self.logger.warning("pandas not installed, cannot write Excel file")
            except Exception as e_xlsx:
                # e.g. the workbook is open in Excel; still write the text file below
                self.logger.error(f"Could not write Excel references in {directory}: {e_xlsx}")

            # Also save as text file
            text_path = directory / "references.txt"
            with open(text_path, 'w', encoding='utf-8') as f:
                f.write(f"=== {title} ===\n\n")
                for ref_item in references:
                    f.write(f"DOI: {ref_item['doi']}\n")
                    f.write(f"Author: {ref_item['author']}\n")
                    f.write(f"Filename: {ref_item['filename']}\n")
                    f.write(f"Bibliography (APA7): {ref_item['reference']}\n")
                    f.write("\n---\n\n")

            self.logger.info(f"References saved to text file: {text_path}")
        except Exception as e:
            self.logger.error(f"Error creating reference files in {directory}: {e}")

    # ------------------------------------------------------------------
    # Categorization
    # ------------------------------------------------------------------

    def categorize_file(self, source_file_path: Path, metadata: Dict[str, Any], target_filename: str) -> bool:
        """
        Categorize the file based on metadata if options are enabled.
        Copies the file to category subfolders.

        Args:
            source_file_path (Path): The path of the successfully renamed file in the 'Named Article' directory.
            metadata (Dict[str, Any]): The metadata dictionary for the file.
            target_filename (str): The final filename (e.g., '(Author, Year) - Title.pdf').

        Returns:
            bool: True if at least one categorization was successful, False otherwise.
        """
        if not any(self.categorize_options.values()):
            return False # No categorization requested

        if not self.categorized_dir:
             self.logger.error("Categorization failed: Categorized Article directory is not set.")
             return False

        ensure_dir(self.categorized_dir)

        at_least_one_category_created = False

        # --- Category extraction logic ---
        category_values = {}
        if self.categorize_options.get("by_journal"):
            journal = metadata.get('journal')
            if journal:
                category_values['journal'] = self._folder_name(journal)
        if self.categorize_options.get("by_author"):
            family = first_author_family(metadata)
            if family:
                category_values['author'] = self._folder_name(family)
        if self.categorize_options.get("by_year"):
            year = metadata.get('year')
            if year:
                category_values['year'] = self._folder_name(year)
        if self.categorize_options.get("by_subject"):
            subject = _first_subject(metadata)
            if subject:
                category_values['subject'] = self._folder_name(subject)

        # --- Copy file to respective category folders ---
        for category_type, folder_name in category_values.items():
            if not folder_name: continue # Skip if folder name is empty

            category_target_folder = self.categorized_dir / f"by_{category_type}" / folder_name
            try:
                ensure_dir(category_target_folder)

                # Copy the file from the 'Named Article' directory
                fitted_name = self._fit_filename(category_target_folder, target_filename)
                destination_path = safe_copy(source_file_path, category_target_folder, fitted_name)
                self.logger.info(f"Successfully categorized (copied) to 'by_{category_type}': {destination_path}")

                # --- Update categorization statistics ---
                with self._lock:
                    counts = self.category_counts[category_type]
                    counts[folder_name] = counts.get(folder_name, 0) + 1
                    self.categorized_file_count[category_type] += 1

                at_least_one_category_created = True
                # (Reference files per category are written once by write_references_file.)

            except (OSError, IOError, PermissionError) as e:
                self.logger.error(f"File System Error (categorize copy): Failed to copy {target_filename} to {category_target_folder}: {e}")
            except Exception as e_cat:
                 self.logger.error(f"Error during categorization of {target_filename} to by_{category_type}/{folder_name}: {e_cat}", exc_info=True)

        if at_least_one_category_created:
             self.logger.info(f"Categorization process completed for {target_filename} (at least one category created).")
        else:
             self.logger.warning(f"Categorization enabled but no suitable categories found or created for {target_filename}.")

        return at_least_one_category_created

    # ------------------------------------------------------------------
    # Content-based fallback
    # ------------------------------------------------------------------

    def _gemini_settings(self):
        """Return (api_key, model) when Gemini may be used, else (None, None)."""
        gemini_config = (self.api_config or {}).get('gemini') or {}
        key = str(gemini_config.get('api_key') or '').strip()
        if not gemini_config.get('enabled', False) or not key or pdf_extractor._is_placeholder(key):
            return None, None
        model = str(gemini_config.get('model') or '').strip() or None
        return key, model

    def _gemini_disabled_reason(self) -> Optional[str]:
        try:
            return (gemini_client.get_status() or {}).get('disabled_reason')
        except Exception:
            return None

    def _process_doi_fallback(self, file_path: Path, ctx: Optional[Dict[str, Any]] = None,
                              known_doi: str = '') -> Optional[bool]:
        """
        Content fallback: extract metadata from PDF content with Gemini, then try Crossref title search.

        Flow:
          1. Extract title/authors/year from the PDF content with Gemini
          2. Search Crossref by title (query.bibliographic)
          3. If a match is accepted -> move to 'Named Article'
          4. If no match but sufficient Gemini metadata -> 'Named Article' or 'AI Named Content'
             (if separate folder enabled)
          5. Otherwise return False (caller handles Unnamed)

        Args:
            file_path (Path): Path to the PDF file
            ctx (dict, optional): Receives 'path', 'metadata' and 'outcome' on success, 'failure' on None
            known_doi (str): DOI found in the PDF, used when the chosen metadata has none

        Returns:
            Optional[bool]: True if the file was named and moved; False if nothing usable was
            found (caller may move it to Unnamed); None if the backup or move failed and the
            file must be left in place.
        """
        logger = self.logger
        filename = file_path.name
        ctx = ctx if ctx is not None else {}

        try:
            gemini_key, gemini_model = self._gemini_settings()
            if not gemini_key:
                logger.info(f"[DOI FALLBACK] Gemini AI disabled or no API key. Skipping fallback: {filename}")
                return False

            disabled_reason = self._gemini_disabled_reason()
            if disabled_reason:
                logger.info(f"[DOI FALLBACK] Gemini AI is disabled for this run ({disabled_reason}). Skipping fallback: {filename}")
                return False

            logger.info(f"[DOI FALLBACK] Trying Gemini AI extraction for {filename}...")
            self._emit('gemini_status', {
                'status': 'connecting',
                'filename': filename,
                'message': f'Connecting to Gemini AI: {filename}'
            })

            try:
                content_metadata = gemini_client.extract_metadata_with_gemini(
                    file_path, gemini_key, model=gemini_model, raise_transient=True)
            except (gemini_client.GeminiQuotaError, gemini_client.GeminiNetworkError) as e_transient:
                # Temporary Gemini problem (network / quota): keep the file for the next run
                logger.warning(f"[DOI FALLBACK] Gemini temporarily unavailable for {filename}: {e_transient}. "
                               f"File left in place; it will be retried on the next run.")
                self._emit('gemini_status', {
                    'status': 'failed',
                    'filename': filename,
                    'message': f'Gemini temporarily unavailable, file kept for next run: {filename}',
                })
                ctx['failure'] = 'network'
                return None

            if content_metadata:
                logger.info(f"[DOI FALLBACK] Gemini AI extraction successful for {filename}")
                self._emit('gemini_status', {
                    'status': 'success',
                    'filename': filename,
                    'message': f'Gemini AI success: {filename}',
                    'title': content_metadata.get('title', ''),
                    'authors': [name for name in (author_display(a) for a in
                                (content_metadata.get('authors') or [])) if name],
                    'year': content_metadata.get('year', ''),
                })
            else:
                logger.info(f"[DOI FALLBACK] Gemini AI found no results: {filename}")
                reason = self._gemini_disabled_reason()
                self._emit('gemini_status', {
                    'status': 'failed',
                    'filename': filename,
                    'message': (f'Gemini AI disabled: {reason}' if reason
                                else f'Gemini AI found no results: {filename}'),
                })
                return False

            extracted_title = content_metadata.get('title', '') or ''
            extracted_authors = normalize_authors(content_metadata.get('authors'))
            extracted_year = content_metadata.get('year', '')

            if len(extracted_title.strip()) < 10:
                logger.info(f"[DOI FALLBACK] Title too short or empty for {filename}: '{extracted_title}'")
                return False

            logger.info(f"[DOI FALLBACK] Extracted title: {extracted_title[:80]}...")

            # Step 2: Search Crossref by title
            logger.info(f"[DOI FALLBACK] Searching Crossref by title for {filename}...")
            try:
                crossref_metadata = search_crossref_by_title(
                    title=extracted_title,
                    authors=extracted_authors or None,
                    year=extracted_year,
                    **self._config_kwargs()
                )
            except Exception as e_title:
                logger.warning(f"[DOI FALLBACK] Crossref title search failed for {filename}: {e_title}")
                crossref_metadata = None

            if crossref_metadata and has_sufficient_metadata(crossref_metadata):
                logger.info(f"[DOI FALLBACK] Crossref title match for {filename}! "
                           f"Similarity: {crossref_metadata.get('match_similarity', 'N/A')}")
                return self._fallback_move(file_path, crossref_metadata, known_doi, self.named_article_dir,
                                           "Named Article (API Matched)", 'renamed_fallback_api', ctx)

            # Step 4: No Crossref match - use Gemini metadata
            if has_sufficient_metadata(content_metadata):
                if self.separate_ai_folder:
                    logger.info(f"[DOI FALLBACK] Using Gemini AI metadata for {filename} -> AI Named Content")
                    return self._fallback_move(file_path, content_metadata, known_doi, self.ai_named_dir,
                                               "AI Named Content", 'renamed_fallback_ai', ctx)
                logger.info(f"[DOI FALLBACK] Using Gemini AI metadata for {filename} -> Named Article")
                return self._fallback_move(file_path, content_metadata, known_doi, self.named_article_dir,
                                           "Named Article (AI)", 'renamed_fallback_ai', ctx)

            logger.info(f"[DOI FALLBACK] Insufficient Gemini metadata for {filename}, fallback failed.")
            return False

        except Exception as e:
            logger.error(f"[DOI FALLBACK] Error during fallback processing for {filename}: {e}", exc_info=True)
            return False

    def _fallback_move(self, file_path: Path, metadata: Dict[str, Any], known_doi: str, target_dir: Path,
                       dir_label: str, outcome: str, ctx: Dict[str, Any]) -> Optional[bool]:
        """Name a file from fallback metadata and move it; fills ctx on success or failure."""
        if known_doi and not metadata.get('doi'):
            metadata = dict(metadata, doi=known_doi)
        citation = self.format_citation(metadata)
        new_filename_base = self.format_filename(citation, metadata.get('title') or 'Untitled')
        new_filename = new_filename_base + file_path.suffix

        result: Dict[str, Any] = {}
        moved = self._move_to_fallback_dir(file_path, new_filename, new_filename_base,
                                           target_dir, dir_label, result)
        if moved:
            ctx['outcome'] = outcome
            ctx['path'] = result['path']
            ctx['metadata'] = metadata
            return True
        ctx['failure'] = result.get('failure', 'move')
        return None

    def _move_to_fallback_dir(self, file_path: Path, new_filename: str, new_filename_base: str, target_dir: Path,
                              dir_label: str, result: Optional[Dict[str, Any]] = None) -> Optional[bool]:
        """
        Move a file to a named directory (Named Article or AI Named Content)
        with backup support.

        Args:
            file_path (Path): Original file path
            new_filename (str): New filename with extension
            new_filename_base (str): New filename without extension
            target_dir (Path): Target directory
            dir_label (str): Label for logging
            result (dict, optional): Receives 'path' on success, 'failure' ('backup' or 'move') on failure

        Returns:
            Optional[bool]: True if move was successful; None if the backup or move failed
            (original left in place)
        """
        logger = self.logger
        result = result if result is not None else {}

        try:
            ensure_dir(target_dir)

            # Create backup before moving; if it fails, leave the original untouched
            if self.create_backups and self.backup_dir:
                try:
                    ensure_dir(self.backup_dir)
                    backup_path = safe_copy(file_path, self.backup_dir, file_path.name)
                    logger.info(f"[BACKUP OK] Created backup: {backup_path}")
                except Exception as e_backup:
                    logger.error(f"[BACKUP FAIL] Error creating backup for {file_path.name}: {e_backup}. Original left in place.")
                    result['failure'] = 'backup'
                    return None
            else:
                logger.warning(f"[BACKUP SKIP] Backup disabled for {file_path.name}.")

            # Move file (unique name, never overwrites; name shortened to keep the path valid)
            fitted_name = self._fit_filename(target_dir, new_filename)
            output_path = safe_move(file_path, target_dir, fitted_name)
            logger.info(f"Moved to {dir_label}: {output_path}")
            result['path'] = output_path
            return True

        except Exception as e:
            logger.error(f"Error moving file to {dir_label}: {e}. Original left in place.", exc_info=True)
            result['failure'] = 'move'
            return None

    def _move_to_problematic(self, file_path: Path, reason_tag: str) -> None:
         """ Helper function to move a file to the problematic directory. """
         if not self.move_problematic or not self.problematic_dir:
             return # Moving problematic files is disabled

         try:
             ensure_dir(self.problematic_dir)
             name = self._fit_filename(self.problematic_dir, f"ERROR_{reason_tag}_{file_path.name}")
             target_path = safe_move(file_path, self.problematic_dir, name)
             self.logger.info(f"Moved file with {reason_tag} to Unnamed Article: {target_path}")
         except (OSError, IOError, PermissionError) as e_move:
             self.logger.error(f"File System Error (move): Failed to move problematic file {file_path.name} for {reason_tag}: {e_move}")
         except Exception as e_generic:
             self.logger.error(f"Error moving problematic file {file_path.name} for {reason_tag}: {e_generic}")
