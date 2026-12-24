# MinerU Desk

<p align="center">
  <strong>English</strong> | <a href="README_zh.md">简体中文</a>
</p>

> A lightweight, zero-build, self-hosted batch queue & split-view workbench for the local [MinerU](https://github.com/opendatalab/MinerU) CLI — supporting all 28 MinerU input formats.

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](#requirements)
[![Platform](https://img.shields.io/badge/Platform-Linux%20%7C%20macOS%20%7C%20Windows-lightgrey.svg)](#quick-start)

---

## Why MinerU Desk?

MinerU's built-in Gradio WebUI is great for trying out single PDFs, but falls short for daily batch workflows and long-running self-hosted deployments: no persistent multi-file queue, history disappears on refresh/restart, outputs are not written directly to chosen local folders, idle RAM stays around 4–5 GB, and exposing it publicly reveals the host filesystem.

**MinerU Desk** wraps your existing local MinerU installation via isolated subprocesses (without modifying any MinerU files), powered by a single-file FastAPI backend (`main.py`), an on-demand warm worker (`worker.py`), a zero-build single-page UI (`static/index.html`), and SQLite:

- **All 28 MinerU Input Formats**: Batch-upload and convert **PDF** (`.pdf`), **Images** (`.png`, `.jpg`, `.jpeg`, `.webp`, `.gif`, `.bmp`, `.tiff`, `.jp2`), **Office & ODF** (`.doc`, `.docx`, `.ppt`, `.pptx`, `.xls`, `.xlsx`, `.rtf`, `.odt`, `.ods`, `.odp`), and **Web / Tables / E-books / OFD** (`.html`, `.htm`, `.shtml`, `.mhtml`, `.mht`, `.csv`, `.tsv`, `.epub`, `.ofd`). Automatically applies `flash` tier for Office/web/ebook formats and ignores Office temp lock files (`~$...`).
- **Sequential Batch Upload & Controllable Queue**: Drag and drop multiple documents or images at once; files upload sequentially so conversion can start (automatically or manually) as soon as the first file finishes. Configurable concurrency (default `1` for CPU-friendly execution), with per-file stall timeouts and failure isolation so one bad file never blocks the rest of the queue.
- **Direct-to-Disk Standalone `.md` Output**: Writes self-contained Markdown files (named after the source file) directly into your target folder (local disk, NAS, or mounted cloud drive). Existing `.md` files are skipped by default to prevent accidental overwrites, with one-click **Overwrite & Retry**.
- **Flexible Output & Cache Controls**:
  - **Omit Images**: Passes `--disable-image-analysis` to MinerU and strips image embeds from `.md` while preserving figure captions—smaller files, faster runs.
  - **Save Original File Alongside**: Optionally saves the matching source file (preserving its original extension) next to the generated `.md`.
  - **Local Cache Management**: Auto-clean or manually purge cached uploads and comparison artifacts for completed jobs.
- **Side-by-Side Original ↔ Markdown Comparison**: Split-pane viewer for both **PDFs** (`pypdfium2` WebP pages) and **Images** (Pillow-rendered WebP, including TIFF/BMP/JP2) with clickable red bounding boxes, cross-highlighting, `↑`/`↓` block navigation, and per-block copy. Office/HTML/CSV/EPUB/OFD files open cleanly in a full-width structured-blocks & raw-Markdown viewer.
- **Persistent SQLite History & Diagnostics**: Stores full job history in SQLite (WAL mode); survives restarts and automatically re-queues interrupted jobs. Failed jobs retain log tails and full logs with one-click single or bulk retry.
- **Dual-Role Security (Personal & Public Deployments)**:
  - **Admin Directory Lock (`MINERU_ADMIN_PASSWORD`)**: Built for shared/public instances—visitors can upload, convert, preview, and download `.md` **without any password**, while server paths, folder browsing, settings changes, cache cleanup, and disk deletions stay strictly locked and redacted. Admins unlock management inline via **"Admin Unlock"** and re-lock with one click.
  - **Whole-Site Password (`MINERU_WEB_PASSWORD`)**: Built for private remote instances—gates the entire web UI and all APIs behind login.
  - **Zero-Config Local Mode**: When bound to `127.0.0.1` without passwords, runs friction-free; binding to a non-loopback address (e.g. `0.0.0.0`) refuses to start unless at least one password mode is configured.
- **Warm Worker Reuse + Automatic Idle Memory Release**: Spawns one isolated `worker.py` subprocess on demand to keep MinerU models hot across consecutive jobs (**0 s cold-start overhead** on jobs #2..N, ideal for batches of short PDFs). Automatically exits after `MINERU_WORKER_IDLE_TTL` seconds of idle time (default `120` s) or `MINERU_WORKER_MAX_JOBS` jobs (default `50`) so the OS reclaims all model RAM, returning idle memory to **~45–65 MB**. Transparently falls back to `mineru-kit parse` CLI if needed.
- **Zero-Build & Cross-Platform**: No Node.js or frontend build toolchain; runs natively on **Linux, macOS, and Windows**.

---

## Requirements

- Python 3.10+
- A working local installation of [MinerU](https://github.com/opendatalab/MinerU) (`mineru-kit` CLI / `mineru` Python package)

> MinerU Desk does **not** install or modify MinerU itself. Reuse the Python virtual environment where MinerU is already installed.

---

## Quick Start

### 1. Install Web Dependencies

Inside the Python environment where MinerU is installed:

```bash
pip install -r requirements.txt
```

### 2. Start the Server

**Linux / macOS:**

```bash
python main.py
```

**Windows (PowerShell):**

```powershell
python main.py
```

Open `http://127.0.0.1:7860` in your browser. On first launch, MinerU Desk auto-detects common writable folders (such as `~/Papers`, `~/Documents`, `~/Downloads`), and you can pick or save any default output directory from the built-in folder picker.

---

## Public Deployment & Security Modes

Both password modes use `HttpOnly; SameSite=Lax` HMAC-SHA256 signed cookies backed by a persistent random `.secret_key`, with built-in per-IP brute-force rate limiting (10 failed attempts per 5 minutes).

### Mode A: Public Converter + Locked Server Directories (Recommended for Multi-User / Public Access)

Anyone can open the page, batch-convert PDFs, inspect side-by-side results, and download `.md`, while server filesystem structure, absolute paths, folder browsing, settings changes, cache controls, and disk deletions remain hidden and blocked (`HTTP 403`):

**Linux / macOS:**

```bash
MINERU_WEB_HOST=0.0.0.0 \
MINERU_WEB_PORT=7860 \
MINERU_DEFAULT_OUTPUT_DIR=/path/to/public-output \
MINERU_ADMIN_PASSWORD="your-strong-admin-password" \
python main.py
```

**Windows (PowerShell):**

```powershell
$env:MINERU_WEB_HOST="0.0.0.0"
$env:MINERU_ADMIN_PASSWORD="your-strong-admin-password"
python main.py
```

> In production, store the password in a `chmod 600` file and pass `MINERU_ADMIN_PASSWORD_FILE` instead of exposing secrets in shell history or process environments.

### Mode B: Whole-Site Private Password (Recommended for Personal Remote Access)

Requires signing in before accessing any page data or API endpoint:

```bash
MINERU_WEB_HOST=0.0.0.0 \
MINERU_WEB_PASSWORD="your-site-password" \
python main.py
```

### Reverse Proxy / Tunnel Notes

When deploying behind Nginx, Caddy, or Cloudflare Tunnel:
- Keep `MINERU_WEB_HOST=127.0.0.1` and proxy to `http://127.0.0.1:7860`;
- Align your proxy's max request body size with `MINERU_MAX_UPLOAD_MB`;
- Disable proxy buffering on `/api/events` (e.g. `proxy_buffering off;` in Nginx) for instant SSE live updates.

---

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `MINERU_WEB_HOST` | `127.0.0.1` | Bind address; non-loopback addresses require `MINERU_ADMIN_PASSWORD` or `MINERU_WEB_PASSWORD` |
| `MINERU_WEB_PORT` | `7860` | Listening port |
| `MINERU_ADMIN_PASSWORD` | *(empty)* | Enables Admin Directory Lock: visitors can convert/download freely, while server paths & directory controls require admin unlock |
| `MINERU_ADMIN_PASSWORD_FILE` | *(empty)* | Path to a file containing the admin lock password |
| `MINERU_WEB_PASSWORD` | *(empty)* | Enables whole-site login wall for all APIs and UI |
| `MINERU_WEB_PASSWORD_FILE` | *(empty)* | Path to a file containing the site password |
| `MINERU_DEFAULT_OUTPUT_DIR` | Auto-detected | Initial default output directory on first run |
| `MINERU_ALLOWED_ROOTS` | User home (`~`) | Allowed root directories for output paths (`:` / `,` separated on Linux/macOS; `;` / `,` on Windows) |
| `MINERU_WEB_DATA_DIR` | Project dir | Storage directory for `jobs.db`, `uploads/`, `artifacts/`, `logs/`, and `.secret_key` |
| `MINERU_KIT_BIN` | Auto-detected | Explicit path to `mineru-kit` executable (falls back to `python -m mineru.kit.main`) |
| `MINERU_DEFAULT_TIER` | `basic` | Default parse tier (`basic` / `flash` / `standard` / `advanced`) |
| `MINERU_MAX_CONCURRENCY` | `1` | Number of concurrent MinerU conversion workers (keep `1` on CPU-only hosts) |
| `MINERU_WARM_WORKER` | `1` | Enable on-demand warm worker subprocess (`0` forces pure per-job `mineru-kit parse` CLI) |
| `MINERU_WORKER_IDLE_TTL` | `120` | Idle seconds before the warm worker exits and releases model RAM (`0` disables warm worker) |
| `MINERU_WORKER_MAX_JOBS` | `50` | Rotate warm worker automatically after N jobs to prevent long-run memory fragmentation |
| `MINERU_MAX_UPLOAD_MB` | `200` | Max single PDF upload size in MB (`0` = unlimited) |
| `MINERU_JOB_TIMEOUT` | `3600` | Per-job conversion timeout in seconds |
| `MINERU_AUTH_TTL` | `2592000` | Auth cookie lifetime in seconds (default 30 days) |

---

## Linux systemd Service (Optional)

A ready-to-edit user service template is included in [deploy/mineru-desk.service.example](deploy/mineru-desk.service.example):

```bash
mkdir -p ~/.config/systemd/user
cp deploy/mineru-desk.service.example ~/.config/systemd/user/mineru-desk.service
# Edit paths and optional password variables inside ~/.config/systemd/user/mineru-desk.service
systemctl --user daemon-reload
systemctl --user enable --now mineru-desk.service
```

---

## Project Structure

```text
mineru-desk/
├── main.py                             # FastAPI backend, SQLite queue, PDF renderer, dual-role auth
├── worker.py                           # On-demand warm worker subprocess (model reuse + idle unload)
├── static/
│   └── index.html                      # Zero-build single-page UI (queue, uploader, split compare, folder picker)
├── deploy/
│   └── mineru-desk.service.example     # Linux systemd user service template
├── requirements.txt                    # Python dependencies
├── LICENSE                             # MIT License
├── README.md                           # English documentation
└── README_zh.md                        # Chinese documentation (简体中文)
```

Runtime state (`jobs.db`, `uploads/`, `artifacts/`, `logs/`, `.secret_key`) is created automatically inside `MINERU_WEB_DATA_DIR` and excluded via `.gitignore`.

---

## Acknowledgements

- Document parsing is powered by [MinerU](https://github.com/opendatalab/MinerU).
- Designed and built with Gemini 4 Neon.

## License

Released under the [MIT License](LICENSE).
