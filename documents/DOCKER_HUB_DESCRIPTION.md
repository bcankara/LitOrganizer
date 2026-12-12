# LitOrganizer v2

Automated Academic PDF Organization & Search — Powered by AI

## What's New in v2

- **Web Interface**: No more X11/GUI forwarding — access via browser at `http://localhost:5000`
- **AI Fallback**: a selectable Google Gemini model for PDFs without DOI
- **Full-text Search**: Keyword search across your entire PDF collection with context
- **Export Results**: Download search results as Excel or Word
- **More APIs**: OpenAlex, Crossref, DataCite, Europe PMC, Semantic Scholar, Scopus, Unpaywall

## Quick Start

```bash
docker run -d -p 127.0.0.1:5000:5000 -v $(pwd)/pdfs:/app/pdf bcankara/litorganizer:v2
```

Then open your browser at **http://localhost:5000**

## Docker Compose

```yaml
services:
  litorganizer:
    image: bcankara/litorganizer:v2
    ports:
      - "127.0.0.1:5000:5000"   # localhost only; use "5000:5000" for LAN access
    volumes:
      - ./pdfs:/app/pdf
      - ./processed:/app/processed
      - ./logs:/app/logs
      - ./config:/app/config
    restart: unless-stopped
```

Save as `docker-compose.yml` and run:

```bash
docker compose up -d
```

## Volumes

| Path | Description |
|------|-------------|
| `/app/pdf` | Input directory — place your PDF files here |
| `/app/processed` | Not used for output at the moment: renamed files stay in the input folder (`/app/pdf`) |
| `/app/logs` | Log files |
| `/app/config` | `settings.local.json` — persist your settings and API keys |

## API Keys (Optional)

To enable AI fallback and additional metadata sources, put a `config/settings.local.json` (a legacy `api_keys.json` is still read) in the mounted config folder:

```json
{
    "gemini": { "api_key": "YOUR_GEMINI_API_KEY", "enabled": true },
    "scopus": { "api_key": "YOUR_SCOPUS_API_KEY", "enabled": false }
}
```

Or configure keys directly from the **Settings** page in the web UI.

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `LITORGANIZER_HOST` | `0.0.0.0` | Bind address |
| `LITORGANIZER_ALLOWED_HOSTS` | (empty) | Extra host names accepted in the Host header (default: localhost and IPs only) |
| `LITORGANIZER_CORS_ORIGINS` | (empty) | Extra allowed Socket.IO origins (e.g. behind an HTTPS proxy) |
| `LITORGANIZER_NO_BROWSER` | (empty) | Set to `1` to never open a browser window (already skipped inside containers) |

## Source Code

[GitHub Repository](https://github.com/bcankara/LitOrganizer)
