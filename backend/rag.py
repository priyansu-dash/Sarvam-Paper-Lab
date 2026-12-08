"""
Retrieval-augmented generation (RAG) for grounded Q&A.

Pipeline:
  1. chunk_markdown  — split the OCR Markdown into ~1,200-char, heading-aware chunks
                       with ~200 chars of overlap so no sentence is lost at a boundary.
  2. embed           — dense vectors from BAAI/bge-small-en-v1.5 via fastembed (ONNX, no
                       PyTorch, runs on CPU in the free-tier container). Swappable for tests.
  3. index_paper     — store chunks + vectors in `paper_chunks` (pgvector on Postgres,
                       packed float32 on SQLite).
  4. retrieve        — hybrid search: dense cosine similarity + lexical overlap, fused with
                       Reciprocal Rank Fusion; the opening chunk is always kept for orientation.

Everything is scoped to a single paper_id; callers must have checked ownership.
"""

from __future__ import annotations

import os
import re
import threading
from collections import Counter
from dataclasses import dataclass
from typing import Protocol

import numpy as np
from sqlalchemy import Float, delete, select, update

from db import SessionLocal, engine
from models import Paper, PaperChunk
from text_utils import _words

MODEL_NAME = "BAAI/bge-small-en-v1.5"
CHUNK_SIZE = 1200
CHUNK_OVERLAP = 200
TOP_K = 6
CANDIDATES = 20
RRF_K = 60

_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")


@dataclass
class Chunk:
    ord: int
    heading: str | None
    text: str


# --------------------------------------------------------------------------
# Chunking
# --------------------------------------------------------------------------
def _units(md: str) -> list[tuple[str | None, str]]:
    """(heading in force, paragraph) pairs; heading lines are kept as their own units."""
    out: list[tuple[str | None, str]] = []
    heading: str | None = None
    for block in re.split(r"\n\s*\n", md):
        lines: list[str] = []
        for line in block.splitlines():
            m = _HEADING.match(line)
            if m:
                if lines:
                    out.append((heading, "\n".join(lines).strip()))
                    lines = []
                heading = m.group(1).strip()[:255] or heading
            lines.append(line)
        para = "\n".join(lines).strip()
        if para:
            out.append((heading, para))
    return out


def _pieces(para: str, limit: int) -> list[str]:
    """Split an over-long paragraph at sentence (or, failing that, character) boundaries."""
    if len(para) <= limit:
        return [para]
    parts: list[str] = []
    cur = ""
    for sent in re.split(r"(?<=[.!?])\s+", para):
        while len(sent) > limit:
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(sent[:limit])
            sent = sent[limit:]
        if cur and len(cur) + 1 + len(sent) > limit:
            parts.append(cur)
            cur = sent
        else:
            cur = f"{cur} {sent}" if cur else sent
    if cur:
        parts.append(cur)
    return parts


def _tail(text: str, n: int) -> str:
    if len(text) <= n:
        return text
    t = text[-n:]
    sp = t.find(" ")
    return t[sp + 1:] if 0 <= sp < 40 else t


def chunk_markdown(md: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[Chunk]:
    """Pack paragraphs into chunks of at most `size` chars; each chunk after the first
    starts with the last ~`overlap` chars of the previous one."""
    md = (md or "").strip()
    if not md:
        return []
    budget = size - overlap
    chunks: list[Chunk] = []
    body = ""
    heading: str | None = None
    prefix = ""

    def flush() -> None:
        nonlocal body, prefix, heading
        if not body:
            return
        text = f"{prefix}\n\n{body}" if prefix else body
        chunks.append(Chunk(ord=len(chunks), heading=heading, text=text))
        prefix = _tail(text, overlap)
        body = ""
        heading = None

    for h, para in _units(md):
        for piece in _pieces(para, budget):
            if body and len(body) + 2 + len(piece) > budget:
                flush()
            if not body:
                heading = h
            body = f"{body}\n\n{piece}" if body else piece
    flush()
    return chunks


# --------------------------------------------------------------------------
# Embeddings
# --------------------------------------------------------------------------
class Embedder(Protocol):
    def embed_docs(self, texts: list[str]) -> list[list[float]]: ...
    def embed_query(self, text: str) -> list[float]: ...


class FastEmbedder:
    """bge-small via fastembed (ONNX Runtime). Model files come from FASTEMBED_CACHE_PATH,
    which the Docker image pre-populates so production never downloads at runtime."""

    def __init__(self) -> None:
        from fastembed import TextEmbedding
        # One thread + small batches keep peak RAM ~300 MB, inside a 512 MB free-tier instance.
        self._model = TextEmbedding(MODEL_NAME, cache_dir=os.getenv("FASTEMBED_CACHE_PATH") or None, threads=1)

    def embed_docs(self, texts: list[str]) -> list[list[float]]:
        return [v.tolist() for v in self._model.embed(texts, batch_size=4)]

    def embed_query(self, text: str) -> list[float]:
        return next(iter(self._model.query_embed(text))).tolist()


_embedder: Embedder | None = None
_lock = threading.Lock()


def set_embedder(e: Embedder | None) -> None:
    global _embedder
    _embedder = e


def get_embedder() -> Embedder:
    global _embedder
    if _embedder is None:
        with _lock:
            if _embedder is None:
                _embedder = FastEmbedder()
    return _embedder


# --------------------------------------------------------------------------
# Indexing
# --------------------------------------------------------------------------
def index_paper(paper_id: str, text: str) -> int:
    """(Re)build the paper's chunk index and mark it indexed. Sync: call via to_thread."""
    chunks = chunk_markdown(text)
    vectors = get_embedder().embed_docs([c.text for c in chunks]) if chunks else []
    with SessionLocal() as db:
        db.execute(delete(PaperChunk).where(PaperChunk.paper_id == paper_id))
        db.add_all(PaperChunk(paper_id=paper_id, ord=c.ord, heading=c.heading, text=c.text, embedding=v)
                   for c, v in zip(chunks, vectors, strict=True))
        db.execute(update(Paper).where(Paper.id == paper_id).values(indexed=True))
        db.commit()
    return len(chunks)


# --------------------------------------------------------------------------
# Retrieval
# --------------------------------------------------------------------------
def rrf(rankings: list[list[int]], k: int = RRF_K) -> list[int]:
    """Reciprocal Rank Fusion: score(d) = Σ 1 / (k + rank)."""
    scores: dict[int, float] = {}
    for ranking in rankings:
        for rank, item in enumerate(ranking, start=1):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank)
    return sorted(scores, key=lambda d: (-scores[d], d))


def _dense_ranking(paper_id: str, qvec: list[float], rows: list[PaperChunk]) -> list[int]:
    if engine.dialect.name == "postgresql":
        with SessionLocal() as db:
            dist = PaperChunk.embedding.op("<=>", return_type=Float)(qvec)
            return list(db.scalars(select(PaperChunk.ord).where(PaperChunk.paper_id == paper_id)
                                   .order_by(dist).limit(CANDIDATES)))
    m = np.asarray([r.embedding for r in rows], dtype=np.float32)
    q = np.asarray(qvec, dtype=np.float32)
    sims = (m @ q) / ((np.linalg.norm(m, axis=1) * np.linalg.norm(q)) + 1e-9)
    return [rows[i].ord for i in np.argsort(-sims)[:CANDIDATES]]


def _lexical_ranking(query: str, rows: list[PaperChunk]) -> list[int]:
    q = Counter(_words(query))
    if not q:
        return []
    scored = []
    for r in rows:
        wc = Counter(_words(r.text))
        s = sum(min(wc[w], 5) * qn for w, qn in q.items())
        if s > 0:
            scored.append((-s, r.ord))
    return [o for _, o in sorted(scored)[:CANDIDATES]]


def retrieve(paper_id: str, query: str, top_k: int = TOP_K) -> list[Chunk]:
    """Hybrid top-k chunks for `query`, plus the opening chunk, in document order."""
    with SessionLocal() as db:
        rows = list(db.scalars(select(PaperChunk).where(PaperChunk.paper_id == paper_id)))
    if not rows:
        return []
    by_ord = {r.ord: r for r in rows}
    dense = _dense_ranking(paper_id, get_embedder().embed_query(query), rows)
    chosen = set(rrf([dense, _lexical_ranking(query, rows)])[:top_k])
    chosen.add(min(by_ord))
    return [Chunk(o, by_ord[o].heading, by_ord[o].text) for o in sorted(chosen)]
