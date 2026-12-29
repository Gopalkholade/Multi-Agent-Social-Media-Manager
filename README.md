# Multi-Tenant Autonomous Social Media Manager

A multi-tenant AI social media orchestration platform built with **FastAPI**, **LangGraph**, **PostgreSQL + pgvector**, **ARQ + Redis**, **LiteLLM**, **Telegram HITL**, and a **Next.js 15** studio UI.

Every generated post follows a **Zero-Proof = Zero-Claim** policy: claims must be grounded in retrieved web/RSS/HN search hits, pgvector-indexed **Proof Vault** records, or directly uploaded **campaign study documents** (`.pdf`, `.docx`, `.txt`, `.md`, `.csv`, `.json`).

---

## Key Features

- **7-Agent LangGraph Workflow:** `Researcher → Formatter → Creator → Triple Gates (Auditor + Legal Checker + Viral Penalizer) → Pre-Publish Moderator → HITL Approval → Publishers`
- **Bounded Selective Retry (`<= 2` retries):** Only platforms failing the Auditor, Legal Checker, or Viral Penalizer (`score < 8.0`) are regenerated with targeted rewrite instructions.
- **Multi-Platform Campaigns in One History:** Target multiple formats per campaign (`LinkedIn Post / Article / Carousel PDF`, `X Single Post / Thread`, `Facebook Page Post / Multi-Photo / Faceless Reel`) or let the Formatter auto-select platforms with weekly cadence quotas.
- **Study Document Upload:** Attach `.pdf`, `.docx`, `.txt`, `.md`, `.csv`, or `.json` files directly in **Campaign Studio** or **Proof Vault** (`POST /tenants/{tenant_id}/proof-artifacts/upload`) to ground campaigns directly in your research documents.
- **60-Day Semantic Deduplication:** Checks `published_posts.content_embedding` via `pgvector` and automatically pivots the angle if cosine similarity exceeds `0.82`.
- **Tiered FinOps & Encrypted BYOK/OAuth:** Supports `LEAN` (local Ollama / DuckDuckGo), `PRO` (deep search + PRO models), and `STUDIO` tiers with AES-256-GCM encrypted API keys/OAuth tokens and per-campaign/monthly spend circuit breakers.
- **Human-in-the-Loop (HITL) & Scheduling:** Approve, edit drafts, reject, retry failed campaigns (`Retry Publish` vs `Full Re-run`), inspect failure reasons, bulk-select/delete campaigns, or approve via Telegram inline buttons.
- **Idempotent Publishing & Analytics Loop:** PostgreSQL `ON CONFLICT` idempotency guard (`claim_idempotency_slot`), 24h/72h engagement sync (`outlier winners > 1.5× 30d median`), and moderated incoming comment reply queue.

---

## Architecture & Repository Layout

```text
├── src/
│   ├── agents/          # Researcher, Formatter, Creator, Auditor, Legal, Penalizer, Moderator, Graph
│   ├── api/             # FastAPI app, tenant/campaign/upload routes, auth, Telegram bot
│   ├── core/            # Config, AES-256-GCM security, FinOps tracker, document extractor
│   ├── db/              # SQLAlchemy async models, sessions, pgvector retrieval/dedup
│   ├── providers/       # LiteLLM (Ollama/Gemini/OpenAI/Anthropic), search, image, video, R2 storage
│   ├── publishers/      # Idempotent Meta Graph (Facebook), LinkedIn, and X/Twitter adapters
│   └── workers/         # ARQ task execution, publish pipeline, cron jobs
├── alembic/             # Database migrations (0001 through 0005)
├── web/                 # Next.js 15 + Tailwind CSS dashboard (Campaign Studio, Proof Vault, Channels, Analytics)
├── tests/               # Async pytest suite (53 tests using in-memory SQLite + FakeProviders)
├── start.sh             # Single shell script to start DBs, migrations, backend & frontend
├── docker-compose.yml   # Postgres (pgvector), Redis, Ollama, FastAPI, ARQ worker
└── pyproject.toml       # Python dependencies & Ruff/Pytest config
```

---

## Quickstart

### 1. Configure Environment

```bash
cp .env.example .env
```

Generate a 32-byte `ENCRYPTION_MASTER_KEY` and set it in `.env`:

```bash
python -c "import os, base64; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
```

Set a strong `API_KEY` in `.env` before using Docker Compose or binding the API beyond loopback:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

For keyless local development, set `API_HOST=127.0.0.1`. The application rejects unauthenticated admin access on non-loopback or production deployments.

Non-loopback deployments also require a positive `RATE_LIMIT_RPM` (default `120`). Rate limits are shared through Redis, and API requests fail closed if the rate-limit store is unavailable.

For production, set `APP_ENV=production`, use HTTPS for `PUBLIC_BASE_URL` and `FRONTEND_BASE_URL`, and set `CORS_ORIGINS` to explicit HTTPS frontend origins.

Fill in whichever LLM/search/storage/Telegram credentials you want to use (for local `LEAN` usage, Ollama + PostgreSQL + Redis is enough).

### 2. Start Infrastructure (Docker) or Run Full Stack

```bash
# Start Postgres (pgvector) + Redis (+ optional Ollama)
docker compose up -d postgres redis
```

> Or run the entire containerized backend stack with `docker compose up --build`.

### 3. Install Python Dependencies & Apply Migrations

```bash
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
# Linux/macOS: source .venv/bin/activate

pip install -e ".[dev]"
alembic upgrade head
```

### 4. Start the Whole System

Run `start.bat` from Windows PowerShell, the shell launcher (`./start.sh`) from Linux/macOS/WSL/Git Bash, or the `social-agent` CLI (`social-agent start`) to bring up Docker **PostgreSQL + Redis**, apply Alembic migrations, build `web/` if needed, and start **FastAPI** (`:8000`), **ARQ worker**, **Telegram HITL bot**, and **Next.js UI** (`:3000`):

```bash
# Shell script (Linux / macOS / WSL / Git Bash)
chmod +x start.sh
./start.sh
# Hot-reload frontend: ./start.sh --dev
```

```powershell
# Windows PowerShell batch launcher
.\start.bat
# Hot-reload frontend: .\start.bat --dev

# Or via the cross-platform CLI
social-agent start
# Hot-reload frontend: social-agent start --dev
```

Other `social-agent` CLI subcommands (`social-agent --help` or `python -m src.cli --help`):

- `social-agent start` (`--dev`, `--no-bot`, `--no-docker`, `--skip-migrate`, `--api-port`, `--web-port`)
- `social-agent status` — checks PostgreSQL, Redis, FastAPI (`/health`), and Web UI (`http://localhost:3000`)
- `social-agent migrate` — runs `alembic upgrade head`
- `social-agent tenants list` — lists configured workspaces and spend
- `social-agent campaigns list [--tenant-id UUID]` — inspects recent campaigns and failure reasons
- `social-agent campaigns retry <campaign_id> [--mode auto|publish|full]` — retries a `FAILED` campaign

<details>
<summary>Manual per-service commands (if running terminals individually)</summary>

```bash
# FastAPI server (http://localhost:8000)
uvicorn src.api.main:app --port 8000

# ARQ async worker & cron jobs
arq src.workers.tasks.WorkerSettings

# Telegram HITL polling bot (optional, requires TELEGRAM_BOT_TOKEN)
python -m src.api.telegram_bot

# Next.js Studio UI (http://localhost:3000)
cd web && npm install && npm run build && npm run start -- --port 3000
```

</details>

---

## Verification

Run the backend test suite, TypeScript/Next.js build, and linter:

```bash
pytest -v
ruff check src tests --select F401,F841,F821
cd web && npm run build
```
