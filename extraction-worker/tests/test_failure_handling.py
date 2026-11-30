"""
Failure handling: how errors are categorised, and what the worker does
with each category (see errors.py and worker.py's module docstring).

Unlike the storage tests, this imports the pipeline's real dependencies
(ollama, pypdfium2), because the point is to exercise the real ollama
client's error behaviour. No model server is needed: the client is
driven through an httpx MockTransport.
"""

import json
from datetime import datetime, timezone

import pytest

httpx = pytest.importorskip("httpx")
ollama = pytest.importorskip("ollama")

import db  # noqa: E402
import llm_extract  # noqa: E402
import worker  # noqa: E402
from errors import (  # noqa: E402
    ModelOutputError,
    ModelUnavailableError,
    TransientError,
)

GOOD_ANSWER = {"vendor_name": "Acme", "subtotal": 10.0, "tax": 0.0, "total": 10.0,
               "line_items": [{"description": "x", "amount": 10.0}],
               "invoice_date": "2026-01-01", "confidence": {"total": 0.9}}


def fake_ollama(monkeypatch, handler):
    """Point llm_extract at a fake Ollama whose responses `handler` decides."""
    client = ollama.Client(host="http://ollama.test", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(llm_extract, "_client", client)


def chat_reply(content: str) -> httpx.Response:
    return httpx.Response(200, json={
        "model": "mistral", "created_at": "2026-01-01T00:00:00Z", "done": True,
        "message": {"role": "assistant", "content": content},
    })


# ------------------------------------------------------ categorisation


@pytest.mark.parametrize(
    "handler, expected",
    [
        (lambda r: (_ for _ in ()).throw(httpx.ConnectError("refused")), ModelUnavailableError),
        (lambda r: httpx.Response(404, json={"error": "model 'mistral' not found"}), ModelUnavailableError),
        (lambda r: httpx.Response(500, json={"error": "runner crashed"}), TransientError),
        (lambda r: httpx.Response(429, json={"error": "busy"}), TransientError),
        (lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("slow")), TransientError),
        (lambda r: (_ for _ in ()).throw(httpx.RemoteProtocolError("dropped")), TransientError),
        (lambda r: chat_reply("I'm sorry, I can't do that."), ModelOutputError),
    ],
    ids=["refused", "not-pulled", "5xx", "429", "timeout", "dropped", "prose"],
)
def test_extract_invoice_categorises_failures(monkeypatch, handler, expected):
    fake_ollama(monkeypatch, handler)
    with pytest.raises(expected):
        llm_extract.extract_invoice("some invoice text")


def test_extract_invoice_returns_parsed_json(monkeypatch):
    fake_ollama(monkeypatch, lambda r: chat_reply(json.dumps(GOOD_ANSWER)))
    assert llm_extract.extract_invoice("text")["vendor_name"] == "Acme"


@pytest.mark.parametrize(
    "models, available",
    [(["mistral:latest"], True), (["llama3:8b"], False), ([], False)],
)
def test_check_model_requires_the_model_to_be_pulled(monkeypatch, models, available):
    fake_ollama(monkeypatch, lambda r: httpx.Response(
        200, json={"models": [{"model": m, "name": m} for m in models]}))
    ok, message = llm_extract.check_model()
    assert ok is available
    if not available:
        assert "ollama pull mistral" in message


def test_check_model_reports_ollama_not_running(monkeypatch):
    fake_ollama(monkeypatch, lambda r: (_ for _ in ()).throw(httpx.ConnectError("refused")))
    ok, message = llm_extract.check_model()
    assert ok is False
    assert "Can't reach Ollama" in message


# ------------------------------------------------- worker behaviour


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    """A throwaway database, no webhooks, and text extraction stubbed out."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    db.init_db()
    published = []
    monkeypatch.setattr(worker.events, "publish", lambda *args: published.append(args))
    monkeypatch.setattr(worker, "extract_text", lambda path: "invoice text")
    return published


def queue_one() -> dict:
    db.insert_document("doc-1", "a.pdf", "application/pdf", 1, "uploads/a.pdf")
    return dict(db.claim_next_document())


def record() -> dict:
    return dict(db.get_document("doc-1"))


def raise_(exc):
    def _raise(*args, **kwargs):
        raise exc
    return _raise


def test_model_unavailable_requeues_without_using_a_retry(pipeline, monkeypatch):
    monkeypatch.setattr(llm_extract, "extract_invoice", raise_(ModelUnavailableError("down")))
    with pytest.raises(ModelUnavailableError):
        worker.process_document(queue_one())

    doc = record()
    assert doc["status"] == "uploaded"
    assert doc["retry_count"] == 0
    assert doc["error"] is None
    assert pipeline == []  # no document.failed event: the document didn't fail


def test_transient_failure_schedules_a_retry_with_backoff(pipeline, monkeypatch):
    monkeypatch.setattr(llm_extract, "extract_invoice", raise_(TransientError("timed out")))
    worker.process_document(queue_one())  # returns normally: retry scheduled

    doc = record()
    assert doc["status"] == "uploaded"
    assert doc["retry_count"] == 1
    assert doc["error"] == "timed out"
    assert doc["error_kind"] == "transient"
    assert doc["next_attempt_at"] > datetime.now(timezone.utc).isoformat()
    # Waiting out its backoff, so not claimable yet.
    assert db.claim_next_document() is None


def test_transient_failure_gives_up_after_the_retry_limit(pipeline, monkeypatch):
    monkeypatch.setattr(llm_extract, "extract_invoice", raise_(TransientError("timed out")))
    document = queue_one()
    document["retry_count"] = worker.MAX_TRANSIENT_RETRIES

    with pytest.raises(TransientError):
        worker.process_document(document)

    doc = record()
    assert doc["status"] == "failed"
    assert doc["error_kind"] == "transient"
    assert "gave up" in doc["error"]
    assert pipeline[0][0] == "document.failed"


def test_unreadable_pdf_fails_immediately_as_bad_input(pipeline, monkeypatch):
    monkeypatch.setattr(worker, "extract_text", raise_(ValueError("not a PDF")))
    with pytest.raises(Exception):
        worker.process_document(queue_one())

    doc = record()
    assert doc["status"] == "failed"
    assert doc["error_kind"] == "bad_input"
    assert "not a PDF" in doc["error"]


def test_unparseable_model_output_fails_immediately(pipeline, monkeypatch):
    monkeypatch.setattr(llm_extract, "extract_invoice", raise_(ModelOutputError("prose")))
    with pytest.raises(ModelOutputError):
        worker.process_document(queue_one())
    assert record()["error_kind"] == "model_output"


def test_success_after_a_retry_clears_the_error(pipeline, monkeypatch):
    monkeypatch.setattr(llm_extract, "extract_invoice", raise_(TransientError("timed out")))
    document = queue_one()
    worker.process_document(document)

    monkeypatch.setattr(llm_extract, "extract_invoice", lambda text: GOOD_ANSWER)
    worker.process_document(dict(db.get_document("doc-1")))

    doc = record()
    assert doc["status"] in ("completed", "needs_review")
    assert doc["error"] is None and doc["error_kind"] is None
    assert doc["next_attempt_at"] is None


def test_manual_retry_resets_the_retry_budget(pipeline, monkeypatch):
    monkeypatch.setattr(llm_extract, "extract_invoice", raise_(TransientError("timed out")))
    document = queue_one()
    document["retry_count"] = worker.MAX_TRANSIENT_RETRIES
    with pytest.raises(TransientError):
        worker.process_document(document)

    db.requeue_document("doc-1")

    doc = record()
    assert doc["status"] == "uploaded"
    assert doc["retry_count"] == 0
    assert doc["error"] is None and doc["next_attempt_at"] is None
    assert db.claim_next_document()["id"] == "doc-1"


def test_retry_delay_backs_off_and_caps():
    delays = [worker.retry_delay(n) for n in range(10)]
    assert delays[0] == worker.RETRY_BASE_SECONDS
    assert delays[1] == 2 * delays[0]
    assert max(delays) == worker.RETRY_MAX_SECONDS


# -------------------------------------------------------------- /health


def test_health_reports_no_worker_then_model_status(pipeline):
    fastapi_testclient = pytest.importorskip("fastapi.testclient")
    import ingest

    client = fastapi_testclient.TestClient(ingest.app)

    body = client.get("/health").json()
    assert body["worker"]["alive"] is False
    assert body["model"]["available"] is None  # no worker, so no trustworthy report

    db.set_model_status(False, "Can't reach Ollama.")
    body = client.get("/health").json()
    assert body["worker"]["alive"] is True
    assert body["model"] == {
        "available": False,
        "message": "Can't reach Ollama.",
        "checked_at": body["model"]["checked_at"],
    }
