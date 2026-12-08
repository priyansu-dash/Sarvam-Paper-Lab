"""
FastAPI backend for the Sarvam Research Paper Assistant.

Browser -> this backend -> Sarvam API. The API key lives only in the server env.

Routes
  GET  /api/health                 liveness only (public)
  GET  /api/status                 model names; key status for admins
  POST /api/upload                 PDF -> starts chunked OCR in background -> {paper_id,...}
  GET  /api/papers/{paper_id}      OCR progress / result (preview when ready)
  POST /api/summarize              {paper_id | text} -> structured summary
  POST /api/tts                    {text,...} -> audio/mpeg (REST, chunked <=2500 chars)
  POST /api/tts/stream             {text,...} -> {stream_url} (short-lived token)
  GET  /api/tts/stream/{token}     streamed audio/mpeg proxied from Sarvam
  POST /api/transcribe             audio (<=30s) -> {transcript, language_code}
  POST /api/ask                    {paper_id, question} -> grounded {answer}
  POST /api/papers/{paper_id}/reset clear the chat's Q&A history
  GET  /api/chats                  the user's chats (max 5 per user)
  GET  /api/chats/{paper_id}       one chat with summary + message history
  DELETE /api/chats/{paper_id}     delete a chat (frees a slot)
  GET  /api/me/usage               plan, credits left, recent usage
  GET  /api/plans                  public tier catalogue
  /api/auth/*                      register / login / logout / me (see auth.py)

Every /api route except /api/health and /api/auth/* requires a logged-in session.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import secrets
import sys
import time
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Any

# Ensure backend directory is in sys.path so sibling imports always resolve
_BACKEND_DIR = Path(__file__).resolve().parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

import admin
import auth
import billing
import migrate
import paper_store
import payments
import pdf_chunker
import plans
import rag
import sarvam_client as sarvam
import security
import text_utils
from models import Role, User
from plans import Feature

security.configure_logging(os.getenv("LOG_FORMAT", "text").lower(), os.getenv("LOG_LEVEL", "INFO").upper())
log = logging.getLogger("app")

# Interactive API docs expose the full API surface; off unless explicitly enabled.
ENABLE_DOCS = os.getenv("ENABLE_DOCS", "false").lower() == "true"

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "50"))
MAX_AUDIO_MB = 10
MAX_AUDIO_SECONDS = 30

# LLM context budgeting (sarvam-105b = 128K tokens). Leave room for output + reasoning.
SINGLE_PASS_TOKEN_BUDGET = 95_000
SINGLE_PASS_CHAR_BUDGET = int(SINGLE_PASS_TOKEN_BUDGET * text_utils.CHARS_PER_TOKEN)
MAP_CHUNK_CHARS = 90_000
QA_CHAR_BUDGET = SINGLE_PASS_CHAR_BUDGET

# One OCR pipeline at a time: Doc AI is rate-limited to 10 req/min.
OCR_SEMAPHORE = asyncio.Semaphore(1)
OCR_MIN_GAP_SECONDS = 6.0
OCR_POLL_SECONDS = 5.0
OCR_CHUNK_TIMEOUT = 900.0
_bg_tasks: set[asyncio.Task] = set()


@asynccontextmanager
async def lifespan(_: FastAPI):
    key = os.getenv("SARVAM_API_KEY", "").strip()
    if not key or key == "your_key_here":
        log.warning("SARVAM_API_KEY is not set — copy .env.example to .env and add your key.")
    auth.jwt_secret()  # fail fast if JWT_SECRET is missing/weak
    migrate.upgrade_to_head()
    n = await asyncio.to_thread(paper_store.fail_interrupted)
    if n:
        log.warning("Marked %d paper(s) interrupted by the last restart as failed.", n)
    yield
    await sarvam.aclose()


app = FastAPI(
    title="Sarvam Research Assistant", lifespan=lifespan,
    docs_url="/docs" if ENABLE_DOCS else None, redoc_url=None,
    openapi_url="/openapi.json" if ENABLE_DOCS else None,
)
app.include_router(auth.router)
app.include_router(payments.router)
app.include_router(admin.router)

# Injected into every protected route.
CurrentUser = Depends(auth.current_user)


@app.middleware("http")
async def _origin_check(request: Request, call_next):
    if request.url.path.startswith("/api/") and not auth.origin_allowed(request):
        return error_json(403, "bad_origin", "Cross-origin request blocked.")
    return await call_next(request)


app.add_middleware(security.SecurityMiddleware)  # outermost: request ID + security headers


# --------------------------------------------------------------------------
# Error handling — one consistent JSON shape, never leaks secrets/stack traces
# --------------------------------------------------------------------------
def error_json(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


def _client_status(upstream: int) -> int:
    if upstream in (400, 413, 422):
        return 400
    if upstream == 404:
        return 404
    if upstream == 409:
        return 409
    if upstream == 429:
        return 429
    if upstream == 504:
        return 504
    if upstream == 500:
        return 500
    return 502  # 402/403/5xx upstream -> bad gateway


@app.exception_handler(sarvam.SarvamError)
async def _sarvam_error(_: Request, exc: sarvam.SarvamError):
    log.error("Sarvam error %s (%s): %s", exc.status, exc.code, exc.message)
    return error_json(_client_status(exc.status), exc.code, exc.message)


@app.exception_handler(StarletteHTTPException)
async def _http_error(_: Request, exc: StarletteHTTPException):
    detail = exc.detail
    if isinstance(detail, dict):
        resp = error_json(exc.status_code, detail.get("code", "error"), detail.get("message", ""))
    else:
        resp = error_json(exc.status_code, "http_error", str(detail))
    for k, v in (getattr(exc, "headers", None) or {}).items():  # e.g. Retry-After
        resp.headers[k] = v
    return resp


@app.exception_handler(RequestValidationError)
async def _validation_error(_: Request, exc: RequestValidationError):
    first = exc.errors()[0] if exc.errors() else {}
    loc = ".".join(str(p) for p in first.get("loc", []) if p != "body")
    return error_json(422, "invalid_request", f"{loc}: {first.get('msg', 'invalid input')}".strip(": "))


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception):
    # Full details go to the server log only; the client gets a reference ID to quote.
    rid = getattr(request.state, "request_id", "-")
    log.error("Unhandled error [%s]", rid, exc_info=exc)
    resp = error_json(500, "internal_error", f"Something went wrong on the server (ref {rid}).")
    resp.headers["X-Request-ID"] = rid
    return resp


def fail(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


async def get_owned_paper(paper_id: str, user: User):
    """404 (not 403) for other users' papers, so their existence isn't revealed."""
    paper = await asyncio.to_thread(paper_store.get, paper_id, user.id)
    if paper is None:
        raise fail(404, "paper_not_found", "Unknown paper_id. Upload the paper again.")
    return paper


async def require_ready_paper(paper_id: str, user: User):
    paper = await get_owned_paper(paper_id, user)
    if paper.state != "ready":
        raise fail(409, "paper_not_ready", f"Paper is not ready yet (state: {paper.state}).")
    return paper


@asynccontextmanager
async def spend(user: User, feature: str):
    """Charge credits for `feature`; refund them if the work inside the block fails."""
    cost = await asyncio.to_thread(billing.charge, user, feature)
    try:
        yield
    except BaseException:
        await asyncio.to_thread(billing.refund, user.id, feature, cost)
        raise


# --------------------------------------------------------------------------
# Health
# --------------------------------------------------------------------------
@app.get("/api/health")
async def health():
    return {"ok": True}


@app.get("/api/status")
async def status(user: User = CurrentUser):
    out: dict[str, Any] = {
        "models": {"chat": sarvam.CHAT_MODEL, "stt": sarvam.STT_MODEL, "tts": sarvam.TTS_MODEL}}
    if user.role == Role.admin:  # server configuration is admin-only information
        key = os.getenv("SARVAM_API_KEY", "").strip()
        out["key_configured"] = bool(key and key != "your_key_here")
    return out


# --------------------------------------------------------------------------
# Phase 2 — Upload + chunked OCR (Document Intelligence)
# --------------------------------------------------------------------------
@app.post("/api/upload", status_code=202)
async def upload(file: UploadFile = File(...), user: User = CurrentUser):
    plan = billing.require_feature(user, Feature.UPLOAD)
    if (file.size or 0) > MAX_UPLOAD_MB * 1024 * 1024:
        raise fail(413, "file_too_large", f"PDF exceeds the {MAX_UPLOAD_MB} MB limit.")
    name = security.clean_question(Path(file.filename or "paper.pdf").name)[:200] or "paper.pdf"
    if not (name.lower().endswith(".pdf") or file.content_type == "application/pdf"):
        raise fail(400, "unsupported_file", "Please upload a PDF file.")

    data = await file.read()
    if not data:
        raise fail(400, "empty_file", "The uploaded file is empty.")
    if len(data) > MAX_UPLOAD_MB * 1024 * 1024:
        raise fail(413, "file_too_large", f"PDF exceeds the {MAX_UPLOAD_MB} MB limit.")
    if not data.startswith(b"%PDF"):
        raise fail(400, "unsupported_file", "That file does not look like a valid PDF.")

    try:
        chunks = pdf_chunker.split_pdf(data)
    except pdf_chunker.PdfChunkError as exc:
        raise fail(400, "bad_pdf", str(exc)) from None

    page_count = sum(c[2] for c in chunks)
    if plan.max_pages is not None and page_count > plan.max_pages:
        raise fail(413, "page_limit",
                   f"This paper has {page_count} pages; the {plan.name} plan allows up to {plan.max_pages}. "
                   "Upgrade to Pro for longer papers.")

    try:
        paper = await asyncio.to_thread(
            paper_store.create, user.id, name, page_count, len(chunks), plan.max_chats)
    except paper_store.ChatLimitReached:
        raise fail(409, "chat_limit_reached",
                   f"You already have {plan.max_chats} chats. Delete one to upload a new paper.") from None
    try:
        cost = await asyncio.to_thread(billing.charge, user, Feature.UPLOAD)
    except HTTPException:
        await asyncio.to_thread(paper_store.delete_paper, paper.id, user.id)
        raise

    _live[paper.id] = {"stage": paper.stage, "chunks_done": 0}
    task = asyncio.create_task(_run_ocr(paper.id, paper.filename, chunks, user.id, cost))
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    log.info("Paper %s: %d pages -> %d chunk(s)", paper.id, page_count, len(chunks))
    return paper_store.public(paper)


# OCR progress is kept in memory (it changes every few seconds) and persisted on state changes.
_live: dict[str, dict[str, Any]] = {}


@app.get("/api/papers/{paper_id}")
async def paper_status(paper_id: str, user: User = CurrentUser):
    paper = await get_owned_paper(paper_id, user)
    out = paper_store.public(paper)
    if paper.state in ("queued", "processing") and paper.id in _live:
        out.update(_live[paper.id])
    return out


async def _run_ocr(paper_id: str, filename: str, chunks: list[tuple[bytes, int, int]],
                   user_id: int, cost: int) -> None:
    """Sequentially OCR each <=10-page chunk and re-assemble Markdown in page order.
    Results are written to the DB; if OCR fails entirely the upload credits are refunded."""
    live = _live.setdefault(paper_id, {"stage": "Waiting for OCR slot", "chunks_done": 0})
    warnings: list[str] = []
    save = partial(asyncio.to_thread, paper_store.update_fields, paper_id)
    async with OCR_SEMAPHORE:
        await save(state="processing")
        parts: list[tuple[int, str]] = []
        failed_chunks = 0
        last_create = 0.0
        try:
            for idx, (chunk_bytes, start, count) in enumerate(chunks):
                first, last = start + 1, start + count
                label = f"pages {first}–{last}"

                # Space out job creation to respect the 10 req/min limit.
                gap = OCR_MIN_GAP_SECONDS - (time.monotonic() - last_create)
                if gap > 0 and idx > 0:
                    await asyncio.sleep(gap)
                last_create = time.monotonic()

                live["stage"] = f"Uploading chunk {idx + 1}/{len(chunks)} ({label})"
                fname = f"{Path(filename).stem}_p{first}-{last}.pdf"
                job_id = await sarvam.digitise_create(chunk_bytes, fname, language="en-IN")

                def progress(st: dict[str, Any], i=idx, lbl=label):
                    u = st.get("usage") or {}
                    done, total = u.get("pages_processed"), u.get("pages_total")
                    extra = f" · {done}/{total} pages" if total else ""
                    live["stage"] = f"OCR chunk {i + 1}/{len(chunks)} ({lbl}) · {st.get('status', '…')}{extra}"

                status = await sarvam.digitise_wait(job_id, poll_interval=OCR_POLL_SECONDS,
                                                    timeout=OCR_CHUNK_TIMEOUT, on_progress=progress)
                st = (status.get("status") or "").lower()
                if st in ("failed", "rejected"):
                    failed_chunks += 1
                    warnings.append(f"OCR {st} for {label}; those pages are missing.")
                    parts.append((start, f"\n\n> [Pages {first}–{last} could not be extracted]\n\n"))
                    log.warning("Paper %s chunk %d %s", paper_id, idx, st)
                else:
                    md, _ = await sarvam.digitise_results_markdown(job_id)
                    if st == "partially_completed":
                        u = status.get("usage") or {}
                        warnings.append(
                            f"OCR partially completed for {label} "
                            f"({u.get('pages_failed', '?')} page(s) failed).")
                        log.warning("Paper %s chunk %d partially completed", paper_id, idx)
                    parts.append((start, md))
                live["chunks_done"] = idx + 1

            if failed_chunks == len(chunks):
                raise sarvam.SarvamError(502, "ocr_failed", "OCR failed for every page of the document.")

            parts.sort(key=lambda p: p[0])  # ascending page order
            text = "\n\n".join(p[1].strip() for p in parts if p[1].strip())
            if not text.strip():
                raise sarvam.SarvamError(502, "ocr_empty", "OCR finished but returned no text.")

            live["stage"] = "Indexing for search"
            indexed = await _index(paper_id, text)
            if not indexed:
                warnings.append(INDEX_WARNING)
            await save(text=text, keyterms=text_utils.extract_keyterms(text), warnings=warnings,
                       chunks_done=len(chunks), state="ready", stage="Ready")
            log.info("Paper %s ready: %d chars", paper_id, len(text))
        except Exception as exc:
            if isinstance(exc, sarvam.SarvamError):
                error = {"code": exc.code, "message": exc.message}
                log.error("Paper %s OCR failed: %s", paper_id, exc.message)
            else:
                error = {"code": "internal_error", "message": "OCR pipeline crashed on the server."}
                log.exception("Paper %s OCR crashed: %s", paper_id, exc)
            try:
                await save(state="failed", stage="Failed", error=error, warnings=warnings)
                await asyncio.to_thread(billing.refund, user_id, Feature.UPLOAD, cost)
            except Exception:
                log.exception("Paper %s: could not record OCR failure", paper_id)
        finally:
            _live.pop(paper_id, None)


# --------------------------------------------------------------------------
# Phase 1 — Summarisation (Sarvam-105B), map-reduce for long papers
# --------------------------------------------------------------------------
SUMMARY_SYSTEM = (
    "You are an expert research explainer. You read academic papers and explain them clearly "
    "to a technically literate reader. Use only information present in the provided paper text; "
    "never invent results, numbers, or citations. If something is not stated, say so."
)

SUMMARY_FORMAT = """Produce a structured Markdown summary with exactly these sections:

## TL;DR
Two or three sentences capturing the paper's core contribution.

## Problem
What problem is addressed and why it matters.

## Method
How the authors approach it — architecture, algorithm, data, or experimental setup.

## Key Concepts
A bulleted list of the important concepts/terms, each with a one-line plain-English explanation.

## Findings
The main results, including key numbers where the paper reports them.

## Limitations & Open Questions
Stated limitations, plus any obvious caveats.

Be precise and concise. Do not include a preamble before the first heading."""


class SummarizeIn(BaseModel):
    paper_id: str | None = None
    text: str | None = Field(default=None, max_length=2_000_000)
    force: bool = False


@app.post("/api/summarize")
async def summarize(body: SummarizeIn, user: User = CurrentUser):
    paper = None
    if body.paper_id:
        paper = await require_ready_paper(body.paper_id, user)
        if paper.summary and not body.force:
            return {"summary": paper.summary, "cached": True, "strategy": "cached"}
        text = paper.text
    elif body.text and body.text.strip():
        text = security.clean_text(body.text)
    else:
        raise fail(400, "missing_input", "Provide either paper_id or text.")

    async with spend(user, Feature.SUMMARIZE):
        if len(text) <= SINGLE_PASS_CHAR_BUDGET:
            strategy = "single-pass"
            summary = await _summarize_once(text)
        else:
            strategy = "map-reduce"
            summary = await _summarize_map_reduce(text)

    if paper:
        await asyncio.to_thread(paper_store.update_fields, paper.id, summary=summary)
    return {"summary": summary, "cached": False, "strategy": strategy}


async def _summarize_once(text: str) -> str:
    canary = security.new_canary()
    res = await sarvam.chat(
        [
            {"role": "system", "content": security.with_canary(SUMMARY_SYSTEM, canary)},
            {"role": "user", "content": f"{security.fence('paper', text)}\n\n{SUMMARY_FORMAT}"},
        ],
        max_tokens=8000,
        reasoning_effort="low",
    )
    return _guard(_ensure_content(res, "summary"), canary)


async def _summarize_map_reduce(text: str) -> str:
    parts = text_utils.split_text(text, MAP_CHUNK_CHARS)
    log.info("Map-reduce summary over %d parts", len(parts))
    canary = security.new_canary()
    system = security.with_canary(SUMMARY_SYSTEM, canary)
    notes: list[str] = []
    for i, part in enumerate(parts, 1):
        res = await sarvam.chat(
            [
                {"role": "system", "content": system},
                {"role": "user", "content":
                    f"This is part {i} of {len(parts)} of a research paper.\n\n{security.fence('paper', part)}\n\n"
                    "Write detailed bullet-point notes on this part: problem statements, methods, definitions "
                    "of key concepts, reported results with numbers, and stated limitations. Notes only."},
            ],
            max_tokens=3000,
            reasoning_effort=None,
        )
        notes.append(f"### Notes on part {i}\n{_guard(_ensure_content(res, 'notes'), canary)}")
    combined = "\n\n".join(notes)
    res = await sarvam.chat(
        [
            {"role": "system", "content": system},
            {"role": "user", "content":
                "Below are section-by-section notes covering an entire research paper.\n\n"
                f"{security.fence('notes', combined)}\n\n{SUMMARY_FORMAT}"},
        ],
        max_tokens=8000,
        reasoning_effort="low",
    )
    return _guard(_ensure_content(res, "summary"), canary)


def _guard(output: str, canary: str) -> str:
    """Withhold output that leaks the system prompt (prompt-injection tripwire)."""
    if security.leaked(output, canary):
        log.warning("Canary leaked in model output; response withheld (likely prompt injection).")
        raise fail(422, "unsafe_output",
                   "The response was blocked because the document or question tried to manipulate the assistant.")
    return output


def _ensure_content(res: dict[str, Any], what: str) -> str:
    content = res.get("content") or ""
    if not content:
        # Reasoning tokens can exhaust max_tokens and leave empty content (§7.5).
        raise sarvam.SarvamError(502, "empty_completion",
                                 f"The model returned no {what} (finish_reason={res.get('finish_reason')}). Try again.")
    if res.get("finish_reason") == "length":
        content += "\n\n*(Output truncated at the token limit.)*"
    return content


# --------------------------------------------------------------------------
# Phase 3 — Text-to-Speech
# --------------------------------------------------------------------------
class TTSIn(BaseModel):
    text: str = Field(..., min_length=1, max_length=60_000)
    language_code: str = "en-IN"
    speaker: str = sarvam.TTS_DEFAULT_SPEAKER
    pace: float = Field(default=1.0, ge=0.5, le=2.0)


@app.post("/api/tts")
async def tts(body: TTSIn, user: User = CurrentUser):
    """REST TTS. Long text is split at sentence boundaries into <=2500-char calls; the decoded
    MP3 segments are concatenated (MP3 frames concatenate cleanly) and returned as audio/mpeg."""
    prose = text_utils.strip_markdown(body.text)
    if not prose:
        raise fail(400, "empty_text", "Nothing to speak after cleaning the text.")
    pieces = text_utils.split_for_tts(prose, max_chars=sarvam.TTS_REST_MAX_CHARS - 100)

    sem = asyncio.Semaphore(3)

    async def one(piece: str) -> bytes:
        async with sem:
            b64 = await sarvam.tts_rest(piece, language_code=body.language_code,
                                        speaker=body.speaker, codec="mp3", pace=body.pace)
            return base64.b64decode(b64)  # REST returns base64 — must decode (§7.6)

    async with spend(user, Feature.TTS):
        segments = await asyncio.gather(*(one(p) for p in pieces))
    audio = b"".join(segments)
    return Response(content=audio, media_type="audio/mpeg",
                    headers={"X-TTS-Segments": str(len(pieces)), "Cache-Control": "no-store"})


# Short-lived tokens so a plain <audio src> GET can stream progressively.
_stream_tokens: dict[str, tuple[float, dict[str, Any]]] = {}
STREAM_TOKEN_TTL = 600


@app.post("/api/tts/stream")
async def tts_stream_create(body: TTSIn, user: User = CurrentUser):
    billing.require_feature(user, Feature.TTS)
    prose = text_utils.strip_markdown(body.text)
    if not prose:
        raise fail(400, "empty_text", "Nothing to speak after cleaning the text.")
    now = time.time()
    for k in [k for k, (ts, _) in _stream_tokens.items() if now - ts > STREAM_TOKEN_TTL]:
        _stream_tokens.pop(k, None)
    await asyncio.to_thread(billing.charge, user, Feature.TTS)
    token = secrets.token_urlsafe(16)
    _stream_tokens[token] = (now, {
        "user_id": user.id,  # a token only plays for the user who paid for it
        "text": prose[: sarvam.TTS_STREAM_MAX_CHARS],
        "language_code": body.language_code,
        "speaker": body.speaker,
        "pace": body.pace,
    })
    return {"stream_url": f"/api/tts/stream/{token}", "truncated": len(prose) > sarvam.TTS_STREAM_MAX_CHARS}


@app.get("/api/tts/stream/{token}")
async def tts_stream_play(token: str, user: User = CurrentUser):
    entry = _stream_tokens.get(token)
    if not entry or time.time() - entry[0] > STREAM_TOKEN_TTL or entry[1]["user_id"] != user.id:
        raise fail(404, "stream_expired", "Audio stream link expired.")
    params = entry[1]
    gen = sarvam.tts_stream(params["text"], language_code=params["language_code"],
                            speaker=params["speaker"], pace=params["pace"], codec="mp3")
    # Pull the first chunk eagerly so upstream errors become proper JSON errors.
    try:
        first = await gen.__anext__()
    except StopAsyncIteration:
        raise fail(502, "empty_audio", "Sarvam returned no audio.") from None

    async def body():
        yield first
        async for chunk in gen:
            yield chunk

    return StreamingResponse(body(), media_type="audio/mpeg", headers={"Cache-Control": "no-store"})


# --------------------------------------------------------------------------
# Phase 4 — Speech-to-Text
# --------------------------------------------------------------------------
@app.post("/api/transcribe")
async def transcribe(file: UploadFile = File(...), paper_id: str | None = Form(default=None),
                     user: User = CurrentUser):
    billing.require_feature(user, Feature.TRANSCRIBE)
    audio = await file.read()
    if not audio:
        raise fail(400, "empty_audio", "No audio received.")
    if len(audio) > MAX_AUDIO_MB * 1024 * 1024:
        raise fail(413, "audio_too_large", "Audio file is too large.")

    ctype = file.content_type or "audio/wav"
    duration = _wav_duration(audio)
    if duration is not None and duration > MAX_AUDIO_SECONDS + 0.5:
        raise fail(400, "audio_too_long",
                   f"Recording is {duration:.0f}s; the limit is {MAX_AUDIO_SECONDS}s. Ask a shorter question.")

    keyterms: list[str] = []
    if paper_id:
        paper = await asyncio.to_thread(paper_store.get, paper_id, user.id)
        if paper and paper.state == "ready":
            keyterms = paper.keyterms or []

    async with spend(user, Feature.TRANSCRIBE):
        res = await sarvam.transcribe(audio, file.filename or "question.wav", ctype, keyterms=keyterms)
    if not res["transcript"].strip():
        raise fail(422, "no_speech", "Couldn't hear a question — try speaking closer to the mic.")
    return {**res, "duration": duration}


def _wav_duration(data: bytes) -> float | None:
    """Duration of a PCM WAV from its header, or None if not a parseable WAV."""
    if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return None
    try:
        pos = 12
        byte_rate = None
        while pos + 8 <= len(data):
            cid = data[pos:pos + 4]
            size = int.from_bytes(data[pos + 4:pos + 8], "little")
            if cid == b"fmt ":
                byte_rate = int.from_bytes(data[pos + 16:pos + 20], "little")
            elif cid == b"data" and byte_rate:
                return min(size, len(data) - pos - 8) / byte_rate
            pos += 8 + size + (size & 1)
    except Exception:  # noqa: BLE001
        return None
    return None


# --------------------------------------------------------------------------
# Phase 5 — Grounded Q&A
# --------------------------------------------------------------------------
QA_SYSTEM = (
    "You are a voice tutor helping a student test their understanding of ONE research paper. "
    "The paper is inside <paper> tags, given as numbered excerpts like [1], [2] retrieved for this "
    "question, and the student's question is inside <question> tags. "
    "Ground your answer in the excerpts whenever they cover the question. "
    "If the question is about background or a related concept the paper does not cover directly "
    "(for example a standard equation, method or theory from the same field), answer it from your own "
    "general knowledge, say clearly that this part goes beyond the paper (e.g. \"The paper doesn't derive "
    "this, but in general...\"), and connect it back to what the paper does where you can. "
    "Never present general knowledge as a claim made by the paper. "
    "If the question has nothing to do with the paper's subject, politely steer back to the paper. "
    "Your answer will be read aloud, so: reply in 2 to 5 short, natural spoken sentences; no Markdown, "
    "no bullet points, no tables, no LaTeX; spell out symbols in words. "
    "If the student states their own understanding, tell them whether it is correct and gently fix mistakes. "
    "If you used any excerpts, end with their numbers in the form (sources 1, 3); "
    "if you answered only from general knowledge, add no sources."
)

QA_MAX_TOKENS = 6000        # shared by hidden reasoning tokens and the short spoken answer
QA_RETRY_MAX_TOKENS = 1500  # no-reasoning retry: the answer alone
INDEX_WARNING = "Search index could not be built; Q&A uses keyword matching."
SNIPPET_CHARS = 300
_SOURCE_MARKER = re.compile(r"\s*\(\s*sources?\b[^()]*\)\s*\.?\s*$", re.IGNORECASE)


async def _index(paper_id: str, text: str) -> bool:
    """Build the paper's RAG index; on failure log and return False (Q&A falls back to keywords)."""
    try:
        await asyncio.to_thread(rag.index_paper, paper_id, text)
        return True
    except Exception:
        log.exception("Indexing failed for paper %s", paper_id)
        return False


def _excerpts(chunks: list[rag.Chunk]) -> str:
    return "\n\n".join(f"[{n}] (Section: {c.heading or 'Excerpt'})\n{c.text}"
                       for n, c in enumerate(chunks, start=1))


def _sources(chunks: list[rag.Chunk]) -> list[dict[str, Any]]:
    out = []
    for n, c in enumerate(chunks, start=1):
        snip = " ".join(c.text.split())
        if len(snip) > SNIPPET_CHARS:
            snip = snip[:SNIPPET_CHARS - 1].rstrip() + "…"
        out.append({"n": n, "heading": c.heading or "Excerpt", "snippet": snip})
    return out


class AskIn(BaseModel):
    paper_id: str
    question: str = Field(..., min_length=1, max_length=2000)
    reset_history: bool = False


@app.post("/api/ask")
async def ask(body: AskIn, user: User = CurrentUser):
    question = security.clean_question(body.question)
    if not question:
        raise fail(400, "empty_question", "Ask a question.")
    if security.looks_like_injection(question):
        log.warning("Possible prompt injection in question from user %s", user.id)
    paper = await require_ready_paper(body.paper_id, user)
    if body.reset_history:
        await asyncio.to_thread(paper_store.clear_history, paper.id)

    indexed = paper.indexed or await _index(paper.id, paper.text)  # lazy index for older papers
    chunks = await asyncio.to_thread(rag.retrieve, paper.id, question) if indexed else []
    if chunks:
        context, partial = _excerpts(chunks), True
    else:  # index unavailable: keyword fallback over the raw text
        context = text_utils.select_relevant(paper.text, question, QA_CHAR_BUDGET)
        partial = len(context) < len(paper.text)
    canary = security.new_canary()

    messages = [
        {"role": "system", "content": security.with_canary(QA_SYSTEM, canary)},
        {"role": "user", "content":
            f"Here is the paper{' (most relevant excerpts)' if partial else ''}:\n{security.fence('paper', context)}"},
        {"role": "assistant", "content": "I've read the paper. Ask me anything about it."},
    ]
    for m in await asyncio.to_thread(paper_store.history, paper.id, 8):  # short memory for follow-ups
        messages.append(m if m["role"] == "assistant" else
                        {"role": "user", "content": security.fence("question", m["content"])})
    messages.append({"role": "user", "content": security.fence("question", question)})

    async with spend(user, Feature.ASK):
        res = await sarvam.chat(messages, max_tokens=QA_MAX_TOKENS, reasoning_effort="low", temperature=0.3)
        if not res.get("content"):
            # Open-ended questions can spend the whole budget on reasoning tokens and leave no
            # answer: retry once without reasoning so the student gets a reply, not an error.
            log.warning("Empty Q&A completion (finish_reason=%s); retrying without reasoning",
                        res.get("finish_reason"))
            res = await sarvam.chat(messages, max_tokens=QA_RETRY_MAX_TOKENS, reasoning_effort=None,
                                    temperature=0.3)
        answer = _guard(_ensure_content(res, "answer"), canary)
    answer = _SOURCE_MARKER.sub("", answer).strip() or answer

    await asyncio.to_thread(paper_store.add_turn, paper.id, question, answer)
    return {"answer": answer, "used_excerpts": partial, "sources": _sources(chunks)}


@app.post("/api/papers/{paper_id}/reset")
async def reset_history(paper_id: str, user: User = CurrentUser):
    paper = await get_owned_paper(paper_id, user)
    await asyncio.to_thread(paper_store.clear_history, paper.id)
    return {"ok": True}


# --------------------------------------------------------------------------
# Chats (max plans.MAX_CHATS per user), usage, plans
# --------------------------------------------------------------------------
@app.get("/api/chats")
async def list_chats(user: User = CurrentUser):
    chats = await asyncio.to_thread(paper_store.list_for, user.id)
    return {"chats": chats, "max_chats": plans.plan_for(user.role).max_chats}


@app.get("/api/chats/{paper_id}")
async def get_chat(paper_id: str, user: User = CurrentUser):
    paper = await get_owned_paper(paper_id, user)
    out = paper_store.public(paper)
    out["summary"] = paper.summary
    out["messages"] = await asyncio.to_thread(paper_store.history, paper.id)
    return out


@app.delete("/api/chats/{paper_id}")
async def delete_chat(paper_id: str, user: User = CurrentUser):
    if not await asyncio.to_thread(paper_store.delete_paper, paper_id, user.id):
        raise fail(404, "paper_not_found", "Unknown paper_id.")
    return {"ok": True}


@app.get("/api/me/usage")
async def my_usage(user: User = CurrentUser):
    return await asyncio.to_thread(billing.usage, user)


@app.get("/api/plans")
async def list_plans():
    return {"plans": plans.public_catalog(), "costs": plans.COSTS}


# --------------------------------------------------------------------------
# Frontend (served from the same origin -> no CORS, key never in the browser)
# --------------------------------------------------------------------------
if FRONTEND_DIR.exists():
    app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "8000")), reload=False)
