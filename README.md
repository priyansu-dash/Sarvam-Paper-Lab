# Sarvam Paper Lab — Research Paper Assistant

[![CI](https://github.com/priyansu-dash/Sarvam-Paper-Lab/actions/workflows/ci.yml/badge.svg)](https://github.com/priyansu-dash/Sarvam-Paper-Lab/actions/workflows/ci.yml)
[![Live demo](https://img.shields.io/badge/live%20demo-sarvam--paper--lab.onrender.com-46e3b7?logo=render&logoColor=white)](https://sarvam-paper-lab.onrender.com)

A web application powered by the **Sarvam AI** stack that allows users to ingest academic research papers, produce structured reasoning-driven summaries read aloud with Text-to-Speech, and interact via a conversational voice-enabled Q&A loop.

**Live demo: [sarvam-paper-lab.onrender.com](https://sarvam-paper-lab.onrender.com)** (create a free account to try it; payments are a clearly labelled mock, no card needed).

> Hosted on Render's free tier: if the app has been idle, the first load can take 30–60 seconds while it wakes up.

---

## Features

1. **Research Paper Summarizer**
   - **Any-Length PDF Support**: Automatic in-memory chunking into ≤10-page blocks to comply with Sarvam Document AI limits.
   - **Document Intelligence (Sarvam Vision)**: Asynchronous OCR extraction preserving reading order, headings, and formatting in Markdown.
   - **Reasoning Summarization (Sarvam-105B)**: Generates structured summaries (TL;DR, Problem, Method, Key Concepts, Findings, Limitations) using single-pass or map-reduce depending on paper length.
   - **High-Fidelity Read-Aloud (Bulbul:v4-flash)**: Sentence-bounded text chunking and multi-voice TTS synthesis.

2. **Voice-Enabled Q&A Bot for Concept Testing**
   - **Push-to-Talk Speech Capture (MediaRecorder)**: Browser captures microphone input, resamples to 16 kHz mono 16-bit PCM WAV in real time, with a 30-second ring indicator.
   - **Speech-to-Text (Saaras:v4)**: Accurate technical transcription enhanced with paper-derived keyterm biasing (`keyterms`).
   - **Retrieval-Augmented Generation (RAG)**: Each paper is split into heading-aware chunks (~1,200 chars, 200 overlap), embedded with `BAAI/bge-small-en-v1.5` (fastembed / ONNX, runs on CPU) and stored in Postgres with `pgvector`. Each question runs hybrid retrieval (dense cosine similarity + lexical overlap, merged with Reciprocal Rank Fusion), and the top passages go to the model as numbered excerpts.
   - **Cited, Grounded Answers (Sarvam-105B)**: Answers are grounded in the retrieved excerpts and cite them; a collapsible *Sources* row under each answer shows the passages used. Short conversational history is kept for follow-ups.
   - **Background Knowledge Beyond the Paper**: Students can ask about related concepts the paper doesn't cover, and the tutor answers from general knowledge instead of refusing. It says out loud that the answer goes beyond the paper, never attributes it to the authors, and ties it back to what the paper does. For example, asked "what is MPC, can it be used here?" about a quadruped waypoint-navigation paper that uses PID control, it explains model predictive control, notes the paper doesn't use it, and contrasts it with the authors' cascaded PID approach. Questions unrelated to the paper's subject are steered back to the paper.
   - **Low-Latency Spoken Responses (Bulbul streaming)**: Proxied chunked audio streaming for natural conversational tempo.

3. **Multi-User Platform**
   - **Accounts & Sessions**: Username + password sign-up, Argon2id hashing, JWT in an httpOnly cookie, rate-limited login.
   - **Saved Chats**: Each paper with its summary and Q&A history is persisted per user (max 5); reopen or delete any chat.
   - **Plans & Credits**: Free / Pro / Admin tiers with daily credit limits, Pro-only voice features, atomic charging and automatic refunds on failure.
   - **Database**: SQLAlchemy 2 + Alembic migrations; SQLite locally, Postgres (Neon) in deployment.

4. **Security**
   - Layered prompt-injection defences, ORM-only SQL, owner-scoped data access, strict CSP and security headers, no-leak error handling. Threat model in [DECISIONS.md §12](DECISIONS.md).

---

## Architecture

```
┌─────────────────────────────────┐           ┌─────────────────────────────────┐           ┌─────────────────────────┐
│       Frontend (Browser)        │   HTTP    │       FastAPI Backend           │  HTTPS    │       Sarvam AI API     │
│  - Login / sign-up              │ ────────► │  - Auth (JWT cookie, Argon2id)  │ ────────► │  - Document AI (OCR)    │
│  - Saved chats + credits meter  │           │  - Plans, credits, refunds      │           │  - Sarvam-105B (Chat)   │
│  - Pricing / mock checkout      │           │  - Mock payments, signed webhook│
│  - Admin dashboard              │           │  - Admin API (role-gated)       │
│  - Push-to-Talk (16kHz PCM WAV) │ ◄──────── │  - Prompt-injection guards      │ ◄──────── │  - Saaras:v4 (STT)      │
│  - Segmented OCR Progress       │           │  - PDF chunker, token budgets   │           │  - Bulbul:v4-flash (TTS)│
│  - Markdown & Audio Player      │           │  - Security headers, CSP        │           └─────────────────────────┘
└─────────────────────────────────┘           └───────────────┬─────────────────┘
                                                              │ SQLAlchemy (users, papers, paper_chunks
                                                              │ [pgvector], messages, usage_events,
                                                              ▼ payments) + Alembic
                                              ┌─────────────────────────────────┐
                                              │  Postgres (Neon) / SQLite (dev) │
                                              └─────────────────────────────────┘
```

> **Security Note:** The Sarvam API subscription key is stored only on the backend in `.env`. The frontend never accesses or exposes the secret.

---

## Repository Layout

All commands and file references are run from the project root directory:

```text
.env                      <- created from .env.example (gitignored)
.env.example
.gitignore
README.md  DECISIONS.md  SECURITY_TESTING.md  DEPLOYMENT.md
Dockerfile  docker-compose.yml  render.yaml
.github/workflows/ci.yml
backend/
  main.py                 routes, OCR pipeline, prompts
  auth.py                 accounts, password hashing, JWT cookie sessions, rate limits
  billing.py              credit charge / refund / daily refill
  payments.py             mock checkout + signed webhook (upgrades Free -> Pro)
  admin.py                admin API: users, roles, credit resets, usage, payments
  plans.py                tiers, feature access and credit costs
  paper_store.py          chats (papers + messages), owner-scoped
  db.py  models.py        SQLAlchemy engine + ORM models
  migrations/             Alembic migrations
  create_admin.py         admin bootstrap CLI
  security.py             prompt-injection guards, security headers, request IDs
  sarvam_client.py  pdf_chunker.py  text_utils.py
  tests/                  pytest suite
  smoke_test.py  test_integration.py
frontend/
  index.html  app.js  styles.css
  login.html  login.js
  pricing.html checkout.html admin.html (+ .js), site.js (shared helpers)
data/app.db               (local SQLite database when DATABASE_URL is unset)
```

---

## Quickstart & Setup

> **Note:** All commands must be run from the project root directory.

### 1. Prerequisites
- Python 3.11+
- A valid Sarvam AI API subscription key from the [Sarvam Dashboard](https://dashboard.sarvam.ai/).

### 2. Install Dependencies
```bash
pip install -r backend/requirements.txt
```

### 3. Configure Secrets
Create a `.env` file in the root directory:
```bash
cp .env.example .env
```
Edit `.env` and set your key and a session secret:
```env
SARVAM_API_KEY=your_actual_sarvam_api_key_here
JWT_SECRET=<output of: python -c "import secrets; print(secrets.token_urlsafe(48))">
```

Then create your admin account (admins can't be created through the API):
```bash
python backend/create_admin.py --username <you>
```
The database defaults to SQLite at `data/app.db`; migrations run automatically on startup
(or manually with `cd backend && alembic upgrade head`). Set `DATABASE_URL` to use Postgres.

### 4. Run the Smoke Test
Verify your credentials and connectivity across Chat, TTS, and STT:
```bash
python backend/smoke_test.py --all
```
Expected output:
```text
[*] Chat (sarvam-105b) ...
  [OK] The transformer architecture is a deep learning model...
[*] TTS (bulbul:v4-flash, REST) ...
  [OK] 130,580 bytes of WAV audio
[*] STT (saaras:v4) on that audio ...
  [OK] transcript: 'Hello, the Sarvam research assistant is working.' (en-IN)
```

---

## Running the Application

From the project root, start the backend server (which also serves the frontend from the same origin):
```bash
python backend/main.py
```
Or with Uvicorn:
```bash
uvicorn backend.main:app --host 127.0.0.1 --port 8000
```

Open your browser and navigate to:
```
http://127.0.0.1:8000
```
You'll be redirected to `/login.html` to sign in or create an account.

### With Docker (app + Postgres)
```bash
docker compose up --build            # http://localhost:8000
docker compose exec app python create_admin.py --username admin
docker compose down                  # add -v to also delete the database volume
```
Secrets (`SARVAM_API_KEY`, `JWT_SECRET`) are read from `.env`; Compose points `DATABASE_URL` at its own Postgres. Migrations run automatically on startup. The image runs as a non-root user and logs one JSON object per line (`LOG_FORMAT=json`), each tagged with the request ID that is also returned in the `X-Request-ID` header.

### Deploying

See **[DEPLOYMENT.md](DEPLOYMENT.md)**: Render (Docker, HTTPS) + Neon (Postgres), step by step, including the environment variables, creating the admin account, running behind a proxy and free-tier caveats. `render.yaml` lets Render set the service up from the repo.

### Tests and lint
```bash
pip install -r backend/requirements-dev.txt
cd backend
ruff check .
python -m pytest
```
CI (`.github/workflows/ci.yml`) runs on every push and PR: ruff + pytest; all migrations up/down/up on a real Postgres plus `alembic check` (models and migrations in sync); and a Docker build with a container health check.

---

## API Reference

| Endpoint | Method | Description |
|---|---|---|
| `/api/auth/register` | POST | Create an account (username + password), starts a session |
| `/api/auth/login` | POST | Sign in; sets an httpOnly session cookie (rate-limited) |
| `/api/auth/logout` | POST | Clear the session cookie |
| `/api/auth/me` | GET | Current user and role |
| `/api/health` | GET | Liveness check (public, reveals nothing) |
| `/api/status` | GET | Model names; API-key status for admins only |
| `/api/upload` | POST | Upload PDF; splits into ≤10-page chunks and begins async OCR |
| `/api/papers/{paper_id}` | GET | Polls OCR progress, chunk status, and text preview |
| `/api/summarize` | POST | Generates structured Markdown summary via Sarvam-105B |
| `/api/tts` | POST | Synthesizes full summary audio using `bulbul:v4-flash` |
| `/api/tts/stream` | POST | Generates a short-lived token for low-latency streaming TTS |
| `/api/tts/stream/{token}` | GET | Audio streaming endpoint for Q&A spoken replies |
| `/api/transcribe` | POST | Transcribes audio via `saaras:v4` with paper keyterm biasing |
| `/api/ask` | POST | RAG Q&A: hybrid retrieval over the paper's chunks, cited answer via Sarvam-105B (returns `answer`, `sources`) |
| `/api/papers/{paper_id}/reset` | POST | Resets conversational memory for a paper |
| `/api/chats` | GET | Your chats (max 5) |
| `/api/chats/{paper_id}` | GET / DELETE | Reopen a chat with its summary and history, or delete it |
| `/api/me/usage` | GET | Plan, credits remaining, recent usage |
| `/api/plans` | GET | Public tier catalogue (with prices) |
| `/api/billing/checkout` | POST | Start a (mock) checkout session for Pro |
| `/api/billing/checkout/{id}` | GET | Your checkout session's status |
| `/api/billing/mock/complete` | POST | Demo only: simulate the provider (success / failure) via a signed event |
| `/api/billing/webhook` | POST | Provider webhook; HMAC-signed (`X-Webhook-Signature`), idempotent, no cookie |
| `/api/billing/cancel` | POST | Downgrade Pro to Free |
| `/api/admin/stats` · `/users` · `/usage` · `/payments` | GET | Admin only: overview and listings |
| `/api/admin/users/{id}` | PATCH | Admin only: set role `free` / `paid` (admins can't be changed here) |
| `/api/admin/users/{id}/reset-credits` | POST | Admin only: refill a user's credits |

All routes except `/api/health`, `/api/plans`, `/api/auth/*` and `/api/billing/webhook` (signature-authenticated) require a signed-in session.

Pages: `/pricing.html` (plans, upgrade, cancel), `/checkout.html` (mock payment, clearly labelled demo), `/admin.html` (admins only).

### Security

See the threat model in [DECISIONS.md §12](DECISIONS.md): prompt-injection defences (input normalisation, fenced untrusted text, canary tripwire), ORM-only SQL, owner-scoped data, Argon2id + httpOnly JWT cookies, strict CSP and security headers, and no-leak error handling. Covered by `backend/tests/test_security.py`; manual browser checks in [SECURITY_TESTING.md](SECURITY_TESTING.md).

### Plans and credits

| | Free | Pro | Admin |
|---|---|---|---|
| Credits per day (refill 00:00 UTC) | 15 | 40 | unlimited |
| Upload + OCR / summary / Q&A | ✓ | ✓ | ✓ |
| Read-aloud (TTS) and voice questions (STT) | — | ✓ | ✓ |
| Max pages per paper | 30 | — | — |
| Saved chats | 5 | 5 | 5 |

Costs: upload + OCR 3, summary 2 (free when cached), question 1, TTS 1, STT 1.
Credits are charged atomically and refunded automatically if the upstream call fails.

---

## Keyboard Shortcuts

- <kbd>Space</kbd> (Hold): Push-to-talk voice question.
- <kbd>S</kbd>: Trigger summary generation once a paper is ingested.
