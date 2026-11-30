"""
Failure categories for the pipeline.

The worker handles a failure differently depending on whose fault it is,
so every exception that leaves a pipeline stage is translated into one
of these first:

  ModelUnavailableError  The model isn't there at all (Ollama not running,
                         model not pulled). Not the document's fault: the
                         document goes back in the queue without using up
                         a retry, and the worker pauses until the model is
                         reachable again.
  TransientError         The model is there but the call failed in a way
                         that may well succeed next time (timeout, 5xx,
                         dropped connection). Retried with backoff, up to
                         a limit.
  BadInputError          The document itself can't be processed (not a
                         readable PDF, file missing). Retrying won't help.
  ModelOutputError       The model answered, but not with usable JSON,
                         even after llm_extract's own retry.

Anything else that escapes is recorded as kind "unknown": a bug, most
likely, and failed immediately so it gets looked at.

`kind` is what ends up in documents.error_kind, so the UI can say what to
do about a failure, not just that it happened.
"""


class PipelineError(Exception):
    kind = "unknown"


class ModelUnavailableError(PipelineError):
    kind = "model_unavailable"


class TransientError(PipelineError):
    kind = "transient"


class BadInputError(PipelineError):
    kind = "bad_input"


class ModelOutputError(PipelineError):
    kind = "model_output"
