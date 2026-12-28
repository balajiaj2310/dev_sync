# DevSync — Developer Collaboration Platform

**DevSync** is a full-stack developer collaboration platform combining GitHub-style repository workflows, a browser-based Cloud IDE (v2.0) with an interactive Python terminal, Instagram-inspired developer networking, Discord-style real-time communities, analytics, and a voice-enabled AI Mentor powered by Google Gemini.

---

## Project Structure

```text
DevSync project/
├── .env.example                 # Environment variable template (copy to .env; never commit .env)
├── .gitignore                   # Ignores .env, caches, sqlite3, and temp test artifacts
├── Dockerfile                   # Multi-stage production container (Daphne ASGI)
├── docker-compose.yml           # Web + PostgreSQL 16 + Redis 7 orchestration
├── Makefile                     # Common dev/test/Docker commands
├── requirements.txt             # Python dependencies
├── pytest.ini                   # Pytest configuration
├── server.py                    # Launcher shim -> runs backend/server.py
├── manage.py                    # Django CLI entrypoint
│
├── backend/                     # Standalone Python server & domain engines
│   ├── server.py                # HTTP server, routing, auth/OAuth, SMTP OTP, JSON persistence
│   ├── auth/
│   │   └── settings_security.py # OTP, sessions, 2FA/TOTP, audit logs, profile sanitization
│   ├── repository/
│   │   └── collaboration.py     # Repositories, RBAC, branches, activity, Project Pulse
│   ├── workspace/
│   │   └── workspace.py         # Cloud IDE file tree, CRUD, ZIP export, Git status/commit
│   ├── execution/
│   │   ├── runner.py            # Code execution provider abstraction (Judge0/Piston/local)
│   │   └── terminal.py          # Interactive Python terminal (REPL & Run File over SSE)
│   ├── collaboration/
│   │   └── issues_prs_chat.py   # Issues, PRs, teams, DMs, communities, 24h status updates
│   └── ai/
│       └── voice_ai.py          # Google Gemini text & voice AI Mentor
│
├── devsync/                     # Django project configuration (ASGI, WSGI, URLs, settings)
│   └── settings/ (base.py, dev.py, prod.py)
│
├── apps/                        # 11 Django apps (ORM models, DRF APIs, Channels chat)
│   ├── accounts/      ├── common/        ├── pulls/
│   ├── ai_voice/      ├── issues/        ├── repositories/
│   ├── analytics/     ├── notifications/ ├── security/
│   ├── chat/          └── teams/
│
├── frontend/                    # Modular HTML5 + CSS3 + Vanilla ES6+ frontend
│   ├── index.html
│   ├── public/                  # Static assets: favicon, logos, illustrations, avatars
│   └── src/
│       ├── assets/css/          # Design tokens, components/, layout/, pages/
│       ├── js/                  # components/, config/, core/, mock/, pages/, services/
│       └── pages/               # 49 HTML pages across 15 feature folders
│
├── data/                        # Local JSON data store & uploaded repository files
│   ├── devsync_database.json
│   └── repositories/
│
├── docs/                        # Architecture, API schema & frontend documentation
│   ├── schema.yml
│   ├── API-INTEGRATION.md
│   ├── DESIGN-SYSTEM.md
│   ├── FRONTEND-ARCHITECTURE.md
│   ├── PAGE-INVENTORY.md
│   └── FRONTEND-README.md
│
├── tests/                       # Automated unit, integration, security & E2E suites
│   └── run_all_suites.py        # Master unittest runner
│
└── legacy/                      # Preserved duplicate files (not used at runtime)
    ├── frontend_server.py
    └── frontend.env.example
```

---

## Setup & Installation

1. **Create and activate a virtual environment (recommended):**
   ```bash
   python -m venv .venv
   # Windows PowerShell:
   .venv\Scripts\Activate.ps1
   # macOS/Linux:
   source .venv/bin/activate
   ```

2. **Install Python dependencies:**
   ```bash
   pip install -r requirements.txt
   ```

3. **Configure environment variables:**
   Copy `.env.example` to `.env` and fill in your credentials (`.env` is gitignored so secrets are never committed):
   ```bash
   cp .env.example .env
   ```
   Optional keys include `GEMINI_API_KEY`, `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `EMAIL_HOST*` (SMTP OTP), and `JUDGE0_*` / `PISTON_API_URL` (sandboxed code execution).

---

## Running DevSync

### Option A — Standalone Server (Fastest Local Mode, JSON Storage)
```bash
python -u server.py
# or:
python -m backend.server
```
Open **http://localhost:8000** (or **http://127.0.0.1:8000**).

### Option B — Django Dev Server (SQLite / ORM)
```bash
python manage.py migrate
python manage.py runserver 0.0.0.0:8000
```
API docs when running Django: `/api/docs/` (Swagger UI) and `/api/redoc/` (ReDoc).

### Option C — Docker Compose (PostgreSQL 16 + Redis 7 + Daphne ASGI)
```bash
docker compose up --build -d
```

---

## Running Tests

Make sure the server is running on port `8000` for HTTP/E2E suites, then run:
```bash
pytest -v
# or the unittest master runner:
python tests/run_all_suites.py
```

---

## Documentation
- [docs/DESIGN-SYSTEM.md](docs/DESIGN-SYSTEM.md) — Color tokens, typography, spacing, and components.
- [docs/FRONTEND-ARCHITECTURE.md](docs/FRONTEND-ARCHITECTURE.md) — Frontend layout, DOM lifecycle, and state.
- [docs/PAGE-INVENTORY.md](docs/PAGE-INVENTORY.md) — Inventory of frontend pages.
- [docs/API-INTEGRATION.md](docs/API-INTEGRATION.md) — REST API contracts.
- [docs/schema.yml](docs/schema.yml) — OpenAPI 3 specification.
