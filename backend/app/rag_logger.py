"""Structured JSON logs for every RAG request: one JSON object per line, all lines of a request share a request_id.

Why this file is called rag_logger.py and not logging/: a package named `logging` would shadow Python's own
`logging` module for every import in the app.

How it fits together
- main.py starts one RagTrace per chat request (`start()`) and closes it (`trace.finish(...)`).
- The trace is kept in a ContextVar, so deep code (Retriever.search, the LLM writer) can log to the current request
  without the trace being passed through every function. Outside a request (tests, eval scripts) `current()` is None
  and those calls do nothing.
- Events, in order:  request_start -> retrieval (0..n) -> llm (0..n) -> answer   (+ error, if something raised)

Privacy: the logged query is the PII-redacted text (guardrails.redact_pii), and a crisis (safety) message is never
written to the log at all. RAG_LOG_TEXT=off drops query and answer text everywhere.

Settings (environment, no code edits):
  RAG_LOG=off            turn the whole thing off
  RAG_LOG_FILE=path      JSON-lines file (default logs/rag.jsonl; empty = console only)
  RAG_LOG_CONSOLE=off    no console copy
  RAG_LOG_TEXT=off       never log query/answer text

Hook for Langfuse / Phoenix later: `add_sink(fn)`. Every event dict is also passed to each sink. A sink would map
request_id -> a trace, and retrieval / llm events -> spans. A failing sink never breaks a request.
"""
from __future__ import annotations

import contextvars
import json
import logging
import logging.handlers
import os
import sys
import time
import uuid
from typing import Any, Callable

LOGGER_NAME = "rag"
MAX_TEXT = 2000  # characters of query/answer kept per event

_log = logging.getLogger(LOGGER_NAME)
_configured = False
_sinks: list[Callable[[dict], None]] = []
_current: contextvars.ContextVar["RagTrace | None"] = contextvars.ContextVar("rag_trace", default=None)


def _on(name: str, default: str = "on") -> bool:
    return (os.environ.get(name, default) or default).strip().lower() not in ("off", "0", "false", "no")


class JsonFormatter(logging.Formatter):
    """Turns a log record into one JSON line. Fields passed as `extra={"fields": {...}}` become top-level keys."""

    converter = time.gmtime  # timestamps in UTC

    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S") + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
        }
        out.update(getattr(record, "fields", None) or {"msg": record.getMessage()})
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, ensure_ascii=False, default=str)  # ensure_ascii=False keeps Arabic readable


def setup() -> logging.Logger:
    """Attach the console and file handlers once. Safe to call many times."""
    global _configured
    if _configured:
        return _log
    _configured = True
    _log.setLevel(logging.INFO)
    _log.propagate = False  # our own handlers only, so lines are not printed twice by the root logger
    fmt = JsonFormatter()
    if _on("RAG_LOG_CONSOLE"):
        h = logging.StreamHandler(sys.stderr)
        h.setFormatter(fmt)
        _log.addHandler(h)
    path = os.environ.get("RAG_LOG_FILE", os.path.join("logs", "rag.jsonl"))
    if path:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(path, maxBytes=10_000_000, backupCount=3, encoding="utf-8")
        fh.setFormatter(fmt)
        _log.addHandler(fh)
    return _log


def reset() -> None:
    """Remove handlers and sinks so setup() reads the environment again (used by tests)."""
    global _configured
    for h in list(_log.handlers):
        _log.removeHandler(h)
        h.close()
    _sinks.clear()
    _configured = False
    _current.set(None)


def add_sink(fn: Callable[[dict], None]) -> None:
    """Register a callable that receives every event dict (the Langfuse / Phoenix hook)."""
    _sinks.append(fn)


def clip(text: str | None) -> str | None:
    if text is None or not _on("RAG_LOG_TEXT"):
        return None
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "…"


def estimate_tokens(messages: list[dict]) -> int:
    """Rough prompt size: about 4 characters per token for English. An estimate (logged as *_est), not the
    provider's count; Arabic text uses more tokens per character, so it is under-counted."""
    return sum(len(str(m.get("content") or "")) for m in messages) // 4


class RagTrace:
    """Everything logged for one request. `stage_ms` adds up time per stage for the final summary."""

    def __init__(self, request_id: str | None = None):
        self.request_id = request_id or uuid.uuid4().hex[:16]
        self.t0 = time.perf_counter()
        self.stage_ms: dict[str, float] = {}
        self.enabled = _on("RAG_LOG")
        if self.enabled:
            setup()

    def event(self, name: str, level: int = logging.INFO, **fields: Any) -> dict:
        data = {"event": name, "request_id": self.request_id, **fields}
        if not self.enabled:
            return data
        _log.log(level, name, extra={"fields": data})
        for sink in _sinks:
            try:
                sink(data)
            except Exception:  # noqa: BLE001 - observability must never break a request
                pass
        return data

    def add_ms(self, stage: str, ms: float) -> None:
        self.stage_ms[stage] = round(self.stage_ms.get(stage, 0.0) + ms, 1)

    def error(self, exc: BaseException, stage: str) -> dict:
        return self.event("error", logging.ERROR, stage=stage, error_type=type(exc).__name__,
                          error=str(exc)[:300])

    def finish(self, query: str | None, answer: str | None, **fields: Any) -> dict:
        """The summary line: query, final answer, total latency and time per stage."""
        total = round((time.perf_counter() - self.t0) * 1000, 1)
        if fields.get("intent") == "safety":  # a crisis message is never written to a log
            query = answer = None
        data = self.event("answer", query=clip(query), answer=clip(answer), total_ms=total,
                          stage_ms=self.stage_ms, **fields)
        _current.set(None)
        return data


# ---------------------------------------------------------------- module helpers used by the app
def start(request_id: str | None = None) -> RagTrace:
    """Begin a request: make its trace current for this task and log request_start."""
    t = RagTrace(request_id)
    _current.set(t)
    t.event("request_start")
    return t


def current() -> RagTrace | None:
    return _current.get()


def current_request_id() -> str | None:
    t = _current.get()
    return t.request_id if t else None


def log_retrieval(query: str, hits: list, ms: float, mode: str) -> None:
    """Called at the end of Retriever.search. `hits` are retrieval.Hit objects (fused RRF score, bm25, cosine)."""
    t = _current.get()
    if t is None:
        return
    from .guardrails import redact_pii  # local import: keeps this module free of app imports at load time
    t.add_ms("retrieval", ms)
    t.event("retrieval", query=clip(redact_pii(query)), mode=mode, ms=round(ms, 1), n_hits=len(hits),
            hits=[{"chunk_id": h.chunk.get("id"), "score": round(h.score, 4), "bm25": round(h.bm25, 3),
                   "cosine": None if h.cosine is None else round(h.cosine, 4)} for h in hits],
            rerank=None)  # no reranker in this pipeline yet; the field is kept so the schema does not change


async def traced_stream(stream, messages: list[dict], rec, attempt: int = 0):
    """Wraps an LLM token stream: passes every piece through unchanged, then logs one `llm` event with the
    model, latency, time to first token, estimated prompt tokens, finish reason and any error."""
    t = _current.get()
    t0 = time.perf_counter()
    first_ms = None
    chars = 0
    err = None
    try:
        async for piece in stream:
            if first_ms is None:
                first_ms = round((time.perf_counter() - t0) * 1000, 1)
            chars += len(piece)
            yield piece
    except Exception as e:
        err = type(e).__name__ + (f":{e.kind}" if getattr(e, "kind", None) else "")
        raise
    finally:
        if t is not None:
            ms = (time.perf_counter() - t0) * 1000
            t.add_ms("llm", ms)
            t.event("llm", attempt=attempt, model=getattr(rec, "model", None),
                    provider=getattr(rec, "provider", None), prompt_tokens_est=estimate_tokens(messages),
                    latency_ms=round(ms, 1), first_token_ms=first_ms, output_chars=chars,
                    finish_reason=getattr(rec, "finish_reason", None), error=err)
