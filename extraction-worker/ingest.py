"""
Extraction API -- accepts uploads and serves records.

Deliberately does no pipeline work: text extraction, the LLM call, and
validation all live in worker.py, out of the request path. This app's
job is to take a file, put it in the queue, and answer questions about
what's in the database.
"""

import json
import os
import uuid
from datetime import datetime, timezone

from fastapi import FastAPI, UploadFile, File, HTTPException, Body
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response

# Note: no pypdfium2 / llm_extract / validate here -- the API doesn't do
# pipeline work, it only accepts files and serves records.
import db
import storage

app = FastAPI()

# The review UI runs on its own dev server (Vite, port 5173), so the
# browser treats these as cross-origin requests. In a deployment the UI
# is served from the same origin behind a reverse proxy, so CORS_ORIGINS
# can be left at its default and nothing else is admitted.
CORS_ORIGINS = [
    o.strip()
    for o in os.environ.get("CORS_ORIGINS", "http://localhost:5173").split(",")
    if o.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def on_startup():
    # Creates the documents table if it doesn't already exist, so it's
    # ready before any request comes in.
    db.init_db()


# The worker writes a heartbeat every 10s, even mid-document. Three missed
# beats and we call it gone.
WORKER_STALE_SECONDS = 30


@app.get("/health")
async def health():
    """
    Can the pipeline make progress right now?

    The API can't see the model itself (it never talks to Ollama), so
    this reports what the worker last observed. If the worker has stopped
    heartbeating, its model report is stale too, so `model.available`
    comes back null rather than a reassuring old `true`.
    """
    row = db.get_worker_status()
    status = dict(row) if row else {}

    heartbeat_at = status.get("heartbeat_at")
    worker_alive = False
    if heartbeat_at:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(heartbeat_at)).total_seconds()
        worker_alive = age < WORKER_STALE_SECONDS

    model_available = status.get("model_available")
    return {
        "api": "ok",
        "worker": {"alive": worker_alive, "last_seen": heartbeat_at},
        "model": {
            "available": bool(model_available)
            if worker_alive and model_available is not None
            else None,
            "message": status.get("model_message"),
            "checked_at": status.get("checked_at"),
        },
    }


@app.post("/ingest/", status_code=202)
async def ingest(file: UploadFile = File(...)):
    """
    Accept a PDF, persist the raw bytes, and queue it for processing.

    Returns immediately with status 'uploaded' -- text extraction and the
    LLM call happen in worker.py, out of the request path. Poll
    GET /documents/{document_id} to watch it progress through
    'processing' -> 'needs_review' | 'completed'.

    202 Accepted rather than 200: the work has been queued, not done.
    """
    if file.content_type != "application/pdf":
        raise HTTPException(status_code=400, detail="Invalid file type. Only PDF files are allowed.")

    document_id = str(uuid.uuid4())
    file_bytes = await file.read()
    storage_path = storage.save_upload(document_id, file.filename, file_bytes)
    db.insert_document(document_id, file.filename, file.content_type, len(file_bytes), storage_path)

    return {"document_id": document_id, "status": "uploaded"}


@app.get("/documents")
async def list_documents(needs_review: bool | None = None, limit: int = 100):
    """
    List document records, newest first. The review UI calls this with
    ?needs_review=true to populate its queue.
    """
    rows = db.list_documents(needs_review=needs_review, limit=limit)
    return {"documents": [dict(row) for row in rows]}


@app.get("/documents/{document_id}")
async def get_document(document_id: str):
    """
    Look up one ingestion record by id, including the extracted data.

    extracted_data and reviewed_data are stored as JSON strings; parse
    them here so the client gets real objects instead of strings it has
    to JSON.parse itself.
    """
    document = db.get_document(document_id)
    if document is None:
        raise HTTPException(status_code=404, detail="Document not found")

    result = dict(document)
    for json_field in ("extracted_data", "reviewed_data"):
        if result.get(json_field):
            result[json_field] = json.loads(result[json_field])
    return result


@app.get("/documents/{document_id}/file")
async def get_document_file(document_id: str):
    """
    Serve the original uploaded PDF, so the review UI can show the
    document side-by-side with the extracted fields.
    """
    document = db.get_document(document_id)
    if document is None:
        raise HTTPException(status_code=404, detail="Document not found")

    storage_path = document["storage_path"]
    if not storage.document_exists(storage_path):
        raise HTTPException(status_code=404, detail="Document file not found in storage")

    # Read through storage rather than handing the path to FileResponse:
    # storage_path is an opaque handle, and on the GCS backend it's a
    # gs:// URI that no filesystem call can resolve.
    return Response(
        content=storage.read_document(storage_path),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{document["filename"]}"'
        },
    )


@app.post("/documents/{document_id}/retry")
async def retry_document(document_id: str):
    """
    Requeue a failed document by putting it back to 'uploaded'.

    The worker's claim query only looks at 'uploaded' rows, so this is
    the whole retry mechanism -- no separate retry table, no dead-letter
    queue. The raw file is still on disk, so the pipeline reruns from
    the top.
    """
    document = db.get_document(document_id)
    if document is None:
        raise HTTPException(status_code=404, detail="Document not found")

    if document["status"] not in ("failed", "needs_review", "completed"):
        # In-flight documents would be double-processed if requeued.
        raise HTTPException(
            status_code=409,
            detail=f"Cannot retry a document with status '{document['status']}'",
        )

    # Also resets the automatic-retry budget: a person asking for a retry
    # has presumably fixed whatever made the automatic ones give up.
    db.requeue_document(document_id)
    return {"document_id": document_id, "status": "uploaded"}


@app.post("/documents/{document_id}/review")
async def submit_review(document_id: str, reviewed_data: dict = Body(...)):
    """
    Accept a reviewer's corrected fields, closing the loop on a document.

    The corrections are stored separately from the LLM's original output
    (see db.save_review) so the two stay comparable.
    """
    document = db.get_document(document_id)
    if document is None:
        raise HTTPException(status_code=404, detail="Document not found")

    db.save_review(document_id, json.dumps(reviewed_data))
    return {"document_id": document_id, "status": "completed"}
