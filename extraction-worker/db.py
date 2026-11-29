"""
Ingestion record storage — plain sqlite3, no ORM, on purpose.

The whole point of this file is that you can see every SQL statement
that runs. No hidden magic, no session objects, no migrations framework.
Once you're comfortable with what's happening here, swapping in
SQLAlchemy (or Postgres later, per the build plan) will make a lot more
sense because you'll know what it's doing *for* you.

Two tables: `documents`, one row per uploaded file, tracking it through
the ingestion pipeline; and `worker_status`, a single row the worker
keeps current so the API can report whether the pipeline is actually
able to make progress (see set_model_status).

    id             TEXT PRIMARY KEY  -- uuid4, generated at upload time
    filename       TEXT              -- original filename from the client
    content_type   TEXT              -- MIME type reported by the client
    size_bytes     INTEGER
    storage_path   TEXT              -- where the raw PDF lives on disk
    status         TEXT              -- 'uploaded'     queued, waiting for a worker
                                     -- 'processing'   a worker owns it (the only
                                     --                in-flight state, and the only one
                                     --                the stale sweeper reclaims)
                                     -- 'needs_review' | 'completed' | 'failed'  terminal
    raw_text       TEXT              -- nullable; filled in during processing. Non-null
                                     --   means text extraction succeeded, which is why
                                     --   there's no separate 'text_extracted' status.
    extracted_data TEXT              -- nullable; JSON string, the LLM's structured output
                                     --   (see llm_extract.extract_invoice)
    confidence     REAL              -- nullable; 0.0-1.0, from validate.validate_invoice
    needs_review   INTEGER           -- nullable; 0/1, from validate.validate_invoice
    reviewed_data  TEXT              -- nullable; JSON string, the human-corrected version.
                                     --   Kept separate from extracted_data on purpose: the
                                     --   diff between them is the signal for tuning prompts.
    reviewed_at    TEXT              -- nullable; ISO 8601, when a human submitted corrections
    error          TEXT              -- nullable; why the last run failed. Set while status
                                     --   is 'failed', or while 'uploaded' and waiting to
                                     --   retry; any other status change clears it.
    error_kind     TEXT              -- nullable; category of that failure (see errors.py):
                                     --   'transient' | 'bad_input' | 'model_output' | 'unknown'
    retry_count    INTEGER           -- automatic retries used after transient failures.
                                     --   Reset by a manual retry.
    next_attempt_at TEXT             -- nullable; ISO 8601. A queued document isn't claimed
                                     --   before this time (retry backoff).
    created_at     TEXT              -- ISO 8601 timestamp
    updated_at     TEXT              -- ISO 8601 timestamp
"""

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Overridable so a deployment can point both the API and the worker at a
# shared volume instead of the source tree.
DB_PATH = Path(os.environ.get("INGEST_DB_PATH", Path(__file__).parent / "ingestion.db"))


def get_connection() -> sqlite3.Connection:
    """
    Open a connection to the sqlite file, creating it if it doesn't exist.

    Caller is responsible for closing it -- prefer the transaction()
    helper below, which handles commit and close for you.
    """
    conn = sqlite3.connect(DB_PATH)

    # Rows come back dict-like instead of as bare tuples.
    conn.row_factory = sqlite3.Row

    return conn


@contextmanager
def transaction():
    """
    Open a connection, commit on success, roll back on error, and always
    close.

    `with sqlite3.connect(...)` commits but does NOT close the
    connection -- fine in a short-lived request handler where refcounting
    cleans up, but a long-running worker polling in a loop would leak a
    connection per iteration. Hence this.
    """
    conn = get_connection()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_db() -> None:
    """Create the documents table if it doesn't already exist."""
    with transaction() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS documents (
                id TEXT PRIMARY KEY,
                filename TEXT,
                content_type TEXT,
                size_bytes INTEGER,
                storage_path TEXT,
                status TEXT,
                raw_text TEXT,
                extracted_data TEXT,
                confidence REAL,
                needs_review INTEGER,
                reviewed_data TEXT,
                reviewed_at TEXT,
                error TEXT,
                error_kind TEXT,
                retry_count INTEGER NOT NULL DEFAULT 0,
                next_attempt_at TEXT,
                created_at TEXT,
                updated_at TEXT
            )
            """
        )

        # CREATE TABLE IF NOT EXISTS won't add columns to a database
        # created before they existed, so add any that are missing.
        added_later = {
            "error": "TEXT",
            "error_kind": "TEXT",
            "retry_count": "INTEGER NOT NULL DEFAULT 0",
            "next_attempt_at": "TEXT",
        }
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(documents)")}
        for column, ddl in added_later.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE documents ADD COLUMN {column} {ddl}")

        # Single row (id is pinned to 1). One worker per database is the
        # supported setup; with several, this reflects whichever wrote last.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS worker_status (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                model_available INTEGER,
                model_message TEXT,
                checked_at TEXT,
                heartbeat_at TEXT
            )
            """
        )


def insert_document(
    id: str,
    filename: str,
    content_type: str,
    size_bytes: int,
    storage_path: str,
) -> None:
    """
    Insert a new row when a file is first uploaded.

    Status starts as 'uploaded' -- which is also what puts the document
    in the work queue (see claim_next_document). raw_text starts NULL.

    Parameterized INSERT: never build SQL with f-strings/% and
    user-supplied values, that's how SQL injection happens.
    """
    now = datetime.now(timezone.utc).isoformat()
    with transaction() as conn:
        conn.execute(
            """
            INSERT INTO documents (id, filename, content_type, size_bytes, storage_path, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                id,
                filename,
                content_type,
                size_bytes,
                storage_path,
                "uploaded",
                now,
                now,
            ),
        )


def update_document_status(
    id: str,
    status: str,
    raw_text: str | None = None,
    error: str | None = None,
    error_kind: str | None = None,
) -> None:
    """
    Update a row's status (and optionally raw_text) as it moves through
    the pipeline. Also bumps updated_at.

    error and error_kind are always written: pass them when marking a
    document "failed", and every other transition clears them, so a stale
    failure message never sits next to a healthy status.

    raw_text is only written when the caller actually supplies it. A
    status-only update (e.g. marking a document "failed") must not wipe
    text that was already extracted -- that's exactly the text you want
    when debugging the failure.

    Note the f-string here builds the *column list*, never a value --
    every user-supplied value still goes through a ? placeholder.
    """
    sets = ["status = ?", "updated_at = ?", "error = ?", "error_kind = ?"]
    values = [status, datetime.now(timezone.utc).isoformat(), error, error_kind]

    if raw_text is not None:
        sets.append("raw_text = ?")
        values.append(raw_text)

    values.append(id)

    with transaction() as conn:
        conn.execute(
            f"UPDATE documents SET {', '.join(sets)} WHERE id = ?",
            values,
        )


def update_document_extraction(
    id: str,
    status: str,
    extracted_data: str,
    confidence: float,
    needs_review: bool,
) -> None:
    """
    Record the result of running llm_extract + validate against a
    document's raw_text, and move the record to its final status.

    status is "needs_review" or "completed", decided by the caller from
    validation_result.needs_review.

    extracted_data is a JSON string (json.dumps(...)), not a dict --
    sqlite3 has no native JSON column type. needs_review is a bool in
    Python but stores as 0/1, so get_document() hands it back as an int.
    """
    with transaction() as conn:
        conn.execute(
            """
            UPDATE documents
            SET status = ?, extracted_data = ?, confidence = ?, needs_review = ?, updated_at = ?,
                error = NULL, error_kind = NULL, next_attempt_at = NULL
            WHERE id = ?
            """,
            (
                status,
                extracted_data,
                confidence,
                int(needs_review),
                datetime.now(timezone.utc).isoformat(),
                id,
            ),
        )


def claim_next_document() -> sqlite3.Row | None:
    """
    Atomically claim the oldest queued document for processing, or return
    None if the queue is empty.

    The claim is a single UPDATE ... RETURNING, which matters: SQLite
    serializes writers, so two workers racing on the same row can't both
    win. A naive "SELECT then UPDATE" would let both read 'uploaded'
    before either wrote 'processing', and the document would be
    extracted twice.

    This is the whole queue. The `status` column *is* the work list --
    no broker, no separate queue table. Swapping in Pub/Sub later changes
    where job IDs come from, not the shape of the worker.

    A document waiting out a retry backoff (next_attempt_at in the
    future) is skipped, so it doesn't block the documents behind it.
    Timestamps are all UTC isoformat(), so string comparison is time order.
    """
    now = datetime.now(timezone.utc).isoformat()
    with transaction() as conn:
        cursor = conn.execute(
            """
            UPDATE documents
            SET status = 'processing', updated_at = ?
            WHERE id = (
                SELECT id FROM documents
                WHERE status = 'uploaded'
                  AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                ORDER BY created_at
                LIMIT 1
            )
            RETURNING *
            """,
            (now, now),
        )
        return cursor.fetchone()


def schedule_retry(id: str, error: str, error_kind: str, delay_seconds: float) -> None:
    """
    Put a document back in the queue after a transient failure, to be
    picked up no sooner than delay_seconds from now.

    Uses up one automatic retry. The error stays on the record while it
    waits, so the UI can show why it's waiting.
    """
    now = datetime.now(timezone.utc)
    with transaction() as conn:
        conn.execute(
            """
            UPDATE documents
            SET status = 'uploaded', retry_count = retry_count + 1, next_attempt_at = ?,
                error = ?, error_kind = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                (now + timedelta(seconds=delay_seconds)).isoformat(),
                error,
                error_kind,
                now.isoformat(),
                id,
            ),
        )


def requeue_document(id: str) -> None:
    """
    Manual retry: back to the front of the line with a fresh retry
    budget. A person asking for a retry has presumably fixed something.
    """
    with transaction() as conn:
        conn.execute(
            """
            UPDATE documents
            SET status = 'uploaded', retry_count = 0, next_attempt_at = NULL,
                error = NULL, error_kind = NULL, updated_at = ?
            WHERE id = ?
            """,
            (datetime.now(timezone.utc).isoformat(), id),
        )


def reset_stale_processing(older_than_minutes: int = 15) -> int:
    """
    Return documents stuck in 'processing' back to 'uploaded' so they get
    picked up again. Returns how many were reset.

    Needed because a claim is not a lease: if the worker dies mid-job
    (crash, restart, Ctrl-C), its row stays 'processing' forever and no
    one retries it. Run this at worker startup and periodically.

    The age threshold is what keeps this from stealing jobs out from
    under a worker that's simply still busy -- so it must comfortably
    exceed the slowest realistic run (the LLM call is ~15s here, so
    minutes of headroom is plenty).
    """
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=older_than_minutes)
    with transaction() as conn:
        cursor = conn.execute(
            """
            UPDATE documents
            SET status = 'uploaded', updated_at = ?
            WHERE status = 'processing' AND updated_at < ?
            """,
            (datetime.now(timezone.utc).isoformat(), cutoff.isoformat()),
        )
        return cursor.rowcount


def list_documents(needs_review: bool | None = None, limit: int = 100) -> list[sqlite3.Row]:
    """
    List document records, newest first. Pass needs_review=True to get
    just the human-review queue.

    raw_text and extracted_data are deliberately excluded -- a list view
    doesn't need the full document text, and pulling it for every row
    makes the queue endpoint needlessly heavy.
    """
    sql = """
        SELECT id, filename, size_bytes, status, confidence, needs_review,
               reviewed_at, error, error_kind, retry_count, next_attempt_at,
               created_at, updated_at
        FROM documents
    """
    values: list = []

    if needs_review is not None:
        sql += " WHERE needs_review = ?"
        values.append(int(needs_review))

    sql += " ORDER BY created_at DESC LIMIT ?"
    values.append(limit)

    with transaction() as conn:
        return conn.execute(sql, values).fetchall()


def save_review(id: str, reviewed_data: str) -> None:
    """
    Record a reviewer's corrections and close the loop on a document.

    Sets status to 'completed' and clears needs_review -- a document a
    human has looked at is done by definition. extracted_data is left
    untouched so the original LLM output stays available for comparison.
    """
    now = datetime.now(timezone.utc).isoformat()
    with transaction() as conn:
        conn.execute(
            """
            UPDATE documents
            SET reviewed_data = ?, reviewed_at = ?, status = ?, needs_review = ?, updated_at = ?
            WHERE id = ?
            """,
            (reviewed_data, now, "completed", 0, now, id),
        )


def get_document(id: str) -> sqlite3.Row | None:
    """Fetch one document record by id, or None if it doesn't exist."""
    with transaction() as conn:
        cursor = conn.execute(
            """
            SELECT * FROM documents WHERE id = ?
            """,
            (id,),
        )
        return cursor.fetchone()


def set_model_status(available: bool, message: str | None) -> None:
    """Record the worker's latest check of whether the model is reachable."""
    now = datetime.now(timezone.utc).isoformat()
    with transaction() as conn:
        conn.execute(
            """
            INSERT INTO worker_status (id, model_available, model_message, checked_at, heartbeat_at)
            VALUES (1, ?, ?, ?, ?)
            ON CONFLICT (id) DO UPDATE SET
                model_available = excluded.model_available,
                model_message = excluded.model_message,
                checked_at = excluded.checked_at,
                heartbeat_at = excluded.heartbeat_at
            """,
            (int(available), message, now, now),
        )


def heartbeat() -> None:
    """The worker is alive. Lets the API tell "model down" from "no worker"."""
    now = datetime.now(timezone.utc).isoformat()
    with transaction() as conn:
        conn.execute(
            """
            INSERT INTO worker_status (id, heartbeat_at) VALUES (1, ?)
            ON CONFLICT (id) DO UPDATE SET heartbeat_at = excluded.heartbeat_at
            """,
            (now,),
        )


def get_worker_status() -> sqlite3.Row | None:
    """The worker's last report, or None if no worker has ever run."""
    with transaction() as conn:
        return conn.execute("SELECT * FROM worker_status WHERE id = 1").fetchone()
