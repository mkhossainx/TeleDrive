# TeleDrive

Personal cloud drive backed by private Telegram storage channels and local JSON indexes.

## Architecture

```
teledrive/
  config.py                 Environment and instance configuration
  errors.py                 Domain exceptions and bounded error log
  security.py               PBKDF2 password hashing, rate limiting, CSRF and filename sanitization
  utils.py                  File categorization, atomic private I/O, HTTP Range parsing
  storage/
    json_store.py           Locked atomic JSON store with backup recovery and quarantine
    user_store.py           Per-user JSON repository
  services/
    auth.py                 Account registration, authentication, and password rotation
    crypto.py               Chunked AES-256-GCM encryption and TTL in-memory key vault
    telegram_client.py      Dedicated Telethon event loop, login flow, channel storage, streaming
    web_setup.py            my.telegram.org API credential retrieval service
    files.py                Folder hierarchy, views, move/copy, trash/restore, purge, text editor
    uploads.py              Background upload queue with encryption, cancel, retry, and clear
    downloads.py            Plain and encrypted byte-range streaming
    diagnostics.py          Owner self-tests and runtime diagnostics
  web/
    app.py                  Flask factory, dependency container, middleware, error handlers
    helpers.py              Request/response and authorization helpers
    routes/                 Modular blueprints for pages, APIs, and media streaming
  runtime/
    lock.py                 Single-instance data directory lock
    cli.py                  CLI entry point and graceful shutdown
  templates/                Jinja2 HTML templates
  static/                   CSS stylesheets and browser JavaScript
```

## Quick Start

```bash
pip install -r requirements.txt
python run.py
```

Or run as a module:

```bash
python -m teledrive --host 127.0.0.1 --port 5000
```

Open `http://127.0.0.1:5000` in your browser:

1. Create the first account (assigned the `owner` role).
2. Configure `api_id` and `api_hash` on `/setup` or via environment variables.
3. Connect your Telegram account on `/connect`.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `TG_API_ID` | unset | Telegram API ID |
| `TG_API_HASH` | unset | Telegram API Hash |
| `TELEDRIVE_HOST` | `127.0.0.1` | Bind address |
| `TELEDRIVE_PORT` | `5000` | Listen port |
| `TELEDRIVE_DATA` | `data` | Data directory |
| `TELEDRIVE_SECRET` | generated | Flask session signing secret |
| `TELEDRIVE_COOKIE_SECURE` | `false` | Secure cookie flag for HTTPS |
| `TELEDRIVE_DEBUG` | `false` | Flask debug mode |
| `TELEDRIVE_MAX_UPLOAD` | `4294967296` | Maximum upload size in bytes |
| `TELEDRIVE_PART_KB` | `512` | Upload part size in KB |
| `TELEDRIVE_UPLOAD_CONCURRENCY` | `2` | Concurrent upload limit |
| `TELEDRIVE_ALLOW_MULTI` | `false` | Allow multiple processes on one data dir |

## Testing

```bash
pytest
```
