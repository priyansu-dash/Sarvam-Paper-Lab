"""Test setup: fresh SQLite DB per test session, no real Sarvam calls."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

# Must be set before the app modules are imported.
_TMP = tempfile.mkdtemp(prefix="paperlab-test-")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP}/test.db"
os.environ["DATABASE_URL_DIRECT"] = ""  # never fall through to a real (e.g. Neon) DB from .env
os.environ["JWT_SECRET"] = "test-secret-" + "x" * 40
os.environ["COOKIE_SECURE"] = "false"  # TestClient talks plain http://testserver
os.environ.setdefault("SARVAM_API_KEY", "test-key")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import auth  # noqa: E402
from db import Base, engine  # noqa: E402
from main import app  # noqa: E402


@pytest.fixture()
def client():
    with TestClient(app) as c:  # runs lifespan -> migrations
        yield c


@pytest.fixture(scope="session", autouse=True)
def _schema():
    import migrate
    migrate.upgrade_to_head()


@pytest.fixture(autouse=True)
def _clean_state():
    yield
    auth.login_limiter.reset()
    auth.register_limiter.reset()
    with engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(table.delete())


class FakeEmbedder:
    """Deterministic hashed bag-of-words vectors: no model download in tests."""

    def _vec(self, text: str) -> list[float]:
        import hashlib
        import math
        import re
        v = [0.0] * 384
        for w in re.findall(r"[a-z0-9]+", text.lower()):
            v[int(hashlib.sha256(w.encode()).hexdigest(), 16) % 384] += 1.0
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / n for x in v]

    def embed_docs(self, texts):
        return [self._vec(t) for t in texts]

    def embed_query(self, text):
        return self._vec(text)


@pytest.fixture(autouse=True)
def _fake_embedder():
    import rag
    rag.set_embedder(FakeEmbedder())
    yield
    rag.set_embedder(None)
