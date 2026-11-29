"""
LLM-based structured extraction — local Ollama model, no external API.

Takes the raw text pulled out of a PDF (see ingest.py) and asks a local
model to return it as structured JSON matching INVOICE_SCHEMA, with a
confidence score per field so the pipeline can later route low-confidence
extractions to human review (per the build plan).

No validation happens here — this module's only job is "text in, JSON out".
Business-rule validation (debits/credits reconcile, required fields present,
etc.) is a separate concern, on purpose: the LLM should never be the thing
that grades its own output.
"""

import json
import os

import httpx  # installed with ollama; its exceptions are what a timeout raises
import ollama

from errors import ModelOutputError, ModelUnavailableError, TransientError

MODEL = "mistral"

# A hung model shouldn't hold a document in 'processing' forever. Generous,
# because a cold start (loading the model into memory) on a laptop can take
# a while; a timeout is treated as transient and retried.
LLM_TIMEOUT_SECONDS = float(os.environ.get("LLM_TIMEOUT_SECONDS", "300"))

# Reads OLLAMA_HOST from the environment, same as the module-level helpers.
_client = ollama.Client(timeout=LLM_TIMEOUT_SECONDS)

_NOT_RUNNING = "Can't reach Ollama. Start it (open the Ollama app, or run `ollama serve`)."
_NOT_PULLED = f"Model '{MODEL}' isn't installed in Ollama. Run: ollama pull {MODEL}"

# One doc type for now (invoices), per the build plan's risk-first order:
# prove extraction quality on a single doc type before generalizing.
INVOICE_SCHEMA = {
    "type": "object",
    "properties": {
        "vendor_name": {"type": "string"},
        "invoice_date": {"type": "string", "description": "ISO 8601 date, e.g. 2026-01-15"},
        "invoice_number": {"type": "string"},
        "line_items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "description": {"type": "string"},
                    "quantity": {"type": "number"},
                    "unit_price": {"type": "number"},
                    "amount": {"type": "number"},
                },
                "required": ["description", "amount"],
            },
        },
        "subtotal": {"type": "number"},
        "tax": {"type": "number"},
        "total": {"type": "number"},
        "confidence": {
            "type": "object",
            "description": "Per-field confidence scores, 0.0-1.0. Lower for anything unclear, missing, or guessed.",
            "properties": {
                "vendor_name": {"type": "number"},
                "invoice_date": {"type": "number"},
                "invoice_number": {"type": "number"},
                "line_items": {"type": "number"},
                "total": {"type": "number"},
            },
        },
    },
    # subtotal and line_items are required because validation depends on
    # them: without one of the two there is nothing to reconcile the
    # total against, and the arithmetic checks silently can't run.
    # Marking them required doesn't force the model's hand (open models
    # treat schemas loosely), but it measurably improves the hit rate --
    # and validate.py penalizes what's still missing.
    "required": [
        "vendor_name",
        "invoice_date",
        "total",
        "subtotal",
        "line_items",
        "confidence",
    ],
}

SYSTEM_PROMPT = (
    "You extract structured data from invoice text. Return ONLY JSON matching "
    "the given schema -- no prose, no markdown fences.\n"
    "\n"
    "Include EVERY field the schema requires. In particular:\n"
    "- line_items: one entry per billed line, each with its amount.\n"
    "- subtotal: the pre-tax total. If the invoice doesn't print one, add up "
    "the line item amounts and use that.\n"
    "- tax: the tax amount. Use 0 if the invoice shows no tax.\n"
    "- confidence: a score from 0.0 to 1.0 for EVERY field listed in the "
    "confidence object, not just the ones you're sure about.\n"
    "\n"
    "If a value genuinely isn't in the text, use null rather than inventing "
    "one, and give that field a low confidence score."
)


def _has_model(names: list[str]) -> bool:
    """'mistral' matches 'mistral:latest'; an explicit tag must match exactly."""
    if ":" in MODEL:
        return MODEL in names
    return any(name.split(":")[0] == MODEL for name in names)


def check_model() -> tuple[bool, str | None]:
    """
    Is the model ready to take requests? Returns (available, reason).

    Used by the worker to decide whether to claim work at all, and
    reported through the API's /health so the UI can say "model offline"
    before anyone uploads into a dead pipeline.
    """
    try:
        listing = _client.list()
    except (ConnectionError, httpx.TransportError):
        return False, _NOT_RUNNING
    except ollama.ResponseError as e:
        return False, f"Ollama returned {e.status_code}: {e.error}"

    names = [m.model for m in listing.models if m.model]
    if not _has_model(names):
        return False, _NOT_PULLED
    return True, None


def _chat(raw_text: str) -> str:
    """
    One model call, with the client's exceptions translated into the
    pipeline's failure categories (see errors.py).
    """
    try:
        response = _client.chat(
            model=MODEL,
            format=INVOICE_SCHEMA,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": raw_text},
            ],
        )
    except (ConnectionError, httpx.ConnectError) as e:
        # Ollama simply isn't running. Newer ollama clients turn a refused
        # connection into a builtin ConnectionError; the pinned 0.4.x lets
        # httpx.ConnectError through. Must come before TransportError
        # below, which ConnectError is a subclass of.
        raise ModelUnavailableError(_NOT_RUNNING) from e
    except ollama.ResponseError as e:
        if e.status_code == 404:
            raise ModelUnavailableError(_NOT_PULLED) from e
        if e.status_code == 429 or e.status_code >= 500:
            raise TransientError(f"Ollama returned {e.status_code}: {e.error}") from e
        # Any other 4xx means we sent a bad request: a bug, not bad luck.
        raise
    except httpx.TimeoutException as e:
        raise TransientError(
            f"Ollama didn't respond within {LLM_TIMEOUT_SECONDS:.0f}s"
        ) from e
    except httpx.TransportError as e:
        # Connection dropped mid-request (e.g. Ollama restarted).
        raise TransientError(f"Lost connection to Ollama: {e}") from e

    return response["message"]["content"]


def extract_invoice(raw_text: str, retries: int = 1) -> dict:
    """
    Send raw invoice text to the local Ollama model and get back structured
    JSON matching INVOICE_SCHEMA.

    Open models are less reliable than hosted structured-output APIs at
    actually respecting the schema, so this retries once on a parse failure
    before giving up.

    Raises ModelOutputError if no attempt parses, and lets
    ModelUnavailableError / TransientError from the call itself through
    for the worker to handle (see errors.py).
    """
    last_error: json.JSONDecodeError | None = None

    for attempt in range(retries + 1):
        content = _chat(raw_text)

        try:
            return json.loads(content)
        except json.JSONDecodeError as e:
            last_error = e
            continue

    raise ModelOutputError(
        f"The model didn't return valid JSON ({retries + 1} attempts): {last_error}"
    )
