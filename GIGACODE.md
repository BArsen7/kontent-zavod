# GIGACODE Context — Autopilot Content (kontent-zavod)

## Project Overview

**Autopilot Content** — a social media automation system designed for micro-sellers, personal brand experts, and small businesses. It autonomously generates posts, creates unique images, builds content plans for extended periods, and automatically publishes materials toVKontakte (VK) at scheduled times.

The system supports a "launch and forget" workflow: you configure parameters once (niche, topics, communication style) and the system handles the rest. It can run on a single machine or in a distributed setup (generation laptop + publication server).

### Key Features
- **Email/Password Auth** — registration, login, secure sessions (httponly-cookie in DB)
- **Multiple VK Communities** — add communities with admin rights verification, dynamic token registration
- **Text Generation** — via local LLMs (Ollama: Qwen2.5) or cloud API **GigaChat Premium** (`GigaChat-Pro` / `GigaChat-Max`), selectable in admin panel without restart
- **Image Generation** — via Kandinsky / GigaChat Image API (cloud or local Ollama); responses saved to `data/media/`
- **Tariff Plans** — flexible limits configurable by admin: content plan horizon, rubrics, posts/day/week/month, communities count, image resolution & sources (`ai` / `web_search` / `user_upload`)
- **Multi-Image Posts** — multiple images per post (`PostImage`, `order_index`): upload own files, web search via SerpApi (Google Images) or mock `picsum.photos`
- **Community Generation Context** — questionnaire per community (Goal / Specifics / Target Audience / What Works / Image Preferences) stored in `CommunityGenerationContext`, injected into system prompt as `<CONTEXT>...</CONTEXT>`
- **AI Content Manager Chat** — chat with neural network for weekly/monthly content planning
- **Background Scheduler** (APScheduler) — auto-publishes approved posts every 30 minutes
- **Admin Panel** (`/admin`) — user/community management, tariff plans, AI settings, account blocking
- **Onboarding Wizard** — guided first-run setup for new users
- **Account Blocking** — blocked users redirected to `/account-blocked`; scheduler skips blocked communities/owners

## Architecture

### Technology Stack

| Layer | Technology |
|-------|-----------|
| **Framework** | FastAPI (Python 3.11+) |
| **Database** | SQLite (SQLAlchemy ORM) |
| **Templating** | Jinja2 + local CSS (`web/static/styles.css`) |
| **Background Tasks** | APScheduler (publication scheduler), threading (CommunityManager) |
| **VK Integration** | `vk-api` library (LongPoll + REST API) |
| **AI — Text** | Ollama (local: Qwen2.5) / GigaChat Cloud API |
| **AI — Images** | Kandinsky / GigaChat Image API |
| **Auth** | bcrypt password hashing, DB-backed sessions |

### Core Components

| File / Directory | Purpose |
|------------------|---------|
| `app.py` | FastAPI entry point: web routes, API, lifespan (DB init, CommunityManager, scheduler) |
| `config.py` | `Settings` class (pydantic-settings), reads `.env` |
| `models.py` | SQLAlchemy models: `User`, `Session`, `UserCommunity`, `Post`, `PostImage`, `ContentPlanPeriod`, `ChatMessage`, `TariffPlan`, `CommunityGenerationContext`, etc. |
| `database.py` | Engine, session factory, migration helpers (`init_db()`) |
| `generators/text_generator.py` | `generate_text()` — provider dispatcher: GigaChat / Ollama |
| `generators/image_generator.py` | `generate_kandinsky()` — Kandinsky / GigaChat Image |
| `services/gigachat_client.py` | `GigaChatClient` — sync `requests` client: OAuth token (cache+auto-refresh), `/chat/completions`, `/images/generations` |
| `services/scheduler.py` | APScheduler: `check_and_publish()` every 30 minutes |
| `services/content_service.py` | `generate_weekly_pack()` — post pack generation (week/two_weeks/month) |
| `services/content_manager_service.py` | AI chat logic, plan generation, expiring plan checks |
| `services/tariff_service.py` | Tariff limit checks, image source validation |
| `services/onboarding_service.py` | Onboarding wizard state machine |
| `services/image_search_service.py` | Web image search via SerpApi / mock |
| `managers/community_manager.py` | `CommunityManager` — multi-community VK bot with LongPoll |
| `publishers/vk_publisher.py` | `VKPublisher` — single-community VK publication |
| `vk_errors.py` | VK error handling: session creation, API error description, retry logic |
| `web/templates/` | Jinja2 templates (login, dashboard, admin panels, content-manager) |
| `web/static/` | Local CSS (no CDN) |
| `scripts/` | CLI tools: `setup_db.py`, `generate_post.py`, `generate_weekly.py`, `make_admin.py`, `publish_pending.py` |

### Data Flow

1. **Generation** → user triggers via web UI (`POST /api/generate/weekly`), chat manager, or CLI → Ollama/GigaChat generates texts + Kandinsky generates images → saved to SQLite as `draft`
2. **Moderation** → review drafts in web UI or API (`POST /api/posts/{id}/approve`) → status changes to `approved`
3. **Publication** → APScheduler finds `approved` posts with `publish_at <= now()` and publishes via `VKPublisher` → status changes to `published`

## Project Structure

```
kontent-zavod/
├── app.py                  # FastAPI application entry point
├── config.py               # Settings (pydantic-settings, .env)
├── database.py             # SQLAlchemy engine, migrations, init_db()
├── models.py               # All SQLAlchemy models
├── requirements.txt        # Python dependencies
├── vk_errors.py            # VK API error handling
├── .env / .env.example     # Environment configuration
│
├── generators/
│   ├── text_generator.py   # Text generation (Ollama / GigaChat)
│   └── image_generator.py  # Image generation (Kandinsky / GigaChat)
│
├── services/
│   ├── gigachat_client.py  # OAuth client, chat/images API
│   ├── scheduler.py        # APScheduler background publishing
│   ├── content_service.py  # Post pack generation
│   ├── content_manager_service.py  # AI chat & plan management
│   ├── tariff_service.py   # Tariff plan logic & limits
│   ├── onboarding_service.py   # First-run wizard
│   ├── image_search_service.py   # SerpApi / mock image search
│   ├── context_strategy_service.py # Community context analysis
│   └── vk_analytics_service.py     # VK metrics collection
│
├── managers/
│   └── community_manager.py    # Multi-community VK bot (LongPoll)
│
├── publishers/
│   └── vk_publisher.py     # Single-community VK publication
│
├── bots/
│   └── vk_bot.py           # Legacy single-community bot (kept for compat)
│
├── web/
│   ├── templates/          # Jinja2 HTML templates
│   └── static/
│       └── styles.css      # Local CSS (no CDN)
│
├── scripts/
│   ├── setup_db.py         # DB init + test data
│   ├── generate_post.py    # Single post generation
│   ├── generate_weekly.py  # Weekly pack generation
│   ├── publish_pending.py  # Manual publish trigger
│   └── make_admin.py       # Grant admin rights
│
├── data/                   # SQLite DB + generated media
├── logs/                   # Application logs
└── tests_*.py              # Smoke tests
```

## Building and Running

### Prerequisites
- Python 3.11+
- Ollama (for local LLMs) — optional, GigaChat cloud is alternative
- SQLite (bundled with Python)

### Setup

```bash
# 1. Clone and enter
git clone <repo-url>
cd kontent-zavod

# 2. Virtual environment
python3.11 -m venv venv
source venv/bin/activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Configure environment
cp .env.example .env
# Edit .env with your settings (see below)

# 5. Initialize database
python scripts/setup_db.py

# 6. (Optional) Install Ollama models
ollama pull qwen2.5:14b
```

### Run

```bash
uvicorn app:app --host 0.0.0.0 --port 8000 --reload
```

> **Note**: Use `uvicorn app:app`, NOT `python app.py`. The `app.py` has no `if __name__ == "__main__"` block.

### Access
- **Web UI**: `http://localhost:8000`
- **API Docs**: `http://localhost:8000/docs`
- **Admin Panel**: `http://localhost:8000/admin`

### Database Scripts

```bash
# Create tables only
python scripts/setup_db.py

# Create tables + test data
python scripts/setup_db.py --with-test-data

# Drop and recreate ALL tables (⚠️ deletes data)
python scripts/setup_db.py --drop-existing
```

### Grant Admin Rights

```bash
python scripts/make_admin.py <email>
```

### Key `.env` Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `DB_PATH` | `data/autopilot.db` | SQLite database path |
| `OLLAMA_URL` | `http://localhost:11434` | Ollama server URL |
| `GIGACHAT_CLIENT_ID` | — | GigaChat OAuth Client ID |
| `GIGACHAT_CLIENT_SECRET` | — | GigaChat OAuth Client Secret |
| `GIGACHAT_TEXT_MODEL` | `GigaChat-Pro` | Text generation model |
| `GIGACHAT_IMAGE_MODEL` | `GigaChat` | Image generation model |
| `VK_TOKEN` | — | VK community token (for scheduler) |
| `VK_GROUP_ID` | `0` | VK group ID (for scheduler) |
| `SERPAPI_KEY` | — | SerpApi key for web image search |
| `LOG_LEVEL` | `INFO` | Logging level |

## Development Conventions

### Code Style
- **Python 3.11+**, type hints with SQLAlchemy mapped columns (`Mapped[...]`)
- Direct `bcrypt` for password hashing (not `passlib` — incompatible with `bcrypt >= 4.1`)
- Sync `requests` for Ollama/GigaChat, async `httpx` for image search service
- SQLAlchemy 2.0 style: `Mapped` type annotations, declarative base

### Database Migrations
- **Automatic**: `init_db()` in `database.py` handles schema migrations at startup
- Migration functions: `_migrate_users_table`, `_migrate_block_fields`, `_migrate_posts_table`, `_migrate_tariff_and_images`, etc.
- `system_settings` table is repaired on start if schema is outdated
- For clean init: `rm data/autopilot.db && python scripts/setup_db.py`

### Testing
- Smoke tests in root: `tests_*.py` files (auth redirect, admin redirect, onboarding, tariff, etc.)
- Run with: `pytest` or directly `python tests_*.py`

### Session Management
- Sessions stored in DB (`sessions` table), not in memory
- Cookie: `session_id` (httponly, 7-day max age)
- Auth dependency: `require_auth()` → checks DB session + block status

### Admin Panel Protection
- Middleware `admin_page_redirect_middleware` intercepts `/admin*` GET requests
- Non-auth users → redirect to `/login`
- Blocked users → redirect to `/account-blocked`
- Non-admin users → redirect to `/no-admin-access`
- POST/PUT/DELETE → returns JSON 401/403

### Key Patterns
- **Thread pools**: sync routes run in `run_in_threadpool` to avoid blocking async event loop
- **Lifespan**: `@asynccontextmanager` handles startup (DB init, CommunityManager thread, scheduler thread) and shutdown
- **CommunityManager**: runs in daemon thread, manages multiple VK communities via separate LongPoll loops
- **Scheduler**: runs in daemon thread, checks every 30 minutes for publishable posts

## Important Notes

- **Never commit `.env`** — it's in `.gitignore`
- **After `git pull`**: always run `pip install -r requirements.txt`
- **Verify installation**: `python -c "import httpx, fastapi, sqlalchemy, vk_api, bcrypt, apscheduler; print('OK')"`
- **Ollama models take ~9GB** (`qwen2.5:14b`) — check disk space with `df -h`
- **GigaChat SSL**: `GIGACHAT_VERIFY_SSL=false` by default (Sber certs have non-standard chain on Linux)
- **Tariff plans**: created automatically as "Бесплатный" (free) and "Про" (pro) on first startup
