"""Benchmark: NumPy brute force vs FAISS (flat, HNSW) vs Chroma (HNSW) on the real chunk index.

Two steps, because FAISS/Chroma are NOT app dependencies (keep them out of the image):

  1) In the app venv, turn the eval questions into query vectors with the app's own embedder:
       backend/.venv/Scripts/python -m backend.scripts.bench_vector_store --make-queries out/queries.npy
  2) In any venv with numpy (+ optional faiss-cpu, chromadb), run the benchmark:
       python backend/scripts/bench_vector_store.py --queries out/queries.npy --index data/index --out out/bench.json

Measures, per backend: build time, query latency p50/p95 (one query at a time, like the app),
and recall@10 against the exact NumPy result (1.0 = finds the same 10 chunks as brute force).
A backend whose library is not installed is reported as skipped. Nothing is estimated.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import sys
import time

import numpy as np

K = 10


def eval_questions(path: str = "evals/cases.yaml") -> list[str]:
    """First user turn of every eval case that is plain text (cases with {placeholders} need a DB bind)."""
    import yaml
    with open(path, encoding="utf-8") as f:
        doc = yaml.safe_load(f)
    cases = doc.get("cases", doc) if isinstance(doc, dict) else doc
    out = []
    for c in cases:
        turns = (c or {}).get("turns") or []
        if not turns:
            continue
        t = turns[0] if isinstance(turns[0], str) else (turns[0] or {}).get("say")
        if isinstance(t, str) and "{" not in t and t.strip():
            out.append(t.strip())
    return out


def make_queries(out_path: str) -> None:
    sys.path.insert(0, os.getcwd())
    from backend.app.retrieval import Embedder
    qs = eval_questions()
    emb = Embedder(os.environ.get("EMBED_CACHE_DIR") or None)
    if not emb.ok:
        raise SystemExit("embedding model not available")
    vecs = emb.embed(qs)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    np.save(out_path, vecs.astype(np.float32))
    print(f"wrote {vecs.shape} query vectors from {len(qs)} eval questions -> {out_path}")


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def timed_queries(fn, queries: np.ndarray, repeats: int) -> tuple[list[list[int]], list[float]]:
    results, lat = [], []
    for _ in range(repeats):
        results = []
        for q in queries:
            t0 = time.perf_counter()
            ids = fn(q)
            lat.append((time.perf_counter() - t0) * 1000)
            results.append(ids)
    return results, lat


def recall_vs(exact: list[list[int]], got: list[list[int]]) -> float:
    return statistics.mean(len(set(e) & set(g)) / len(e) for e, g in zip(exact, got))


def run(queries_path: str, index_dir: str, repeats: int) -> dict:
    vecs = np.ascontiguousarray(np.load(os.path.join(index_dir, "embeddings.npy")), dtype=np.float32)
    qs = np.load(queries_path).astype(np.float32)
    n, d = vecs.shape
    rows: list[dict] = []

    # 1. NumPy brute force (what the app uses): exact, the reference for recall
    def np_search(q):
        s = vecs @ q
        idx = np.argpartition(-s, K - 1)[:K]
        return idx[np.argsort(-s[idx])].tolist()

    _ = vecs @ qs[0]  # warm-up; nothing to build: the matrix IS the index
    build = 0.0
    exact, lat = timed_queries(np_search, qs, repeats)
    rows.append({"backend": "numpy brute force (current)", "exact": True, "build_ms": build,
                 "p50_ms": pct(lat, 50), "p95_ms": pct(lat, 95), "recall@10": 1.0})

    # 2. FAISS
    try:
        import faiss
        faiss.omp_set_num_threads(1)  # one query at a time on a small container: compare single-threaded
        t0 = time.perf_counter()
        flat = faiss.IndexFlatIP(d)
        flat.add(vecs)
        b = (time.perf_counter() - t0) * 1000
        got, lat = timed_queries(lambda q: flat.search(q[None, :], K)[1][0].tolist(), qs, repeats)
        rows.append({"backend": f"FAISS IndexFlatIP {faiss.__version__}", "exact": True, "build_ms": b,
                     "p50_ms": pct(lat, 50), "p95_ms": pct(lat, 95), "recall@10": recall_vs(exact, got)})
        t0 = time.perf_counter()
        hnsw = faiss.IndexHNSWFlat(d, 32, faiss.METRIC_INNER_PRODUCT)
        hnsw.hnsw.efConstruction = 200
        hnsw.add(vecs)
        hnsw.hnsw.efSearch = 64
        b = (time.perf_counter() - t0) * 1000
        got, lat = timed_queries(lambda q: hnsw.search(q[None, :], K)[1][0].tolist(), qs, repeats)
        rows.append({"backend": "FAISS IndexHNSWFlat (M=32, efSearch=64)", "exact": False, "build_ms": b,
                     "p50_ms": pct(lat, 50), "p95_ms": pct(lat, 95), "recall@10": recall_vs(exact, got)})
    except ImportError:
        rows.append({"backend": "FAISS", "skipped": "faiss-cpu not installed"})

    # 3. Chroma (in-memory client, cosine space, its default HNSW index)
    try:
        import chromadb
        client = chromadb.EphemeralClient()
        t0 = time.perf_counter()
        col = client.create_collection("bench", metadata={"hnsw:space": "cosine"})
        ids = [str(i) for i in range(n)]
        for s in range(0, n, 1000):
            col.add(ids=ids[s:s + 1000], embeddings=vecs[s:s + 1000].tolist())
        b = (time.perf_counter() - t0) * 1000
        got, lat = timed_queries(
            lambda q: [int(x) for x in col.query(query_embeddings=[q.tolist()], n_results=K)["ids"][0]], qs, repeats)
        rows.append({"backend": f"Chroma {chromadb.__version__} (HNSW, cosine, in-memory)", "exact": False,
                     "build_ms": b, "p50_ms": pct(lat, 50), "p95_ms": pct(lat, 95),
                     "recall@10": recall_vs(exact, got)})
    except ImportError:
        rows.append({"backend": "Chroma", "skipped": "chromadb not installed"})

    for r in rows:
        for k in ("build_ms", "p50_ms", "p95_ms"):
            if k in r:
                r[k] = round(r[k], 3)
        if "recall@10" in r:
            r["recall@10"] = round(r["recall@10"], 4)
    return {"n_vectors": n, "dim": d, "n_queries": int(len(qs)), "repeats": repeats, "k": K,
            "machine": f"{platform.system()} {platform.release()}, {platform.processor() or platform.machine()}",
            "python": platform.python_version(), "numpy": np.__version__, "results": rows}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--make-queries", metavar="OUT_NPY")
    ap.add_argument("--queries")
    ap.add_argument("--index", default="data/index")
    ap.add_argument("--repeats", type=int, default=5)
    ap.add_argument("--out")
    a = ap.parse_args()
    if a.make_queries:
        make_queries(a.make_queries)
        return
    if not a.queries:
        ap.error("--queries is required (make them first with --make-queries)")
    res = run(a.queries, a.index, a.repeats)
    text = json.dumps(res, indent=2)
    print(text)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(text)


if __name__ == "__main__":
    main()
