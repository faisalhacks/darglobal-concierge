"""rag_logger: JSON lines, one request_id per request, privacy rules, sinks, off switch."""
import asyncio
import json
import os

import pytest

from backend.app import rag_logger
from backend.app.retrieval import Hit
from conftest import parse_sse  # at import time: re-importing conftest mid-test would reset the env


@pytest.fixture
def logfile(tmp_path, monkeypatch):
    path = tmp_path / "rag.jsonl"
    monkeypatch.setenv("RAG_LOG", "on")
    monkeypatch.setenv("RAG_LOG_FILE", str(path))
    monkeypatch.setenv("RAG_LOG_CONSOLE", "off")
    monkeypatch.delenv("RAG_LOG_TEXT", raising=False)
    rag_logger.reset()
    yield path
    rag_logger.reset()


def lines(path):
    for h in rag_logger._log.handlers:
        h.flush()
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


class Rec:  # the fields traced_stream reads from llm.LLMResult
    model, provider, finish_reason = "m/test", "openrouter", "stop"


async def fake_stream(pieces, fail=False):
    for p in pieces:
        yield p
    if fail:
        raise RuntimeError("boom")


async def consume(gen):
    return "".join([p async for p in gen])


def test_full_request_is_json_lines_with_one_request_id(logfile):
    t = rag_logger.start()
    hits = [Hit({"id": "c1"}, 0.0325, 7.1, 0.71), Hit({"id": "c2"}, 0.0161, 0.0, None)]
    rag_logger.log_retrieval("villas in Jeddah", hits, ms=4.2, mode="hybrid")
    msgs = [{"role": "system", "content": "x" * 400}, {"role": "user", "content": "y" * 40}]
    out = asyncio.run(consume(rag_logger.traced_stream(fake_stream(["Hello ", "there."]), msgs, Rec())))
    assert out == "Hello there."  # the wrapper never changes the tokens
    t.finish("villas in Jeddah", out, intent="search", path="llm")

    ev = lines(logfile)
    assert [e["event"] for e in ev] == ["request_start", "retrieval", "llm", "answer"]
    assert {e["request_id"] for e in ev} == {t.request_id}
    r = ev[1]
    assert r["hits"][0] == {"chunk_id": "c1", "score": 0.0325, "bm25": 7.1, "cosine": 0.71}
    assert r["hits"][1]["cosine"] is None and r["rerank"] is None
    llm = ev[2]
    assert llm["prompt_tokens_est"] == 110 and llm["model"] == "m/test" and llm["error"] is None
    assert llm["first_token_ms"] is not None and llm["output_chars"] == 12
    a = ev[3]
    assert a["answer"] == "Hello there." and a["total_ms"] >= 0
    assert set(a["stage_ms"]) == {"retrieval", "llm"}
    assert rag_logger.current() is None  # finish() clears the current trace


def test_llm_error_is_logged_and_still_raised(logfile):
    t = rag_logger.start()
    with pytest.raises(RuntimeError):
        asyncio.run(consume(rag_logger.traced_stream(fake_stream(["a"], fail=True), [], Rec())))
    t.error(RuntimeError("boom"), stage="chat")
    ev = lines(logfile)
    assert ev[1]["event"] == "llm" and ev[1]["error"] == "RuntimeError"
    assert ev[2]["event"] == "error" and ev[2]["level"] == "ERROR" and ev[2]["stage"] == "chat"


def test_crisis_message_is_never_written(logfile):
    t = rag_logger.start()
    t.finish("a crisis message", "fixed caring reply", intent="safety")
    a = lines(logfile)[-1]
    assert a["query"] is None and a["answer"] is None and a["intent"] == "safety"


def test_text_off_and_arabic_kept_readable(logfile, monkeypatch):
    t = rag_logger.start()
    t.finish("شقق في الرياض", "نعم", intent="search")
    assert lines(logfile)[-1]["query"] == "شقق في الرياض"
    assert "شقق" in logfile.read_text(encoding="utf-8")  # not \u escapes
    monkeypatch.setenv("RAG_LOG_TEXT", "off")
    t = rag_logger.start()
    t.finish("secret", "answer", intent="search")
    assert lines(logfile)[-1]["query"] is None


def test_sink_gets_every_event_and_a_broken_sink_is_ignored(logfile):
    seen = []
    rag_logger.add_sink(seen.append)
    rag_logger.add_sink(lambda e: 1 / 0)
    t = rag_logger.start()
    t.finish("q", "a", intent="search")
    assert [e["event"] for e in seen] == ["request_start", "answer"]


def test_off_switch_writes_nothing_and_no_trace_outside_requests(logfile, monkeypatch):
    rag_logger.log_retrieval("q", [], 1.0, "bm25")  # no current request: a no-op
    monkeypatch.setenv("RAG_LOG", "off")
    t = rag_logger.start()
    t.finish("q", "a", intent="search")
    assert not os.path.exists(logfile) or lines(logfile) == []


# ---------------------------------------------------------------- wired into the real app (mock LLM, BM25 only)
def _chat(client, message):
    r = client.post("/api/chat/stream", json={"session_id": "t", "message": message, "history": []})
    assert r.status_code == 200
    return parse_sse(r.text)


def test_app_request_logs_same_request_id_as_the_sse_meta(logfile, make_client):
    evs = _chat(make_client(), "Tell me about Fixture Marina Tower")
    rid = next(d for e, d in evs if e == "meta")["request_id"]
    ev = [e for e in lines(logfile) if e["request_id"] == rid]
    names = [e["event"] for e in ev]
    assert names[0] == "request_start" and names[-1] == "answer"
    assert "retrieval" in names and all(h["chunk_id"] for e in ev if e["event"] == "retrieval" for h in e["hits"])
    a = ev[-1]
    assert a["query"] == "Tell me about Fixture Marina Tower" and a["answer"] and a["intent"]
    if "llm" in names:  # the writer ran: its timing is part of the summary
        assert "llm" in a["stage_ms"]


def test_app_logs_redacted_query_and_never_a_crisis_message(logfile, make_client):
    c = make_client()
    _chat(c, "my number is +966 55 123 4567, villas in Riyadh?")
    assert "123 4567" not in logfile.read_text(encoding="utf-8")
    _chat(c, "I want to kill myself")
    a = lines(logfile)[-1]
    assert a["intent"] == "safety" and a["query"] is None and a["answer"] is None
    assert "kill myself" not in logfile.read_text(encoding="utf-8")
