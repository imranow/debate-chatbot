"""Startup tests: is keyword search really on, and is it obvious when it is not?"""

import csv
import importlib.util
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from backend import main
from backend.rag import rag
from backend.rag.bm25_index import BM25Index

ROOT = Path(__file__).resolve().parents[2]
CSV = ROOT / "tests" / "fixtures" / "transcripts.csv"


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Settings pointing at an empty directory, with both APIs faked."""
    monkeypatch.setenv("PINECONE_API_KEY", "test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("BM25_INDEX_PATH", str(tmp_path / "data" / "bm25.pkl"))
    monkeypatch.setenv("CSV_PATH", str(tmp_path / "missing.csv"))
    for name in ("REQUIRE_BM25", "API_KEY", "ENABLE_KNOWLEDGE_GRAPH"):
        monkeypatch.delenv(name, raising=False)

    # Pinecone only ever finds row-2, so any other citation came from BM25.
    hit = SimpleNamespace(_id="row-2", _score=0.9, fields={"speech": "from pinecone"})
    pinecone = MagicMock()
    pinecone.search.return_value = SimpleNamespace(result=SimpleNamespace(hits=[hit]))
    llm = MagicMock()
    llm.messages.create = AsyncMock(
        return_value=SimpleNamespace(content=[SimpleNamespace(type="text", text="answer [1]")])
    )
    monkeypatch.setattr(main, "make_pinecone", lambda settings: (None, pinecone))
    monkeypatch.setattr(main, "make_anthropic", lambda settings: llm)
    rag._answer_cache.clear()
    yield tmp_path
    rag._answer_cache.clear()


def _build_index(env):
    BM25Index.from_csv(str(CSV)).save(str(env / "data" / "bm25.pkl"))


def _citation_ids(client):
    resp = client.post("/chat", json={"question": "stop and frisk"})
    assert resp.status_code == 200
    return {c["id"] for c in resp.json()["citations"]}


def test_with_index_chat_uses_keyword_search(env, monkeypatch):
    _build_index(env)
    monkeypatch.setenv("REQUIRE_BM25", "true")
    with TestClient(main.app) as client:
        assert client.get("/health").json() == {
            "status": "ok", "retrieval": "hybrid", "bm25_documents": 5,
        }
        assert {"row-2", "row-4"} <= _citation_ids(client)


def test_without_index_reports_semantic_only(env, caplog):
    with caplog.at_level(logging.ERROR), TestClient(main.app) as client:
        assert client.get("/health").json() == {
            "status": "ok", "retrieval": "semantic-only", "bm25_documents": 0,
        }
        assert _citation_ids(client) == {"row-2"}
    assert "KEYWORD SEARCH IS OFF" in caplog.text


def test_required_but_missing_refuses_to_start(env, monkeypatch):
    monkeypatch.setenv("REQUIRE_BM25", "true")
    with pytest.raises(RuntimeError, match="index not found.*refusing to start"):
        with TestClient(main.app):
            pass


def test_required_but_corrupt_refuses_to_start(env, monkeypatch):
    monkeypatch.setenv("REQUIRE_BM25", "true")
    path = env / "data" / "bm25.pkl"
    path.parent.mkdir()
    path.write_bytes(b"not a pickle")
    with pytest.raises(RuntimeError, match="could not be loaded.*refusing to start"):
        with TestClient(main.app):
            pass


def test_builds_from_csv_when_no_index_exists(env, monkeypatch):
    monkeypatch.setenv("CSV_PATH", str(CSV))
    with TestClient(main.app) as client:
        assert client.get("/health").json()["retrieval"] == "hybrid"
    assert (env / "data" / "bm25.pkl").exists()


def test_unwritable_index_path_still_uses_built_index(env, monkeypatch):
    monkeypatch.setenv("CSV_PATH", str(CSV))
    monkeypatch.setattr(BM25Index, "save", MagicMock(side_effect=OSError("read-only")))
    with TestClient(main.app) as client:
        assert client.get("/health").json()["retrieval"] == "hybrid"


def test_csv_without_speeches_is_rejected(tmp_path):
    path = tmp_path / "wrong.csv"
    path.write_text("a,b\n1,2\n")
    with pytest.raises(ValueError, match="No speeches found"):
        BM25Index.from_csv(str(path))


def test_row_ids_match_the_ones_ingested_into_pinecone():
    """RRF merges by ID, so row-N must be the same speech in both indexes."""
    spec = importlib.util.spec_from_file_location("ingest", ROOT / "scripts" / "ingest.py")
    ingest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ingest)

    pinecone = {r["_id"]: r["speech"] for r in ingest.iter_records(str(CSV), embed_field="chunk_text")}
    bm25 = {d.id: d.fields["speech"] for d in BM25Index.from_csv(str(CSV))._documents}
    assert pinecone == bm25
    with open(CSV, newline="") as f:
        assert len(bm25) == sum(1 for row in csv.DictReader(f) if row["speech"])
