# DECISIONS.md — Architectural and Implementation Decisions

This document records key design decisions and trade-offs made while building the Sarvam Research Paper Assistant.

---

## 1. REST Client via HTTPX vs. Sarvam Python SDK

- **Decision**: Implemented backend communication using asynchronous `httpx` with connection pooling rather than exclusively relying on the `sarvamai` SDK wrapper.
- **Rationale**:
  - The Sarvam live API contracts for Document AI digitise take `file` + `language` (not `output_format`), and read output from `GET /results` (JSON `documents[].pages[].content`, trying md/json/html/none), falling back to `GET /download-url` (presigned ZIP).
  - Native `httpx` client allows direct control over chunked HTTP streaming (`POST /text-to-speech/stream`), granular status code mapping, and configurable exponential backoff retry loops on HTTP 429 (rate limits) and 503 (service overloaded).

---

## 2. In-Memory PDF Chunking for Document Intelligence

- **Decision**: Created `backend/pdf_chunker.py` using `pypdf` to split uploaded PDFs into sequential chunks of $\le 10$ pages entirely in memory (`io.BytesIO`).
- **Rationale**:
  - Sarvam Doc AI enforces a strict 10-page maximum per submission (`400 invalid_request_error`).
  - Academic research papers routinely run from 12 to 50+ pages.
  - Processing chunks in memory avoids temporary file litter while retaining page indexes (`start_page_index`, `page_count`) to ensure extracted Markdown is stitched together in strict ascending page order.

---

## 3. Rate-Limiting and Async OCR Pipeline

- **Decision**:
  - `POST /api/upload` parses and splits the PDF, creates a paper entry, spawns a background asyncio task, and immediately returns HTTP 202 with `paper_id`.
  - Added an `asyncio.Semaphore(1)` and an enforced minimum delay of 6.0 seconds between Document AI job submissions.
  - The client polls `GET /api/papers/{paper_id}` every 2 seconds for chunk-by-chunk progress.
- **Rationale**:
  - Sarvam Doc AI is rate-limited to 10 requests per minute.
  - Document OCR is asynchronous; polling client-side prevents blocking HTTP request threads or tripping proxy/browser timeouts on long papers.

---

## 4. Dual TTS Strategy: Segmented REST vs. Streamed Audio

- **Decision**:
  - **Summary Read-Aloud**: Uses `POST /api/tts` (REST). Text is stripped of markdown/code, divided into sentence-bounded chunks $\le 2,400$ characters, synthesized via `bulbul:v4-flash` with bounded parallelism (semaphore of 3), base64-decoded, and joined into a single valid MP3 stream.
  - **Voice Q&A Spoken Answers**: Uses `POST /api/tts/stream` to issue a short-lived token ($TTL = 600s$), and proxies chunked audio via `GET /api/tts/stream/{token}` directly from Sarvam's streaming endpoint.
- **Rationale**:
  - Summaries are long ($>2,500$ characters) and benefit from full caching and seeking controls (`<audio controls>`).
  - Conversational Q&A answers need minimal time-to-first-byte latency; streaming delivers speech playback within milliseconds of LLM response completion.

---

## 5. Speech-to-Text Push-to-Talk and Audio Conditioning

- **Decision**:
  - Audio capture in the browser records via `MediaRecorder`, but on release decodes the audio and resamples it to 16 kHz mono 16-bit PCM WAV using `AudioContext` and `OfflineAudioContext`.
  - Enforced a client-side 30-second ring countdown timer with automatic stop.
  - Extracted technical terms, acronyms, and CamelCase identifiers from the paper are passed as `keyterms` (up to 50 terms) to `saaras:v4`.
- **Rationale**:
  - 16 kHz 16-bit PCM mono is Sarvam's recommended format for peak transcription accuracy.
  - Sync REST STT enforces a hard 30-second limit; client-side visual timer and auto-cutoff prevent failed uploads.
  - Technical terms in research papers (e.g., *FlashAttention*, *RoPE*, *BLEU*) are frequently misheard unless biased via `keyterms`.

---

## 6. Token Budgeting & Long Document Handling

- **Decision**:
  - For papers within the context budget ($<95,000$ tokens / $\approx 304,000$ chars), summarization runs in a single prompt with `max_tokens=8000` and `reasoning_effort="low"`.
  - For longer documents, a map-reduce pipeline splits the paper into 90,000-char blocks, extracts structured notes, and compiles the final summary.
  - For Q&A, `text_utils.select_relevant` scores chunks lexically (preserving the abstract/intro chunk) to keep the prompt well within context limits.
- **Rationale**:
  - Reasoning tokens in `sarvam-105b` count against `max_tokens` and are billed. Setting generous limits and lowering `reasoning_effort` prevents truncated or empty responses while ensuring deep comprehension.

---

## 7. Storage and Persistence

- **Decision**: Papers ("chats"), their Q&A messages and a credit usage log live in the database (`papers`, `messages`, `usage_events`), scoped to the owning user. SQLite locally, Postgres (Neon) in deployment.
- **Rationale**:
  - Free app hosts have ephemeral disks, so the earlier `data/papers/*.json` cache would be lost on every deploy.
  - Per-user scoping: every lookup filters by `owner_id`; other users' papers return 404 so their existence isn't revealed.
  - Chat history now persists, so a user can reopen any of their (max 5) chats.
  - OCR progress stays in memory (it changes every few seconds) and is written to the DB only on state changes; papers interrupted by a restart are marked failed on startup.

---

## 8. Security and Deployment

- **Decision**:
  - The API key exists only in `.env` (gitignored). Frontend never accesses or receives the key.
  - The FastAPI server serves frontend static assets directly from `/`, eliminating CORS issues and cross-origin complexity.

---

## 9. Database: SQLite for Development, Postgres (Neon) in Deployment

- **Decision**: SQLAlchemy 2 ORM with Alembic migrations. `DATABASE_URL` unset → SQLite file (`data/app.db`); set → Postgres. Deployment uses Neon's free tier: the app connects through the pooled endpoint, and migrations use `DATABASE_URL_DIRECT` (DDL should not go through PgBouncer).
- **Rationale**:
  - Postgres over MySQL: stronger transactional guarantees for credit accounting, JSON columns, and `pgvector` available if retrieval moves to embeddings.
  - SQLite keeps local dev and the test suite zero-setup; models avoid backend-specific types so one codebase runs on both.
  - Neon-specific settings: small pool, connection recycling (Neon scales to zero and drops idle connections), server-side prepared statements disabled for the pooler.
  - Migrations run automatically at startup; tests always use a throwaway SQLite DB and can never reach the configured Neon database.

---

## 10. Authentication: Own JWT Sessions, Not a Third-Party Auth Provider

- **Decision**: Username + password accounts. Passwords hashed with Argon2id. Sessions are short-lived (12 h) HS256 JWTs in an `HttpOnly; Secure; SameSite=Strict` cookie, not `localStorage`. The user row is re-loaded on every request.
- **Rationale**:
  - httpOnly cookies can't be read by page JavaScript, so an XSS bug can't steal a session; `SameSite=Strict` plus an `Origin` check blocks CSRF.
  - Re-loading the user per request means role changes and deletions take effect immediately, despite stateless tokens.
  - Usernames are restricted (`[a-z0-9_]{3,32}`, case-insensitive) for hygiene; passwords are **not** restricted beyond length (10–128), because limiting characters weakens passwords. SQL injection is prevented by parameterised queries, not input filtering.
  - Admins are created only through `create_admin.py`, never through the API.
  - No email: keeps the stack free of a mail provider. Password reset and Google OAuth are possible later additions.

---

## 11. Plans, Credits and Chat Limits

- **Decision**: Tiers live in `plans.py` (single source of truth). Free: 15 credits/day, OCR + summary + Q&A, 30-page cap. Pro: 40 credits/day, adds TTS and STT. Admin: unlimited. Costs: upload 3, summary 2 (cached summary free), question 1, TTS 1, STT 1. Max 5 chats per user.
- **Rationale**:
  - **Race-safe charging**: the daily reset and the limit check are each a single conditional `UPDATE … WHERE credits_used + cost <= limit`, so concurrent requests can't overspend (covered by a multi-threaded test).
  - **Lazy daily refill** at 00:00 UTC on the next request: no cron job or scheduler needed.
  - **Refunds**: credits are charged before calling Sarvam and refunded if the call fails (including background OCR failures), so users never pay for errors. Every charge and refund is recorded in `usage_events`.
  - **Chat limit**: enforced in the same transaction that creates the paper, with the user row locked (`SELECT … FOR UPDATE` on Postgres) so parallel uploads can't exceed it.
  - Feature locks in the UI are hints only; the server enforces every check.

---

## 12. Threat Model and Application Security

| Threat | Defence |
|---|---|
| **Prompt injection** (malicious question, or hidden instructions inside an uploaded PDF) | Input normalisation (strip zero-width / bidi / control chars); untrusted text fenced in `<paper>` / `<question>` / `<notes>` tags with tag break-out neutralised; system prompt declares fenced content to be data; per-request **canary token** in the system prompt, and any output containing it is withheld (and the credits refunded); injection-style phrasing logged for monitoring. Blast radius is limited: the model only ever sees the requesting user's own paper, and no secrets are in any prompt. |
| **SQL injection** | All queries via SQLAlchemy ORM / bound parameters, no string-built SQL. Inputs validated by Pydantic. Tests send classic payloads to login and every ID-taking route. |
| **Broken access control / IDOR** | Every paper query filters by `owner_id`; foreign IDs return 404. TTS stream tokens are bound to the user who created them. Admin role only grantable via CLI. |
| **Credential attacks** | Argon2id hashes; login rate limit (5/min/IP) and sign-up limit (5/h/IP); generic login errors plus a dummy hash check so timing doesn't reveal valid usernames. |
| **Session theft / CSRF** | JWT in an `HttpOnly; Secure; SameSite=Strict` cookie (unreadable by page JS); `Origin` check on state-changing requests. |
| **XSS** | Strict CSP (`script-src 'self'`, no inline scripts or styles); model output is HTML-escaped before the tiny Markdown renderer adds formatting; all other dynamic text uses `textContent`. |
| **Information leakage** | Unhandled errors return only a request ID (details stay in server logs); `/api/health` reveals nothing; key status is admin-only; OpenAPI docs disabled unless `ENABLE_DOCS=true`; API responses `Cache-Control: no-store`; the frontend contains no secrets (tested). Client-side JS is necessarily public, so all checks are enforced server-side. |
| **Clickjacking / sniffing** | `X-Frame-Options: DENY`, `frame-ancestors 'none'`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, HSTS over HTTPS. |
| **Malicious uploads** | Size checked before reading, `%PDF` magic-byte check, page cap per plan, filename reduced to a sanitised basename. |
| **Payment fraud / self-upgrade** | The role only changes in `payments.process_event()`, after an HMAC-verified event (timestamped, 5-min replay window, constant-time compare) for a pending session the user owns; events are idempotent on id. The demo endpoint goes through the same sign-and-verify path and can be turned off with `MOCK_PAYMENTS=false`. |
| **Cost abuse** | Daily credit limits charged atomically per request; voice features gated by plan. |

## 13. Mock Payments Shaped Like a Real Provider

**Decision:** Upgrades go checkout session → (mock) hosted page → signed webhook → role change, the same shape as Stripe/Razorpay, instead of a single "make me paid" endpoint.

- A `payments` row is created as `pending`; it only moves to `paid`/`failed` inside `process_event()`, which is reached only with a verified HMAC signature (`t=<unix>,v1=<hex>` over `"<t>.<body>"`).
- `/api/billing/mock/complete` plays the provider: it signs an event and runs it through `verify()` + `process_event()`, so the demo exercises the real path.
- Swapping in a real provider means: create their session in `create_checkout`, set `WEBHOOK_SECRET`, map their event types in `EVENT_TYPES`, and set `MOCK_PAYMENTS=false`.
- Admin pages manage Free/Pro only. Admin accounts can't be created, changed or demoted through the API (only `create_admin.py`), so a stolen admin session can't mint more admins.

## 14. Hosting: Render (Docker) + Neon, Behind a Trusted Proxy

**Decision:** Deploy the Docker image to Render's free tier with Neon Postgres, and trust the platform proxy's `X-Forwarded-*` headers (`FORWARDED_ALLOW_IPS="*"` in the image).

- One image for API + frontend keeps the same-origin setup (no CORS, cookies stay `SameSite=Strict`).
- All state is in Postgres, so the container's disk can be ephemeral.
- Without trusting the proxy, every client shares the proxy's IP (one global login rate limit) and requests look like `http` (no HSTS). Trusting all addresses is safe only because the container is reachable solely through the platform proxy; otherwise restrict it to the proxy's IP.
- Accepted trade-offs: single instance (in-memory rate limits, OCR queue, TTS tokens), cold starts after idle. Steps in `DEPLOYMENT.md`.


## 15. Retrieval-Augmented Q&A: Local Embeddings, pgvector, Hybrid Fusion

**Decision:** Answer questions with RAG: chunk each paper, embed chunks locally with `BAAI/bge-small-en-v1.5` via fastembed, store them in a `paper_chunks` table (`vector(384)` with pgvector on Postgres, packed float32 on SQLite), and retrieve with a hybrid of dense and lexical ranking merged by Reciprocal Rank Fusion (k = 60).

- **Why local fastembed:** ONNX Runtime instead of PyTorch keeps the image small enough for the free tier (~300 MB peak RAM with one thread and batches of 4), needs no extra API key, and keeps the app on the Sarvam stack. The model is baked into the Docker image so it never downloads at runtime. Rejected: a hosted embeddings API (extra secret, cost and dependency) and sentence-transformers + Chroma/FAISS (>1 GB image, likely out-of-memory, a second datastore).
- **Why hybrid:** dense vectors catch paraphrases; lexical overlap catches exact symbols, acronyms and variable names that small embedding models blur. RRF merges the two rankings without tuning score scales.
- **Always on:** every question goes through retrieval (top 6 chunks plus the opening chunk for orientation), so answers can cite numbered sources. Chunks are ~1,200 chars with 200 chars of overlap, split on Markdown headings so citations can name the section. OCR text has no reliable page markers, so citations show sections, not pages.
- **Background knowledge:** the model may answer related concepts the paper doesn't cover (e.g. the Navier–Stokes equations for a fluid-dynamics paper) from general knowledge, but must say so and never attribute it to the paper. Off-topic questions are steered back to the paper.
- **Failure handling:** indexing runs after OCR. If it fails, the paper is still usable: a warning is shown and Q&A falls back to the earlier keyword excerpt selector. Papers uploaded before this change are indexed lazily on their first question.
- **Scope:** retrieval is always filtered by the `paper_id` of a paper the user owns; chunks are deleted with the paper (FK cascade). No ANN index: a paper has at most a few hundred chunks, so an exact scan filtered by paper is fast.
