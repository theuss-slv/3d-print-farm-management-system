# 3D Print Farm Management System — Inventory, Requisitions & Fleet Control (v2.1.0)

An on-premise corporate platform for **3D print farms and additive manufacturing (FDM & SLA/DLP)**, combining a **Real-Time Desktop Kanban Panel (SSE)**, an **Operational Tablet Web App (Requisitions & Machine Checklists)**, an **IT & Observability Web Portal (`/ti`)**, a **Versioned RESTful API (`/api/v1/`) with Swagger/OpenAPI**, **HMAC-SHA256 Outgoing Webhooks**, **Offline Ed25519 Licensing**, and **Optional Shift/Time-Slot Pattern Analysis via Google Gemini**.

---

## Tech Stack

- **Language:** Python 3.12, SQL, HTML5, CSS3, JavaScript
- **Web Backend & API:** Flask 3.1, Waitress WSGI (multithreaded Windows production server), Flasgger (Swagger/OpenAPI at `/api/docs`), Server-Sent Events (SSE)
- **Desktop UI:** CustomTkinter 6.0 (Windows Kanban & Master Admin Console)
- **Database & ORM:** PostgreSQL 17 + SQLAlchemy 2.x (`psycopg2-binary`, connection pooling, `SELECT ... FOR UPDATE` row-level locking, non-destructive migrations); isolated SQLite for automated tests
- **Security & Integrations:** `cryptography` (offline Ed25519 signatures, `PBKDF2-HMAC-SHA256`), anti-SSRF HMAC-SHA256 webhooks, pure-Python offline SVG QR Code generator (`qrcode_offline.py`), `openpyxl` (shift Excel exports), `google-genai` (optional)
- **Packaging & Testing:** PyInstaller 6.x, guided Windows installer/updater/uninstaller, `unittest` regression & E2E security suites

---

## Key Features

### 1. Corporate Inventory Control, Immutable Ledger & Bench-Scale Weighing
- **Row-Level Locking (`SELECT ... FOR UPDATE`)** and explicit order state machine preventing double deductions, negative balances, `NaN`/`inf` corruption, or zero-weight ghost entries.
- **Immutable Ledger (`movimentacoes_estoque`)** and **Bench-Scale Tare Weighing**: automatically computes net filament weight (`max(0, gross_weight - empty_spool_tare)`).
- **Non-Destructive Migrations (`migrations.py`)**: updates schema and indexes on startup without altering existing users, passwords, or stock balances.

### 2. Real-Time Operations via Server-Sent Events (SSE)
- **Server (`GET /api/eventos/stream`)**: zero-SQL-polling push updates with concurrent connection capping (`MAX_SSE_CONEXOES`).
- **Desktop Kanban (`PainelKanban.exe`)**: receives live updates across LAN stations and publishes internal events via dedicated `INTERNAL_EVENT_TOKEN` (`X-Internal-Token`), isolated from `FLASK_SECRET_KEY`.
- **Tablet Web App (`templates/tablet.html`)**: live stock, department, and printer fleet updates without clearing active carts or search filters.

### 3. 3D Printer Fleet & Operational Checklists
- Pre-print, shift-handover, and post-maintenance checklists for **FDM** and **SLA/DLP** printers.
- Automatic status escalation (`disponivel` -> `alerta` / `manutencao`) and outgoing webhooks (`checklist.realizado`, `maquina.alerta`).

### 4. IT & Observability Web Portal (`/ti` and `/admin`)
- `HttpOnly` / `SameSite=Lax` sessions with 8-hour TTL and real-time DB revalidation, CSRF protection (`X-CSRF-Token`), and IP-based login rate limiting (immune to `X-Forwarded-For` spoofing).
- Live telemetry, searchable rotating logs (`sistema.log`), audit trail, offline SVG QR Code pairing, and Master-only backup/restore (with 50 MB upload cap and automatic `pre_restore` safety snapshots).

### 5. RESTful API (`/api/v1/`) & Anti-SSRF Webhooks
- Authenticated via `X-API-Key` or `Authorization: Bearer <token>` with `read` and `read_write` scopes (Enterprise plan entitlement).
- Outgoing webhooks signed with **HMAC-SHA256** (`X-Webhook-Signature`) with strict anti-SSRF validation (blocks loopback/private/link-local/metadata IPs and HTTP redirects).

---

## Project Architecture

```text
3d-print-farm-management-system/
├── core/
│   ├── security.py          # PBKDF2-HMAC-SHA256, password policy, Master account protection
│   ├── shifts.py            # 24/7 dynamic shift resolution across midnight
│   ├── audit.py             # Normalized immutable audit trail (DESKTOP / WEB / API)
│   ├── realtime.py          # Thread-safe Pub/Sub event bus for SSE
│   └── licensing.py         # 100% offline Ed25519 licensing, 14-day trial, plan quotas
├── config.py                # APP_DIR vs RESOURCE_DIR, environment settings, secret/token helpers
├── database.py              # SQLAlchemy 2.x ORM, pooling, row-level locking, domain rules
├── migrations.py            # Idempotent non-destructive migrations (PostgreSQL & SQLite)
├── schema.sql               # Full PostgreSQL DDL (13 tables, indexes, vw_historico_pedidos)
├── setup_db.py              # Idempotent database provisioning & initial seed
├── servidor_web.py          # Waitress + Flask WSGI server, /api/v1, Swagger, SSE, /ti portal
├── desktop_app.py           # CustomTkinter Desktop App (Kanban SSE + Master Admin Console)
├── backup_service.py        # Atomic SQLite/PostgreSQL JSON snapshots & scheduled daily backups
├── qrcode_offline.py        # Pure-Python offline SVG QR Code generator (ISO 18004)
├── webhook_service.py       # Async HMAC-SHA256 webhook dispatcher with anti-SSRF protection
├── gemini_service.py        # Optional shift/time-slot consumption pattern analyzer
├── installer_wizard.py      # Guided Windows LAN installer & environment generator
├── uninstaller_wizard.py    # Scoped allowlist uninstaller preserving backups & unrelated files
├── updater.py               # Ed25519-verified update engine with Zip-Slip/Win32 protection
├── build_executables.py     # PyInstaller production build pipeline & anti-leak validator
├── test_system.py           # Automated regression & negative security test suite (SQLite)
├── test_e2e_auditoria_completa.py # End-to-end functional, security & concurrency suite (SQLite)
├── templates/               # Tablet Web App & IT Portal HTML templates
├── static/                  # Operational feedback audio & favicon
└── assets/                  # Application icons & SVG brand assets
```

---

## Getting Started (Local Development)

### Prerequisites
- Python 3.12+
- PostgreSQL 15+ (or SQLite for local development/testing)

### Installation & Setup
1. **Install dependencies:**
   ```bash
   pip install -r requirements.txt
   ```
2. **Configure environment:** copy `.env.example` to `.env` and fill in your local values (`DATABASE_URL`, `FLASK_SECRET_KEY`, `INTERNAL_EVENT_TOKEN`, `SERVER_URL`, `WAITRESS_THREADS`).
3. **Provision database schema and initial seed:**
   ```bash
   python setup_db.py
   ```
4. **Run automated test suites (100% isolated SQLite, zero external API calls):**
   ```bash
   python -m unittest test_system.py -v
   python -m unittest test_e2e_auditoria_completa.py -v
   ```
5. **Start the application (Web Server + Desktop Kanban):**
   ```bash
   python main.py
   ```
   On first launch, open the Desktop Console or `/ti/login` to complete mandatory Master account onboarding.

6. **Build Windows production executables (`./dist/Pacote_Cliente/`):**
   ```bash
   python build_executables.py
   ```

---

## License

All rights reserved. This public repository is a sanitized showcase version of the 3D Print Farm Management System for technical demonstration and portfolio purposes. Commercial licensing is available under agreement.
