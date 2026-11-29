"""
Background worker -- drains the document queue.

Run as its own process, alongside the API:

    python3 worker.py

The API's job is now only to accept a file and record it. Everything
expensive -- text extraction, the LLM call, validation -- happens here,
out of the request path. That's the whole point of the split: a 15-second
LLM call has no business holding an HTTP connection open.

The "queue" is the documents table itself: rows with status 'uploaded'
are pending work (see db.claim_next_document). No broker to run.

Failures are handled according to whose fault they are (errors.py):
  - Model unavailable (Ollama down, model not pulled): the document goes
    back in the queue untouched and the worker stops claiming work,
    re-checking the model with backoff until it's back. An outage
    delays documents; it doesn't fail them.
  - Transient (timeout, 5xx): retried automatically with exponential
    backoff, up to MAX_TRANSIENT_RETRIES, then marked 'failed'.
  - Bad input, unusable model output, or anything unexpected: marked
    'failed' straight away. Retrying the same thing won't help.

Known limits, deliberately -- this is a single-machine dev worker:
  - Polling, not push. Idle workers wake up every POLL_INTERVAL seconds.
  - Crash recovery is time-based (reset_stale_processing), not a real
    lease.
"""

import json
import os
import signal
import sys
import threading
import time

import pypdfium2 as pdfium

import db
import events
import llm_extract
import storage
import validate
from errors import BadInputError, ModelUnavailableError, PipelineError, TransientError

POLL_INTERVAL = 2.0          # seconds to sleep when the queue is empty
STALE_SWEEP_INTERVAL = 60.0  # seconds between stale-job sweeps
HEARTBEAT_INTERVAL = 10.0    # seconds between "worker alive" writes (see db.heartbeat)

# Transient failures: retry after BASE, 2*BASE, 4*BASE, ... capped at MAX.
MAX_TRANSIENT_RETRIES = int(os.environ.get("MAX_TRANSIENT_RETRIES", "3"))
RETRY_BASE_SECONDS = float(os.environ.get("RETRY_BASE_SECONDS", "15"))
RETRY_MAX_SECONDS = 600.0

# While the model is down: re-check after MIN, doubling up to MAX. While
# it's up and the queue is idle, re-check every MODEL_RECHECK_SECONDS so
# /health notices an outage before the next upload does.
MODEL_CHECK_MIN_SECONDS = 5.0
MODEL_CHECK_MAX_SECONDS = 60.0
MODEL_RECHECK_SECONDS = 30.0

_shutdown = False


def _handle_signal(signum, frame):
    """
    Ask the loop to stop after the current document.

    Deliberately does not abort mid-job: a document interrupted between
    the LLM call and the DB write would be left in 'processing' with no
    result, which is exactly the state the stale sweeper exists to clean
    up. Finishing the current job avoids creating that mess in the first
    place.
    """
    global _shutdown
    _shutdown = True
    print("\n[worker] shutdown requested; finishing current document...", flush=True)


def extract_text(storage_path: str) -> str:
    """
    Pull the text layer out of a stored PDF.

    Goes through storage.read_document rather than open(): storage_path
    is an opaque handle, and under STORAGE_BACKEND=gcs it's a gs:// URI.
    pdfium works from bytes either way, so nothing below this line cares
    where the document actually lives.
    """
    file_bytes = storage.read_document(storage_path)

    pdf = pdfium.PdfDocument(file_bytes)
    try:
        page_texts = []
        for page in pdf:
            textpage = page.get_textpage()
            try:
                page_texts.append(textpage.get_text_range())
            finally:
                textpage.close()
            page.close()
        return "\n".join(page_texts)
    finally:
        pdf.close()


def retry_delay(retries_so_far: int) -> float:
    """Backoff before the next automatic retry: 15s, 30s, 60s, ... capped."""
    return min(RETRY_BASE_SECONDS * (2 ** retries_so_far), RETRY_MAX_SECONDS)


def _fail(document: dict, message: str, kind: str) -> None:
    db.update_document_status(document["id"], "failed", error=message, error_kind=kind)
    events.publish(
        "document.failed",
        document["id"],
        {"filename": document.get("filename"), "error": message, "error_kind": kind},
    )


def process_document(document: dict) -> None:
    """
    Run one document through the full pipeline: text -> LLM -> validation.

    How a failure is handled depends on its category (see the module
    docstring). ModelUnavailableError is re-raised after the document is
    put back in the queue, so the caller can pause. A document that ends
    up 'failed' also re-raises, so the caller can log it. A scheduled
    retry returns normally.

    The record keeps whatever raw_text we managed to extract (see
    db.update_document_status) -- that's the useful debugging artifact
    when an LLM call is what blew up.
    """
    document_id = document["id"]

    try:
        try:
            raw_text = extract_text(document["storage_path"])
        except Exception as e:
            raise BadInputError(f"Couldn't read the PDF: {e}") from e
        # Stay in 'processing' -- the document is still in flight, and
        # 'processing' is the only state the stale sweeper reclaims. A
        # separate 'text_extracted' status here would orphan the document
        # if the worker died during the LLM call below (the longest, most
        # crash-prone phase). Whether text extraction succeeded is
        # already visible from raw_text being non-null.
        db.update_document_status(document_id, "processing", raw_text=raw_text)

        extracted_data = llm_extract.extract_invoice(raw_text)
        validation_result = validate.validate_invoice(extracted_data)

        status = "needs_review" if validation_result.needs_review else "completed"
        db.update_document_extraction(
            document_id,
            status,
            json.dumps(extracted_data),
            validation_result.confidence,
            validation_result.needs_review,
        )
        print(
            f"[worker] {document_id} -> {status} "
            f"(confidence {validation_result.confidence:.2f})",
            flush=True,
        )

        # Announce the terminal state. Published after the DB write, so a
        # subscriber that immediately fetches the document sees the
        # finished record rather than racing it.
        events.publish(
            f"document.{status}",
            document_id,
            {
                "filename": document.get("filename"),
                "confidence": validation_result.confidence,
                "needs_review": validation_result.needs_review,
                "errors": validation_result.errors,
                "warnings": validation_result.warnings,
                "extracted_data": extracted_data,
            },
        )
    except ModelUnavailableError:
        # Not this document's fault: back in line, no retry used up.
        db.update_document_status(document_id, "uploaded")
        raise
    except TransientError as e:
        retries = document.get("retry_count") or 0
        if retries < MAX_TRANSIENT_RETRIES:
            delay = retry_delay(retries)
            db.schedule_retry(document_id, str(e), e.kind, delay)
            print(
                f"[worker] {document_id} transient failure ({e}); "
                f"retry {retries + 1}/{MAX_TRANSIENT_RETRIES} in {delay:.0f}s",
                flush=True,
            )
            return
        _fail(document, f"{e} (gave up after {retries + 1} attempts)", e.kind)
        raise
    except PipelineError as e:
        _fail(document, str(e), e.kind)
        raise
    except Exception as e:
        # Some exceptions stringify to "" -- fall back to the type name so
        # the record never says "failed" with no reason attached.
        _fail(document, str(e) or type(e).__name__, "unknown")
        raise


def _heartbeat_loop() -> None:
    """
    Runs on a daemon thread so the heartbeat keeps going during a long
    model call -- otherwise a slow document would look like a dead worker.
    """
    while not _shutdown:
        try:
            db.heartbeat()
        except Exception as e:  # never let a locked DB kill the thread
            print(f"[worker] heartbeat failed: {e}", flush=True)
        time.sleep(HEARTBEAT_INTERVAL)


class ModelGate:
    """
    Tracks whether the model is reachable, and when to check next.

    While it's down, checks back off from MODEL_CHECK_MIN_SECONDS to
    MODEL_CHECK_MAX_SECONDS, so a long outage costs one request a minute
    rather than one per poll.
    """

    def __init__(self) -> None:
        self.available = False
        self.next_check = 0.0
        self.backoff = MODEL_CHECK_MIN_SECONDS
        self.last_message: str | None = None

    def check(self) -> bool:
        ok, message = llm_extract.check_model()
        db.set_model_status(ok, message)
        self._record(ok, message)
        return ok

    def mark_down(self, message: str) -> None:
        db.set_model_status(False, message)
        self._record(False, message)

    def _record(self, ok: bool, message: str | None) -> None:
        now = time.monotonic()
        if ok:
            if not self.available:
                print(f"[worker] model '{llm_extract.MODEL}' is available", flush=True)
            self.backoff = MODEL_CHECK_MIN_SECONDS
            self.next_check = now + MODEL_RECHECK_SECONDS
        else:
            if self.available or message != self.last_message:
                print(f"[worker] model unavailable, pausing: {message}", flush=True)
            self.next_check = now + self.backoff
            self.backoff = min(self.backoff * 2, MODEL_CHECK_MAX_SECONDS)
        self.available = ok
        self.last_message = message

    def due(self) -> bool:
        return time.monotonic() >= self.next_check


def main() -> int:
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    db.init_db()

    # Anything left 'processing' from a previous run is orphaned -- no
    # worker is coming back for it. Requeue before taking new work.
    requeued = db.reset_stale_processing(older_than_minutes=0)
    if requeued:
        print(f"[worker] requeued {requeued} orphaned document(s)", flush=True)

    threading.Thread(target=_heartbeat_loop, daemon=True).start()
    model = ModelGate()

    print(f"[worker] polling every {POLL_INTERVAL}s; Ctrl-C to stop", flush=True)
    last_sweep = time.monotonic()

    while not _shutdown:
        # Don't claim anything while the model is down -- it would only
        # bounce straight back into the queue.
        if not model.available:
            if model.due():
                model.check()
            if not model.available:
                time.sleep(POLL_INTERVAL)
                continue

        document = db.claim_next_document()

        if document is None:
            if model.due():
                model.check()
            # Idle. Periodically reclaim jobs from workers that died
            # mid-flight (a different case from the startup sweep above:
            # here another worker may still be alive, hence the age
            # threshold rather than 0).
            if time.monotonic() - last_sweep > STALE_SWEEP_INTERVAL:
                reclaimed = db.reset_stale_processing()
                if reclaimed:
                    print(f"[worker] reclaimed {reclaimed} stale document(s)", flush=True)
                last_sweep = time.monotonic()

            time.sleep(POLL_INTERVAL)
            continue

        print(f"[worker] claimed {document['id']} ({document['filename']})", flush=True)
        try:
            process_document(dict(document))
        except ModelUnavailableError as e:
            model.mark_down(str(e))
        except Exception as e:
            # Keep the loop alive: one poisoned document shouldn't take
            # the worker down and stall everything behind it.
            print(f"[worker] FAILED {document['id']}: {e}", flush=True)

    print("[worker] stopped", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
