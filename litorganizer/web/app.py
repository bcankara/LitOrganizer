"""
Flask-based web interface for LitOrganizer.

Provides a local web server with real-time progress updates via WebSocket.
"""

import os
import re
import socket
import gc
import json
import time
import logging
import tempfile
import threading
import traceback
import webbrowser
from pathlib import Path
from typing import Optional, Dict, Any
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

from flask import Flask, render_template, request, jsonify, send_file, send_from_directory
from flask_socketio import SocketIO, emit

from litorganizer.core.pdf_renamer import PDFProcessor
from litorganizer.utils.file_utils import ensure_dir, get_version
from litorganizer.utils.pdf_metadata_extractor import load_api_config, extract_doi, deep_merge, PYMUPDF_LOCK
from litorganizer.web.security import HostGuardMiddleware
from litorganizer.utils.paths import app_home, logs_dir, is_source_checkout, PACKAGE_PARENT

try:  # The Gemini client is a separate module (contract C2)
    from litorganizer.utils import gemini_client
    from litorganizer.utils.gemini_client import (
        list_gemini_models, choose_default_model,
        GeminiError, GeminiAuthError, GeminiQuotaError,
        GeminiModelNotFound, GeminiNetworkError,
    )
except ImportError:  # pragma: no cover - only while the module is unavailable
    gemini_client = None

    class GeminiError(Exception):
        """Fallback base class when gemini_client is unavailable."""

    class GeminiAuthError(GeminiError):
        pass

    class GeminiQuotaError(GeminiError):
        pass

    class GeminiModelNotFound(GeminiError):
        pass

    class GeminiNetworkError(GeminiError):
        pass

    def list_gemini_models(api_key, include_all=False, timeout=10):
        raise GeminiError('Gemini client module is not available.')

    def choose_default_model(models):
        return None

# ---------------------------------------------------------------------------
# Pure helpers (module level so they can be unit-tested)
# ---------------------------------------------------------------------------

# Sub-folders skipped by the keyword search (backups and category copies),
# unless the user selected one of them as the search root.
SEARCH_SKIP_DIRS = ('backups', 'categorized article')

# Cells starting with these characters are interpreted as formulas by Excel
_FORMULA_PREFIXES = ('=', '+', '-', '@', '\t', '\r')

# Outcome keys (contract C3) -> labels for the statistics error breakdown
OUTCOME_ERROR_LABELS = {
    'unnamed_missing_doi': 'Missing DOI',
    'unnamed_insufficient': 'Insufficient Metadata',
    'unnamed_title_mismatch': 'DOI Title Mismatch',
    'error_pdf_read': 'PDF Read Error',
    'error_encrypted': 'PDF Encrypted',
    'error_other': 'Other Error',
    'skipped_network': 'Skipped (Network Error)',
    'skipped_backup_failure': 'Skipped (Backup Failed)',
    'skipped_move_failure': 'Skipped (Move Failed)',
    'skipped_stopped': 'Skipped (Stopped)',
}


def excel_safe(value: Any) -> Any:
    """Prefix text that Excel would treat as a formula with an apostrophe."""
    if isinstance(value, str) and value.startswith(_FORMULA_PREFIXES):
        return "'" + value
    return value


def is_pdf_name(name: str) -> bool:
    """Case-insensitive .pdf check (.PDF, .Pdf, ...)."""
    return name.lower().endswith('.pdf')


def find_pdfs_toplevel(directory: Path) -> list:
    """PDF files directly inside a directory (case-insensitive extension)."""
    try:
        return sorted(
            f for f in Path(directory).iterdir()
            if f.is_file() and is_pdf_name(f.name)
        )
    except OSError:
        return []


def find_pdfs_recursive(directory: Path) -> list:
    """
    All PDFs below a directory (case-insensitive extension) for the keyword search.

    Skips only 'backups' and 'Categorized Article' sub-folders (copies of the
    same files), unless the selected root is itself inside one of them.
    """
    root = Path(directory)
    root_selected_skip = any(part.lower() in SEARCH_SKIP_DIRS for part in root.parts)
    found = []
    for dirpath, dirnames, filenames in os.walk(str(root)):
        if not root_selected_skip:
            dirnames[:] = [d for d in dirnames if d.lower() not in SEARCH_SKIP_DIRS]
        for name in filenames:
            if is_pdf_name(name):
                found.append(Path(dirpath) / name)
    return sorted(found)


SOFT_HYPHEN = '\u00ad'

# "<letter>-<line break><letter>": a word broken across two lines
_LINE_BREAK_HYPHEN = re.compile(r'(?<=[^\W\d_])-[ \t]*[\r\n]+[ \t]*(?=[^\W\d_])')


def clean_search_text(text: str) -> str:
    """
    Replace control characters / line breaks with spaces and collapse whitespace.

    A hyphen at the end of a line inside a word ("relation-\\nship") is replaced by a
    soft hyphen marker so that the search can match both the joined word and the
    hyphenated compound. Use strip_soft_hyphens() for any text shown to the user.

    Known tradeoff: the marker is joined for display and export ("Para-\\nSocial" is shown
    as "ParaSocial"), and an exact-match search for only the second part of a word
    broken at a line end ("known" in "well-\\nknown") does not match, because it cannot
    be told apart from "ship" in "relation-\\nship".
    """
    text = _LINE_BREAK_HYPHEN.sub(SOFT_HYPHEN, text)
    text = re.sub(r'[\x00-\x1f\x7f-\x9f]+', ' ', text)
    return re.sub(r'\s+', ' ', text).strip()


def strip_soft_hyphens(text: str) -> str:
    """Remove the line-break hyphen markers (joins "relation\\u00adship" to "relationship")."""
    return text.replace(SOFT_HYPHEN, '')


def build_search_pattern(keyword: str, use_regex: bool = False, exact_match: bool = False) -> str:
    """
    Build the regular expression used by the keyword search.

    Regex mode: the user's pattern is returned unchanged (it is matched against
    text without soft hyphens, see search_sentence).
    Plain mode: a soft hyphen may appear between any two characters of the keyword,
    and a "-" in the keyword also matches a soft hyphen (line-break hyphen).
    """
    if use_regex:
        return keyword
    parts = []
    for ch in keyword:
        parts.append('(?:-|' + SOFT_HYPHEN + ')' if ch == '-' else re.escape(ch))
    pattern = (SOFT_HYPHEN + '?').join(parts)
    if exact_match:
        pattern = r'\b(?<!\w' + SOFT_HYPHEN + ')' + pattern + r'\b(?!' + SOFT_HYPHEN + r'\w)'
    return pattern


def search_sentence(pattern: str, sentence: str, flags: int = 0, use_regex: bool = False):
    """re.search on a sentence; regex mode ignores the line-break hyphen markers."""
    return re.search(pattern, strip_soft_hyphens(sentence) if use_regex else sentence, flags)


def split_sentences(text: str) -> list:
    """Split text into sentences (keeps abbreviations like 'e.g.' and 'Dr.' together)."""
    sentences = re.split(r'(?<!\w\.\w.)(?<![A-Z][a-z]\.)(?<=\.|\?|!)\s', text)
    return [s.strip() for s in sentences if s.strip()]


def interpret_dialog_result(system: str, returncode: int, stdout: str, stderr: str) -> Dict[str, Any]:
    """
    Interpret the exit status of an external folder dialog (osascript, zenity, kdialog).

    Returns a dict with keys path, cancelled, needs_fallback, error.
    Only an explicit cancel is reported as cancelled; every other failure
    asks the UI to fall back to the built-in folder browser.
    """
    out = {'path': '', 'cancelled': False, 'needs_fallback': False, 'error': ''}
    stderr = (stderr or '').strip()
    if returncode == 0:
        path = (stdout or '').strip()
        if path:
            out['path'] = path
        else:
            out['cancelled'] = True
        return out
    if system == 'Darwin':
        if '(-128)' in stderr:
            out['cancelled'] = True
        else:
            out['needs_fallback'] = True
            out['error'] = stderr or f'osascript exited with code {returncode}'
    else:  # zenity / kdialog: exit 1 with empty stderr means cancel
        if returncode == 1 and not stderr:
            out['cancelled'] = True
        else:
            out['needs_fallback'] = True
            out['error'] = stderr or f'Dialog tool exited with code {returncode}'
    return out


def is_placeholder_key(value: Any) -> bool:
    """True for empty keys and template placeholders such as YOUR_GEMINI_API_KEY."""
    if not isinstance(value, str):
        return True
    v = value.strip()
    return (not v) or v.upper().startswith('YOUR_')


def build_processing_error_payload(exc: BaseException) -> Dict[str, str]:
    """Payload for the processing_error socket event (contract C4)."""
    text = str(exc).strip()
    name = type(exc).__name__
    return {'message': f'{name}: {text}' if text else name}


def build_error_breakdown(outcomes: Dict[str, int]) -> Dict[str, int]:
    """Error breakdown for the statistics page from processor outcome counters."""
    errors = {}
    for key, label in OUTCOME_ERROR_LABELS.items():
        count = int((outcomes or {}).get(key, 0) or 0)
        if count > 0:
            errors[label] = count
    return errors


def gemini_run_summary(client_module) -> Optional[str]:
    """Message to log after a run when Gemini was disabled or a fallback model was used."""
    if client_module is None or not hasattr(client_module, 'get_status'):
        return None
    try:
        status = client_module.get_status() or {}
    except Exception:
        return None
    reason = status.get('disabled_reason')
    if reason:
        return f'Gemini AI was disabled during this run: {reason}'
    if status.get('fallback_used'):
        return f"Gemini fallback model was used during this run (active model: {status.get('active_model') or 'unknown'})."
    return None

# ---------------------------------------------------------------------------
# Application factory
# ---------------------------------------------------------------------------

def create_app() -> tuple:
    """Create and configure the Flask application with SocketIO."""
    app_root = app_home()
    resources_dir = Path(__file__).resolve().parent / 'resources'
    
    app = Flask(
        __name__,
        template_folder=str(Path(__file__).parent / 'templates'),
        static_folder=str(Path(__file__).parent / 'static'),
    )
    app.config['SECRET_KEY'] = 'litorganizer-local-key'
    app.config['APP_ROOT'] = str(app_root)
    # Starting point of the folder picker: the checkout, or the user's home for pip installs
    app.config['BROWSE_ROOT'] = str(app_root if is_source_checkout() else Path.home())
    app.config['TEMPLATES_AUTO_RELOAD'] = True
    app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0
    app.jinja_env.auto_reload = True
    
    # Default Socket.IO origin check is same-origin; optionally widen it explicitly
    cors_env = os.environ.get('LITORGANIZER_CORS_ORIGINS', '').strip()
    socketio_kwargs: Dict[str, Any] = {'async_mode': 'threading'}
    if cors_env:
        socketio_kwargs['cors_allowed_origins'] = [o.strip() for o in cors_env.split(',') if o.strip()]
    socketio = SocketIO(app, **socketio_kwargs)
    
    # Outermost WSGI layer (wraps Flask-SocketIO middleware): DNS rebinding guard
    app.wsgi_app = HostGuardMiddleware(app.wsgi_app)
    
    # Serve the resources folder (logos, icons, etc.)
    @app.route('/resources/<path:filename>')
    def serve_resource(filename):
        return send_from_directory(str(resources_dir), filename)
    
    # -----------------------------------------------------------------------
    # Shared state
    # -----------------------------------------------------------------------
    state: Dict[str, Any] = {
        'processing': False,
        'searching': False,
        'worker_thread': None,
        'search_thread': None,
        'stop_flag': False,
        'search_stop_flag': False,
        'log_messages': [],
        'file_statuses': [],
        'search_results': [],
        'last_stats': None,
        'last_completed_stats': None,
        'process_start_time': None,
        'process_end_time': None,
        'search_progress': 0,
        'process_progress': 0,
        'process_directory': '',
        'process_total_files': 0,
    }
    # Guards check-and-set of the processing/searching flags and shared lists
    state_lock = threading.Lock()
    
    # -----------------------------------------------------------------------
    # Custom SocketIO log handler
    # -----------------------------------------------------------------------
    class SocketIOLogHandler(logging.Handler):
        """Forwards log records to connected WebSocket clients."""
        def emit(self, record):
            msg = self.format(record)
            with state_lock:
                state['log_messages'].append(msg)
            try:
                socketio.emit('log_message', {'message': msg})
            except Exception:
                pass
    
    # -----------------------------------------------------------------------
    # HTTP Routes
    # -----------------------------------------------------------------------
    
    @app.route('/')
    def index():
        """Main page – PDF processing."""
        return render_template('index.html', version=get_version())
    
    @app.route('/guide')
    def guide_page():
        """Usage guide page."""
        return render_template('guide.html', version=get_version())
    
    @app.route('/search')
    def search_page():
        """Keyword search page."""
        # Pass existing search results to the template
        existing_results = state.get('search_results', [])
        return render_template('search.html', version=get_version(), 
                               existing_results=existing_results,
                               result_count=len(existing_results))
    
    @app.route('/api/get_search_results')
    def get_search_results():
        """Return current search results."""
        results = state.get('search_results', [])
        return jsonify({
            'results': results,
            'count': len(results),
            'searching': state.get('searching', False)
        })
    
    @app.route('/api/status')
    def get_global_status():
        """Return global status of all active processes."""
        import time
        return jsonify({
            'processing': state.get('processing', False),
            'searching': state.get('searching', False),
            'search_results_count': len(state.get('search_results', [])),
            'process_start_time': state.get('process_start_time'),
            'search_progress': state.get('search_progress', 0),
            'process_progress': state.get('process_progress', 0),
        })
    
    @app.route('/api/process_status')
    def get_process_status():
        """Return current processing state including file statuses for page reload persistence."""
        return jsonify({
            'processing': state.get('processing', False),
            'file_statuses': state.get('file_statuses', []),
            'process_progress': state.get('process_progress', 0),
            'process_directory': state.get('process_directory', ''),
            'total_files': state.get('process_total_files', 0),
            'last_completed_stats': state.get('last_completed_stats'),
        })
    
    @app.route('/api/open_folder', methods=['POST'])
    def open_folder():
        """Open a folder in the system file explorer."""
        data = request.get_json(silent=True)
        data = data if isinstance(data, dict) else {}
        folder_path = data.get('path', '')
        
        if not folder_path or not isinstance(folder_path, str):
            return jsonify({'success': False, 'message': 'No path provided.'}), 400
        
        p = Path(folder_path)
        if not p.exists() or not p.is_dir():
            return jsonify({'success': False, 'message': 'Directory not found.'}), 404
        
        try:
            import subprocess
            import platform
            system = platform.system()
            if system == 'Windows':
                os.startfile(str(p))
            elif system == 'Darwin':
                subprocess.Popen(['open', str(p)])
            else:
                subprocess.Popen(['xdg-open', str(p)])
            return jsonify({'success': True})
        except Exception as e:
            return jsonify({'success': False, 'message': str(e)}), 500
    
    @app.route('/api/native_browse', methods=['POST'])
    def native_browse():
        """Open native OS folder picker dialog - cross-platform."""
        if not request.is_json:
            # Blocks cross-site form / no-cors POSTs from opening OS dialogs
            return jsonify({'success': False, 'message': 'JSON request required'}), 415
        import platform as _platform
        import subprocess
        import shutil
        
        result = {'path': '', 'error': '', 'cancelled': False, 'needs_fallback': False}
        system = _platform.system()
        
        def run_dialog(cmd):
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            res = interpret_dialog_result(system, proc.returncode, proc.stdout, proc.stderr)
            if res['needs_fallback']:
                logging.warning(f"Folder dialog failed (exit {proc.returncode}): {(proc.stderr or '').strip()}")
            result.update(res)
        
        try:
            if system == 'Darwin':  # macOS
                # Run inside System Events so the dialog is brought to the front
                run_dialog([
                    'osascript',
                    '-e', 'tell application "System Events"',
                    '-e', 'activate',
                    '-e', 'set chosenFolder to choose folder with prompt "Select PDF Directory"',
                    '-e', 'POSIX path of chosenFolder',
                    '-e', 'end tell',
                ])
                    
            elif system == 'Linux':
                if not (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
                    result['error'] = 'No graphical display available'
                    result['needs_fallback'] = True
                elif shutil.which('zenity'):
                    run_dialog(['zenity', '--file-selection', '--directory',
                                '--title=Select PDF Directory'])
                elif shutil.which('kdialog'):
                    run_dialog(['kdialog', '--getexistingdirectory', '.',
                                '--title', 'Select PDF Directory'])
                else:
                    result['error'] = 'No dialog tool found (install zenity or kdialog)'
                    result['needs_fallback'] = True  # Real error - offer fallback
                    
            else:  # Windows
                def pick_folder():
                    try:
                        import tkinter as tk
                        from tkinter import filedialog
                        root = tk.Tk()
                        root.withdraw()
                        root.wm_attributes('-topmost', 1)
                        folder = filedialog.askdirectory(title="Select PDF Directory")
                        root.destroy()
                        if folder:
                            result['path'] = folder
                        else:
                            result['cancelled'] = True
                    except Exception as e:
                        result['error'] = str(e)
                        result['needs_fallback'] = True
                
                t = threading.Thread(target=pick_folder, daemon=True)
                t.start()
                t.join(timeout=120)
                if t.is_alive():
                    result['error'] = 'Dialog timed out'
                    result['needs_fallback'] = True
                
        except subprocess.TimeoutExpired:
            result['error'] = 'Dialog timed out'
            result['needs_fallback'] = True
        except Exception as e:
            logging.error(f"Native browse error: {e}")
            result['error'] = str(e)
            result['needs_fallback'] = True
        
        if result['path']:
            return jsonify({'success': True, 'path': result['path']})
        
        # User cancelled - no fallback, just close
        if result['cancelled']:
            return jsonify({'success': False, 'cancelled': True})
        
        # Real error - offer fallback to manual browser
        return jsonify({
            'success': False, 
            'message': result['error'] or 'No folder selected',
            'fallback': result['needs_fallback']
        })

    @app.route('/api/quick_paths')
    def quick_paths():
        """Return common quick-access directory paths for the file browser modal."""
        import platform as _platform
        home = Path.home()
        paths = [
            {'name': 'Desktop', 'icon': 'desktop', 'path': str(home / 'Desktop')},
            {'name': 'Documents', 'icon': 'folder', 'path': str(home / 'Documents')},
            {'name': 'Downloads', 'icon': 'download', 'path': str(home / 'Downloads')},
        ]
        if _platform.system() == 'Windows':
            import string
            for letter in string.ascii_uppercase:
                drive = f"{letter}:\\"
                if Path(drive).exists():
                    paths.append({'name': f'Drive ({letter}:)', 'icon': 'drive', 'path': drive})
        return jsonify(paths)

    @app.route('/statistics')
    def statistics_page():
        """Statistics page."""
        stats = state.get('last_stats')
        return render_template('statistics.html', version=get_version(), stats=stats)
    
    @app.route('/settings')
    def settings_page():
        """API settings page."""
        config = load_api_config()
        return render_template('settings.html', version=get_version(), config=config)
    
    @app.route('/settings/save', methods=['POST'])
    def save_settings():
        """Save API settings to config/settings.local.json (never api_keys.json)."""
        try:
            if not request.is_json:
                return jsonify({'success': False, 'message': 'Content-Type must be application/json.'}), 415
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                return jsonify({'success': False, 'message': 'Invalid settings payload.'}), 400
            config_dir = Path(app.config['APP_ROOT']) / 'config'
            current = load_api_config(config_dir)
            # A section that is an object today must stay an object
            bad = sorted(k for k, v in data.items()
                         if isinstance(current.get(k), dict) and not isinstance(v, dict))
            if bad:
                return jsonify({'success': False,
                                'message': f"Section(s) must be objects: {', '.join(bad)}."}), 400
            merged = deep_merge(current, data)
            config_dir.mkdir(parents=True, exist_ok=True)
            target = config_dir / 'settings.local.json'
            fd, tmp_name = tempfile.mkstemp(dir=str(config_dir), prefix='.settings-', suffix='.tmp')
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    json.dump(merged, f, indent=4, ensure_ascii=False)
                # mkstemp creates the file as 0600; keep it that way because the
                # file can hold an API key.
                for attempt in range(5):
                    try:
                        os.replace(tmp_name, target)
                        break
                    except PermissionError:
                        if attempt == 4:
                            raise
                        time.sleep(0.1)
            except Exception:
                if os.path.exists(tmp_name):
                    os.remove(tmp_name)
                raise
            return jsonify({'success': True, 'message': 'Settings saved successfully.'})
        except Exception as e:
            return jsonify({'success': False, 'message': str(e)}), 500
    
    @app.route('/api/browse', methods=['POST'])
    def browse_directory():
        """Return sub-directories of a given path for the directory browser."""
        data = request.get_json() or {}
        path_str = data.get('path', '')
        
        if not path_str:
            # Default to the application root directory
            path_str = app.config.get('BROWSE_ROOT') or app.config['APP_ROOT']
        
        p = Path(path_str)
        if not p.exists() or not p.is_dir():
            return jsonify({'dirs': [], 'current': path_str, 'error': 'Directory not found'}), 404
        
        try:
            dirs = sorted([
                str(d) for d in p.iterdir()
                if d.is_dir() and not d.name.startswith('.')
            ])
        except PermissionError:
            dirs = []
        
        parent = str(p.parent) if str(p.parent) != str(p) else ''
        return jsonify({'dirs': dirs, 'current': str(p), 'parent': parent})
    
    @app.route('/api/validate_dir', methods=['POST'])
    def validate_directory():
        """Check if a directory exists and contains PDF files.

        mode='search' counts PDFs recursively (as the keyword search does);
        any other mode counts only top-level PDFs (as processing does).
        """
        data = request.get_json(silent=True) or {}
        path_str = data.get('path', '')
        mode = data.get('mode', 'process')
        if not isinstance(path_str, str) or not path_str.strip():
            return jsonify({'valid': False, 'message': 'Directory does not exist.'})
        p = Path(path_str)
        
        if not p.exists() or not p.is_dir():
            return jsonify({'valid': False, 'message': 'Directory does not exist.'})
        
        if mode == 'search':
            pdf_count = len(find_pdfs_recursive(p))
        else:
            pdf_count = len(find_pdfs_toplevel(p))
        return jsonify({
            'valid': True,
            'pdf_count': pdf_count,
            'message': f'{pdf_count} PDF files found.' if pdf_count else 'No PDF files found in this directory.'
        })
    
    @app.route('/api/clear_search_results', methods=['POST'])
    def clear_search_results():
        """Clear the server-side search results (so they do not return on reload)."""
        if not request.is_json:
            return jsonify({'success': False, 'message': 'JSON request required'}), 415
        with state_lock:
            if state['searching']:
                return jsonify({'success': False, 'message': 'A search is running.'}), 409
            state['search_results'] = []
            state['search_progress'] = 0
        return jsonify({'success': True})
    
    @app.route('/api/gemini/models', methods=['POST'])
    def gemini_models():
        """List Gemini models usable with generateContent (contract C4)."""
        if not request.is_json:
            return jsonify({'success': False, 'models': [], 'default': None, 'saved': '',
                            'error': 'JSON request required', 'error_type': 'other'}), 415
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            data = {}
        gem_cfg = (load_api_config().get('gemini') or {})
        saved = gem_cfg.get('model') if isinstance(gem_cfg.get('model'), str) else ''
        api_key = data.get('api_key')
        if not isinstance(api_key, str) or not api_key.strip():
            api_key = gem_cfg.get('api_key') or ''
        api_key = api_key.strip() if isinstance(api_key, str) else ''
        include_all = data.get('include_all') is True
        
        def fail(msg, error_type):
            return jsonify({'success': False, 'models': [], 'default': None,
                            'saved': saved, 'error': msg, 'error_type': error_type})
        
        if is_placeholder_key(api_key):
            return fail('Please enter a valid Gemini API key.', 'auth')
        try:
            models = list_gemini_models(api_key, include_all=include_all, timeout=10)
        except GeminiAuthError as e:
            return fail(str(e) or 'The Gemini API key was rejected.', 'auth')
        except GeminiQuotaError as e:
            return fail(str(e) or 'Gemini quota exceeded or service busy.', 'quota')
        except GeminiNetworkError as e:
            return fail(str(e) or 'Could not reach the Gemini API.', 'network')
        except GeminiError as e:
            return fail(str(e) or 'Could not list Gemini models.', 'other')
        except Exception as e:  # never leak a traceback to the UI
            logging.error(f'Gemini model listing failed: {e}')
            return fail('Could not list Gemini models.', 'other')
        
        try:
            default = choose_default_model(models)
        except Exception:
            default = None
        return jsonify({'success': True, 'models': models, 'default': default, 'saved': saved})
    
    @app.route('/api/download_search_results', methods=['POST'])
    def download_search_results():
        """Export search results as Excel or Word file."""
        data = request.get_json(silent=True)
        data = data if isinstance(data, dict) else {}
        fmt = data.get('format', 'xlsx')
        filename = data.get('filename', 'search_results')
        if not isinstance(filename, str) or not filename.strip():
            filename = 'search_results'
        filename = re.sub(r'[<>:"/\\|?*]', '_', filename)
        results = state.get('search_results', [])
        
        if not results:
            return jsonify({'error': 'No results to export'}), 400
        
        export_dir = Path(app.config['APP_ROOT']) / 'exports'
        export_dir.mkdir(parents=True, exist_ok=True)
        
        if fmt == 'xlsx':
            import pandas as pd
            safe_rows = [[excel_safe(c) for c in row] for row in results]
            df = pd.DataFrame(safe_rows, columns=[
                'DOI', 'PDF Name', 'Page', 'Keyword',
                'Previous Sentence', 'Matched Sentence', 'Next Sentence'
            ])
            out_path = export_dir / f'{filename}.xlsx'
            df.to_excel(str(out_path), index=False)
            return send_file(str(out_path), as_attachment=True, download_name=f'{filename}.xlsx')
        
        elif fmt == 'docx':
            from docx import Document
            from docx.shared import RGBColor
            from docx.enum.text import WD_COLOR_INDEX
            import re as regex
            
            doc = Document()
            doc.add_heading(f'Search Results', 0)
            
            for row in results:
                doi, fname, page, kw, prev_s, match_s, next_s = row
                if doi:
                    p = doc.add_paragraph()
                    p.add_run(f'DOI: {doi}').bold = True
                h = doc.add_heading(level=1)
                h.add_run(f'File: {fname}')
                pp = doc.add_paragraph()
                pp.add_run('Page: ').bold = True
                pp.add_run(str(page))
                
                # Build context paragraph
                ctx = doc.add_paragraph()
                
                # Add previous sentence (normal)
                if prev_s:
                    ctx.add_run(prev_s + ' ')
                
                # Add matched sentence with yellow highlight
                # Find keyword within matched sentence and make it bold
                if kw and match_s:
                    pattern = regex.compile(regex.escape(kw), regex.IGNORECASE)
                    last_end = 0
                    for match in pattern.finditer(match_s):
                        # Add text before keyword (yellow, not bold)
                        if match.start() > last_end:
                            run_before = ctx.add_run(match_s[last_end:match.start()])
                            run_before.font.highlight_color = WD_COLOR_INDEX.YELLOW
                        # Add keyword (yellow + bold)
                        keyword_run = ctx.add_run(match.group())
                        keyword_run.bold = True
                        keyword_run.font.highlight_color = WD_COLOR_INDEX.YELLOW
                        last_end = match.end()
                    # Add remaining text of matched sentence (yellow, not bold)
                    if last_end < len(match_s):
                        run_after = ctx.add_run(match_s[last_end:])
                        run_after.font.highlight_color = WD_COLOR_INDEX.YELLOW
                elif match_s:
                    # No keyword, just highlight whole sentence
                    run_match = ctx.add_run(match_s)
                    run_match.font.highlight_color = WD_COLOR_INDEX.YELLOW
                
                # Add next sentence (normal)
                if next_s:
                    ctx.add_run(' ' + next_s)
                
                doc.add_paragraph('-' * 60)
            
            out_path = export_dir / f'{filename}.docx'
            doc.save(str(out_path))
            return send_file(str(out_path), as_attachment=True, download_name=f'{filename}.docx')
        
        return jsonify({'error': 'Invalid format'}), 400
    
    # -----------------------------------------------------------------------
    # WebSocket events – PDF Processing
    # -----------------------------------------------------------------------
    
    def _start_error(message: str):
        """Report a start failure in the log AND as a processing_error event."""
        emit('log_message', {'message': message})
        emit('processing_error', {'message': message})
    
    @socketio.on('start_processing')
    def handle_start_processing(data):
        """Start PDF processing in a background thread."""
        data = data if isinstance(data, dict) else {}
        with state_lock:
            already = state['processing']
        if already:
            emit('log_message', {'message': 'Processing is already running.'})
            return
        
        directory = data.get('directory', '')
        if not directory:
            _start_error('Please select a directory.')
            return
        
        dir_path = Path(directory)
        if not dir_path.exists() or not dir_path.is_dir():
            _start_error(f'Directory not found: {directory}')
            return
        
        pdf_files = find_pdfs_toplevel(dir_path)
        if not pdf_files:
            _start_error(f'No PDF files found in {directory}')
            return
        
        # Atomic check-and-set of the processing flag, then reset state
        with state_lock:
            if state['processing']:
                emit('log_message', {'message': 'Processing is already running.'})
                return
            state['processing'] = True
            state['stop_flag'] = False
            state['log_messages'] = []
            state['file_statuses'] = []
            state['process_start_time'] = time.time()
            state['process_end_time'] = None
            state['last_completed_stats'] = None
            state['process_directory'] = str(dir_path)
            state['process_total_files'] = len(pdf_files)
            state['process_progress'] = 0
        
        # Parse options
        options = {
            'use_ocr': data.get('use_ocr', False),
            'create_references': data.get('create_references', False),
            'create_backups': data.get('create_backups', True),
            'move_problematic': data.get('move_problematic', True),
            'unnamed_dir': data.get('unnamed_dir', ''),
            'separate_ai_folder': data.get('separate_ai_folder', False),
            'categorize_options': {
                'by_journal': data.get('by_journal', False),
                'by_author': data.get('by_author', False),
                'by_year': data.get('by_year', False),
                'by_subject': data.get('by_subject', False),
            }
        }
        
        def run_processing():
            logger = logging.getLogger(f'litorganizer.web_worker_{id(threading.current_thread())}')
            logger.setLevel(logging.DEBUG)
            handler = SocketIOLogHandler()
            handler.setFormatter(logging.Formatter('%(message)s'))
            logger.addHandler(handler)
            
            try:
                unnamed_dir = options['unnamed_dir'] or None
                # Load API config once; it is passed to the processor
                api_config = load_api_config()
                
                # Fresh Gemini session state (disabled flag, fallback model) per run
                if gemini_client is not None and hasattr(gemini_client, 'reset_session'):
                    gemini_client.reset_session()
                
                processor = PDFProcessor(
                    directory=dir_path,
                    use_ocr=options['use_ocr'],
                    create_references=options['create_references'],
                    create_backups=options['create_backups'],
                    move_problematic=options['move_problematic'],
                    problematic_dir=unnamed_dir,
                    auto_analyze=False,
                    categorize_options=options['categorize_options'],
                    max_workers=4,
                    logger=logger,
                    api_config=api_config,
                    separate_ai_folder=options['separate_ai_folder'],
                )
                
                # Set event callback for Gemini AI status updates
                def gemini_event_callback(event_name, data):
                    try:
                        socketio.emit(event_name, data)
                    except Exception:
                        pass
                
                processor.event_callback = gemini_event_callback
                
                total_files = len(pdf_files)
                current_file = [0]
                
                # Contract C3: the processor polls should_stop(). Only when the
                # attribute does not exist do we fall back to a wrapper that
                # skips files once stop was requested.
                supports_stop = hasattr(processor, 'should_stop')
                processor.should_stop = lambda: state['stop_flag']
                
                original_process_file = processor.process_file
                
                def custom_process_file(file_path):
                    was_stopped = state['stop_flag']
                    if was_stopped and not supports_stop:
                        return False
                    result = original_process_file(file_path)
                    if was_stopped:
                        # Skipped because of Stop: not a failure, no status row
                        return result
                    
                    with state_lock:
                        current_file[0] += 1
                        pct = int((current_file[0] / total_files) * 100)
                        # A file that was not renamed but is still in the input
                        # folder was skipped (stop, backup/move failure, network).
                        status = {
                            'filename': file_path.name,
                            'success': bool(result),
                            'skipped': (not result) and file_path.exists(),
                        }
                        state['file_statuses'].append(status)
                        state['process_progress'] = pct
                    
                    socketio.emit('file_processed', status)
                    socketio.emit('progress_update', {'percentage': pct})
                    return result
                
                processor.process_file = custom_process_file
                ran = processor.process_files()
                if ran is False and not getattr(processor, 'processed_count', 0):
                    # Nothing to process: do not overwrite earlier stats with zeros
                    raise RuntimeError('No PDF files were found to process in the selected folder.')
                
                state['process_end_time'] = time.time()
                outcomes = dict(getattr(processor, 'outcome_counts', {}) or {})
                skipped = int(getattr(processor, 'skipped_count', 0) or 0)
                
                # Build statistics
                stats = _build_stats(
                    processor, state['process_start_time'], state['process_end_time'],
                    options['categorize_options'], state['log_messages']
                )
                state['last_stats'] = stats
                
                # Store completed stats for page reload persistence
                completed_data = {
                    'processed': processor.processed_count,
                    'renamed': processor.renamed_count,
                    'problematic': processor.problematic_count,
                    'skipped': skipped,
                    'outcomes': outcomes,
                    'stats': stats,
                    'directory': state.get('process_directory', ''),
                }
                state['last_completed_stats'] = completed_data
                
                summary = gemini_run_summary(gemini_client)
                if summary:
                    socketio.emit('log_message', {'message': summary})
                
                socketio.emit('processing_complete', completed_data)
            except Exception as e:
                logger.error(traceback.format_exc())
                socketio.emit('log_message', {'message': f'Error: {str(e)}'})
                socketio.emit('processing_error', build_processing_error_payload(e))
            finally:
                with state_lock:
                    state['processing'] = False
                logger.removeHandler(handler)
        
        t = threading.Thread(target=run_processing, daemon=True)
        state['worker_thread'] = t
        
        socketio.emit('log_message', {'message': f'Found {len(pdf_files)} PDF files. Starting processing...'})
        socketio.emit('processing_started', {'total': len(pdf_files)})
        try:
            t.start()
        except Exception as e:
            with state_lock:
                state['processing'] = False
            socketio.emit('processing_error', build_processing_error_payload(e))
    
    @socketio.on('stop_processing')
    def handle_stop_processing():
        """Signal the processing thread to stop."""
        state['stop_flag'] = True
        socketio.emit('log_message', {'message': 'Stopping processing...'})
    
    # -----------------------------------------------------------------------
    # WebSocket events – Keyword Search
    # -----------------------------------------------------------------------
    
    def _search_start_error(message: str):
        emit('log_message', {'message': message})
        emit('search_error', {'message': message})
    
    @socketio.on('start_search')
    def handle_start_search(data):
        """Start keyword search in a background thread."""
        data = data if isinstance(data, dict) else {}
        with state_lock:
            already = state['searching']
        if already:
            emit('log_message', {'message': 'Search is already running.'})
            return
        
        directory = data.get('directory', '')
        keyword = (data.get('keyword', '') or '').strip()
        
        if not directory:
            _search_start_error('Please select a directory.')
            return
        if not keyword:
            _search_start_error('Please enter a keyword.')
            return
        
        dir_path = Path(directory)
        if not dir_path.exists() or not dir_path.is_dir():
            _search_start_error(f'Directory not found: {directory}')
            return
        
        exact_match = data.get('exact_match', False)
        case_sensitive = data.get('case_sensitive', False)
        use_regex = data.get('use_regex', False)
        
        if use_regex:
            try:
                re.compile(keyword)
            except re.error:
                _search_start_error('Invalid regular expression.')
                return
        
        with state_lock:
            if state['searching']:
                emit('log_message', {'message': 'Search is already running.'})
                return
            state['searching'] = True
            state['search_stop_flag'] = False
            state['search_results'] = []
            state['search_progress'] = 0
        
        def run_search():
            logger = logging.getLogger(f'litorganizer.web_search_{id(threading.current_thread())}')
            logger.setLevel(logging.DEBUG)
            handler = SocketIOLogHandler()
            handler.setFormatter(logging.Formatter('%(message)s'))
            logger.addHandler(handler)
            
            counters = {'found': 0, 'processed': 0}
            results_lock = threading.Lock()
            fitz_lock = PYMUPDF_LOCK  # PyMuPDF is not thread-safe; shared with PDF processing
            
            try:
                import pymupdf  # PyMuPDF (inside try so a failed import resets the flag)
                
                pdf_files = find_pdfs_recursive(dir_path)
                total = len(pdf_files)
                
                if total == 0:
                    socketio.emit('log_message', {'message': f'No PDF files found in {directory}'})
                    socketio.emit('search_complete', {'processed': 0, 'found': 0})
                    return
                
                socketio.emit('log_message', {'message': f'Found {total} PDF files. Starting search...'})
                socketio.emit('search_started', {'total': total})
                
                # Prepare pattern
                keyword_pattern = build_search_pattern(keyword, use_regex, exact_match)
                flags = 0 if case_sensitive else re.IGNORECASE
                
                def process_pdf(file_path):
                    if state['search_stop_flag']:
                        return
                    
                    fname = file_path.name
                    
                    try:
                        # Extract DOI
                        doi = None
                        try:
                            doi = extract_doi(file_path, False)
                            if doi:
                                doi_start = doi.find('10.')
                                if doi_start >= 0:
                                    doi = doi[doi_start:]
                        except Exception:
                            pass
                        
                        # Extract text (PyMuPDF access is serialized)
                        with fitz_lock:
                            with pymupdf.open(str(file_path)) as doc:
                                text_list = [page.get_text('text') for page in doc]
                        
                        for page_num, text in enumerate(text_list, start=1):
                            if state['search_stop_flag']:
                                return
                            if not text:
                                continue
                            text = clean_search_text(text)
                            sentences = split_sentences(text)
                            
                            for i, sentence in enumerate(sentences):
                                if state['search_stop_flag']:
                                    return
                                try:
                                    if search_sentence(keyword_pattern, sentence, flags, use_regex):
                                        prev_s = strip_soft_hyphens(' '.join(sentences[max(i-1, 0):i]) if i > 0 else '')
                                        next_s = strip_soft_hyphens(' '.join(sentences[i+1:min(i+2, len(sentences))]) if i+1 < len(sentences) else '')
                                        sentence = strip_soft_hyphens(sentence)
                                        
                                        result_row = [doi or '', fname, page_num, keyword, prev_s, sentence, next_s]
                                        with results_lock:
                                            state['search_results'].append(result_row)
                                            counters['found'] += 1
                                        
                                        socketio.emit('search_result', {
                                            'doi': doi or '',
                                            'filename': fname,
                                            'page': page_num,
                                            'keyword': keyword,
                                            'prev_sentence': prev_s,
                                            'matched_sentence': sentence,
                                            'next_sentence': next_s,
                                        })
                                except Exception:
                                    continue
                        
                        socketio.emit('search_file_processed', {'filename': fname, 'success': True})
                    except Exception as e:
                        socketio.emit('search_file_processed', {'filename': fname, 'success': False})
                        logger.error(f'Error processing {fname}: {e}')
                    finally:
                        with results_lock:
                            counters['processed'] += 1
                            pct = int(100 * counters['processed'] / total)
                            state['search_progress'] = pct
                        socketio.emit('search_progress', {'percentage': pct})
                
                max_workers = min(os.cpu_count() or 4, 4)
                with ThreadPoolExecutor(max_workers=max_workers) as executor:
                    futures = [executor.submit(process_pdf, f) for f in pdf_files]
                    for future in as_completed(futures):
                        if state['search_stop_flag']:
                            executor.shutdown(wait=False, cancel_futures=True)
                            break
                
                gc.collect()
                
                found_matches = counters['found']
                processed_files = counters['processed']
                if found_matches > 0:
                    socketio.emit('log_message', {'message': f'Search completed. Found {found_matches} matches in {processed_files} files.'})
                else:
                    socketio.emit('log_message', {'message': f'Search completed. No matches found in {processed_files} files.'})
                
                socketio.emit('search_complete', {'processed': processed_files, 'found': found_matches})
                
            except Exception as e:
                logger.error(traceback.format_exc())
                socketio.emit('log_message', {'message': f'Search error: {str(e)}'})
                socketio.emit('search_error', {'message': f'Search failed: {str(e)}'})
            finally:
                with state_lock:
                    state['searching'] = False
                logger.removeHandler(handler)
        
        t = threading.Thread(target=run_search, daemon=True)
        state['search_thread'] = t
        try:
            t.start()
        except Exception as e:
            with state_lock:
                state['searching'] = False
            socketio.emit('search_error', {'message': f'Search failed: {str(e)}'})
    
    @socketio.on('stop_search')
    def handle_stop_search():
        """Signal the search thread to stop."""
        state['search_stop_flag'] = True
        socketio.emit('log_message', {'message': 'Stopping search...'})
    
    # -----------------------------------------------------------------------
    # Statistics helper
    # -----------------------------------------------------------------------
    
    def _build_stats(processor, start_time, end_time, categorize_options, log_messages):
        """Build a statistics dictionary from processing results."""
        processed = processor.processed_count
        renamed = processor.renamed_count
        problematic = processor.problematic_count
        skipped_files = int(getattr(processor, 'skipped_count', 0) or 0)
        attempted_files = processed - skipped_files
        success_rate = round((renamed / attempted_files) * 100, 1) if attempted_files > 0 else 0
        
        total_time = round(end_time - start_time, 2) if start_time and end_time else 0
        time_per_file = round(total_time / processed, 2) if processed > 0 else 0
        speed = round(processed / total_time, 2) if total_time > 0 else 0
        estimated_memory = round(processed * 0.5, 1)
        manual_time = processed * 30
        time_saved = round((manual_time - total_time) / 60, 1) if total_time > 0 else 0
        
        # Real counters from the processor outcomes (contract C3); no derived guesses
        outcomes = dict(getattr(processor, 'outcome_counts', {}) or {})
        skipped = int(getattr(processor, 'skipped_count', 0) or 0)
        attempted = processed - skipped
        doi_rename_rate = None
        fallback_rename_rate = None
        if outcomes and attempted > 0:
            doi_rename_rate = round(outcomes.get('renamed_doi', 0) / attempted * 100, 1)
            fallback_rename_rate = round(
                (outcomes.get('renamed_fallback_api', 0) + outcomes.get('renamed_fallback_ai', 0))
                / attempted * 100, 1)
        
        cat_enabled = sum([
            categorize_options.get('by_journal', False),
            categorize_options.get('by_author', False),
            categorize_options.get('by_year', False),
            categorize_options.get('by_subject', False),
        ])
        categorization_quality = round(100 * (cat_enabled / 4), 1) if cat_enabled > 0 else 0
        
        # API source analysis
        log_text = '\n'.join(log_messages)
        api_sources = {}
        api_matches = re.findall(r'Sufficient metadata found for .*? via (\w+)', log_text)
        for api in api_matches:
            api_sources[api] = api_sources.get(api, 0) + 1
        
        # Error breakdown from real outcome counters (not from log text)
        errors = build_error_breakdown(outcomes)
        
        # Category stats
        category_counts = processor.category_counts
        categorized_file_count = processor.categorized_file_count
        
        return {
            'processed': processed,
            'renamed': renamed,
            'problematic': problematic,
            'success_rate': success_rate,
            'total_time': total_time,
            'time_per_file': time_per_file,
            'speed': speed,
            'estimated_memory': estimated_memory,
            'time_saved': time_saved,
            'skipped': skipped,
            'outcomes': outcomes,
            'doi_rename_rate': doi_rename_rate,
            'fallback_rename_rate': fallback_rename_rate,
            'categorization_quality': categorization_quality,
            'api_sources': api_sources,
            'errors': errors,
            'category_counts': category_counts,
            'categorized_file_count': categorized_file_count,
            'categorize_options': categorize_options,
        }
    
    return app, socketio


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

DEFAULT_PORT = 6062


def find_port_listeners(port: int, timeout: float = 0.1) -> list:
    """
    Return the loopback addresses ('127.0.0.1', '::1') where something already
    accepts TCP connections on the port. Connection failures count as free and an
    unavailable IPv6 is ignored. Both addresses are probed in parallel so a free
    port costs at most one short timeout (Windows does not refuse closed loopback
    ports immediately).
    """
    busy = []

    def probe(family, addr):
        try:
            sock = socket.socket(family, socket.SOCK_STREAM)
        except OSError:
            return  # address family not available
        try:
            sock.settimeout(timeout)
            if sock.connect_ex((addr, port)) == 0:
                busy.append(addr)
        except OSError:
            pass
        finally:
            sock.close()

    threads = [threading.Thread(target=probe, args=(f, a), daemon=True)
               for f, a in ((socket.AF_INET, '127.0.0.1'), (socket.AF_INET6, '::1'))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout + 1.0)
    return sorted(busy, key=lambda a: a != '127.0.0.1')


def port_warning(port: int, busy: list) -> str:
    """Warning text for find_port_listeners() results ('' when the port is free)."""
    if not busy:
        return ''
    return (f'Another program already accepts connections on port {port} ({", ".join(busy)}). '
            f'LitOrganizer may fail to start, or "localhost" may open that program instead '
            f'(on macOS, port 5000 is used by AirPlay). '
            f'Use http://127.0.0.1:{port} or choose another port with: --port <other>')


def launch_web(logger: Optional[logging.Logger] = None, port: int = DEFAULT_PORT):
    """
    Launch the web-based interface.
    
    Starts a Flask-SocketIO server on localhost and opens the default browser.
    
    Args:
        logger: Optional logger instance
        port: Port number (default 6062)
    """
    app_root = app_home()
    if is_source_checkout():
        # Source checkout: relative paths resolve against the repository root
        os.chdir(PACKAGE_PARENT)
    
    # Setup logging
    log_dir = logs_dir()
    
    current_time = datetime.now().strftime('%Y%m%d_%H%M%S')
    log_file = log_dir / f'web_{current_time}.log'
    
    if logger is None:
        logger = logging.getLogger('litorganizer')
    
    logger.setLevel(logging.DEBUG)
    
    file_handler = logging.FileHandler(log_file, 'w', 'utf-8')
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s'))
    logger.addHandler(file_handler)
    
    logger.info('Starting LitOrganizer web interface')
    logger.info(f'Log file: {log_file}')
    
    app, socketio = create_app()
    
    warning = port_warning(port, find_port_listeners(port))
    if warning:
        logger.warning(warning)
        print(f'\n  WARNING: {warning}')
    
    host = os.environ.get('LITORGANIZER_HOST', '127.0.0.1')
    # The server listens on IPv4 by default. 'localhost' may resolve to ::1 first,
    # which nothing listens on, so open and print the IPv4 address instead.
    url_host = '127.0.0.1' if host in ('127.0.0.1', '0.0.0.0', '') else host
    if ':' in url_host and not url_host.startswith('['):
        url_host = f'[{url_host}]'
    app_url = f'http://{url_host}:{port}'

    # Open browser after a short delay
    def open_browser():
        import time as _time
        _time.sleep(1.5)
        webbrowser.open(app_url)
    
    no_browser = (os.path.exists('/.dockerenv')
                  or os.environ.get('LITORGANIZER_NO_BROWSER', '').strip().lower() in ('1', 'true'))
    if not no_browser:
        threading.Thread(target=open_browser, daemon=True).start()
    
    print(f'\n  LitOrganizer Web Interface')
    print(f'  Running at: {app_url}')
    print(f'  Press Ctrl+C to stop\n')
    
    socketio.run(app, host=host, port=port, debug=False, allow_unsafe_werkzeug=True)
