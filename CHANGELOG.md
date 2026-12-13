# Changelog

## v2.1.3

### Fixed
- PyMuPDF is imported as `pymupdf` instead of the old `fitz` name. PyMuPDF 2.x prints a deprecation warning for `fitz` and will remove that name; LitOrganizer now works without the warning on PyMuPDF 1.25 and 2.x.

## v2.1.2

Fix for misread DOIs that named files after the wrong record.

### Fixed
- **Misread DOI named a file after the wrong record.** When two lines of a PDF footer sit very close together (for example "DOI 10.1108/IMDS-..." and "p-ISSN: ..."), pdfplumber can mix their letters and cut the DOI short (`10.1108/im`). That DOI belongs to the journal itself, so the file was named "(Unknown, 2023) - Industrial Management". The DOI is now also read with PyMuPDF, which keeps the lines apart:
  - when one reading is the start of the other, the longer one is used;
  - when pdfplumber's DOI is not in PyMuPDF's text at all, PyMuPDF's is used;
  - an extension made only of letters is ignored, since PyMuPDF can glue the next word to a DOI.
- Crossref records of a whole journal, volume, issue or series, and OpenAlex `paratext` records without authors, are no longer accepted as an article's metadata.
- Before a file is renamed by its DOI, the metadata must match the PDF: the title (at least 70% of its significant words, tolerating spelling variants and missing ligature text) or the family name of one of the first three authors must appear in the first three pages. If neither does, the DOI is not used: the file goes to the content-based fallback and then to Unnamed Article (`DOI Title Mismatch` in the statistics). The check is skipped when it cannot judge: scans and other PDFs with little text (download stamps such as "Downloaded from ..." do not count), text mostly in another script than the title, and titles with fewer than three significant words. Through the authors, papers whose registry title is a translation of the printed one are still accepted.

## v2.1.1

Fixes from a macOS test of 2.1.0.

### Changed
- **Default port is now 6062** (was 5000). On macOS, AirPlay listens on port 5000, so `http://localhost:5000` opened AirPlay instead of LitOrganizer. Use `--port <n>` to choose another port. The Docker image still listens on 5000 inside the container.
- At startup LitOrganizer warns when another program already accepts connections on its port.
- README addresses use `127.0.0.1` instead of `localhost`, and recommend installing with `pipx` or in a virtual environment to avoid dependency conflicts (for example Pillow versions required by other packages).

### Fixed
- `start_litorganizer.sh`, `Start LitOrganizer.command` and `start_litorganizer.bat` now pass their arguments on (e.g. `--port 6070`).
- "Use OCR" no longer fails silently. When the OCR packages, the Tesseract program, Tesseract's English language data or Poppler are missing, one warning appears in the web log and the command-line output when processing starts.
- Search finds words hyphenated at a line break: "relationship" matches "relation-" + "ship" on the next line, and "para-social" or "parasocial" matches "Para-" + "Social". Such words are shown joined in the results.
- The statistics page shows the category breakdown ("Journal 6 · Year 6") instead of a raw Python dictionary.

## v2.1.0

### Packaging
- **PyPI package.** `pip install litorganizer` installs the app; run `litorganizer` (web UI) or `litorganizer --cli -d <folder>`. `python -m litorganizer` works too. OCR packages are an optional extra: `pip install "litorganizer[ocr]"`.
- **Package rename: `modules` -> `litorganizer`.** Anyone importing the code must change `from modules.x import y` to `from litorganizer.x import y`. The command line entry point moved to `litorganizer/cli.py`; the root `litorganizer.py` stays as a thin launcher for source checkouts.
- **Per-user settings location for pip installs.** `config/` and `logs/` live in `%APPDATA%\LitOrganizer` (Windows), `~/Library/Application Support/LitOrganizer` (macOS) or `~/.config/litorganizer` (Linux). Source checkouts and Docker keep using the repository folder; `LITORGANIZER_HOME` overrides both.
- Logos and icons used by the web UI moved to `litorganizer/web/resources` (still served at `/resources/<file>`).
- Release workflow `.github/workflows/publish.yml` (Trusted Publishing) and a cross-platform test workflow.

### Behaviour changes
- **Backup failure skips the file.** If a backup cannot be written, or a move fails, the original PDF stays where it is. Nothing is moved or deleted without a safe copy.
- **Network errors keep files in place.** When every metadata source is unreachable, the PDF is left in the input folder to retry later instead of being moved to `Unnamed Article`.
- **Settings file location.** Settings saved in the web UI go to `config/settings.local.json` (untracked by git). `config/api_keys.json` is still read as a legacy fallback but is no longer written. `config/api_keys.template.json` is the shipped template.
- **Docker port default.** `docker-compose.yml` and the README publish the port on `127.0.0.1` only. Use `-p 5000:5000` for LAN access.
- **Host restriction.** Only `localhost`, `*.localhost` and IP literals are accepted as the Host header. Add other names with `LITORGANIZER_ALLOWED_HOSTS=name1,name2`.
- **Socket.IO origins.** Cross-origin Socket.IO connections are no longer allowed by default; widen with `LITORGANIZER_CORS_ORIGINS`.
- `/api/native_browse` and `/settings/save` now require a JSON request body.
- **CLI mode selection.** `-v` and `--port` alone now start the web interface; use the new `--cli` flag (or `-d`, `--no-backups`, `--use-ocr`, `--create-references`) for command-line processing. `--web` always wins.
- **Search scope.** Search now also covers the `Named Article` folder and finds `.PDF` files (case-insensitive); `backups/` is still skipped.
- **Excel export.** Cells that start with `=`, `+`, `-` or `@` get a leading `'` (visible in the cell) to prevent formula injection.
- **Statistics page.** Metrics were reworked: DOI detection rate and metadata quality are now computed from real results.
- No browser window is opened inside a container or when `LITORGANIZER_NO_BROWSER=1`.

### Fixed
- PDFs can no longer overwrite each other when processed in parallel: unique names are reserved under a lock and files are published without clobbering. Older backups are never overwritten.
- Gemini: the model is selectable (Settings > Gemini > Model); the list is fetched from Google and a recommended Flash model is used when empty. Docs no longer name a fixed model.

### Dependencies
- `requests>=2.32.4` (was 2.31.0): fixes CVE-2024-35195 and CVE-2024-47081.
- `Pillow>=10.3.0` (was 10.0.0): fixes CVE-2023-50447 and later image-parsing issues.
- New `constraints.txt` lists the exact versions tested together.
- `constraints.txt` also pins Werkzeug, python-socketio and python-engineio.
- Launchers only store the requirements hash after `pip install -r requirements.txt` succeeded, so failed upgrades are retried.
- Follow-up: Flask 3.x and a newer Docker base image (`python:3.12-slim-bookworm`) are not yet tested.

### Offline interface
- Socket.IO client 4.7.4, Tailwind 3.4.17 and the fonts are bundled in `litorganizer/web/static/vendor` (licenses included); the interface no longer loads anything from the internet. Only metadata and Gemini lookups need a connection.
- The app now opens and prints `http://127.0.0.1:<port>`; `localhost` could resolve to IPv6 where the server does not listen.

### Known follow-ups
- Output stays in the input folder; the `./processed` volume in `docker-compose.yml` is unused.

### Internal
- Single version source: `litorganizer/__init__.py` (`__version__`).
- Added a pytest suite.
