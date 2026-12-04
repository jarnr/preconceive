## Preconceive Flask App

### Run locally

```bash
python3.14 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Then open `http://localhost:5000/` to receive a random Archidekt precon deck URL.

### Tests

```bash
pip install -r requirements-dev.txt
pytest
```

The tests stub out the Archidekt API, so they make no network requests.

### Configuration

| Variable | Default | Purpose |
|---|---|---|
| `PORT` | `5000` | Port for `python app.py` |
| `TRUSTED_PROXIES` | `1` | Reverse proxies in front of the app; used to find the real client IP for rate limiting. Use `0` if clients connect directly. |
| `PREFETCH_ON_START` | `1` | Load every user's decks in the background at startup. Set `0` to skip (e.g. local development). |
| `LOG_LEVEL` | `INFO` | App log level (`DEBUG`, `INFO`, `WARNING`, ...). At `INFO` it logs each deck-list load and the startup prefetch. |
| `ADDON_SECRET` | unset | Secret path segment for serving add-on files from `addons/` |

The Docker image has a healthcheck against `/healthz`.

