# Vector store: decision and measurements

**Decision: I kept plain NumPy brute-force search (`backend/app/vector_store.py`).** There is no vector database.
The numbers below come from a real run on 28 Nov 2026. None of them are estimates.

## What was measured
- **Index:** the real one, `data/index/embeddings.npy`. That's **2,671 chunks × 384 dims**, float32 and L2-normalised.
- **Queries:** **116 real questions.** They are the first turn of every plain-text case in `evals/cases.yaml`, embedded with the app's own ONNX MiniLM model.
- **How the queries ran:** one at a time, as the app does, repeated 5 times (580 timed searches per backend), k = 10. FAISS was limited to 1 thread.
- **recall@10 vs exact:** the share of the true top-10 (from brute force) that each backend returns. A value of 1.0 means it found exactly the same chunks.
- **Machine:** a Windows 11 laptop (Intel), Python 3.12.4, numpy 2.2.6. This is not the Railway container, so treat the absolute times as relative.
- **Reproduce:** run `backend/scripts/bench_vector_store.py`; the steps are in its docstring. The raw output is in `docs/bench/vector_store_bench.json`.

| Backend | Exact? | Build (ms) | Query p50 (ms) | Query p95 (ms) | recall@10 vs exact |
|---|---|---:|---:|---:|---:|
| **NumPy brute force (current)** | yes | 0 (the matrix is the index) | **0.124** | 0.180 | **1.000** |
| FAISS 1.16.0 `IndexFlatIP` | yes | 1.4 | 0.123 | 0.138 | 1.000 |
| FAISS `IndexHNSWFlat` (M=32, efSearch=64) | no | 261.9 | 0.057 | 0.084 | 0.913 |
| Chroma 1.5.9 (HNSW, cosine, in-memory) | no | 679.1 | 1.741 | 2.121 | 0.960 |

**For context, the same machine and the same 116 questions:** turning the question into a vector with the ONNX model takes **p50 56.5 ms, p95 85.0 ms**. The search step costs about 0.2% of that.

## What the numbers say
1. **NumPy and FAISS Flat are the same thing.** Both are exact and take about 0.12 ms, so FAISS adds a dependency and gains nothing.
2. **HNSW is about 2× faster but loses about 9% of the true top-10 here.** It saves around 0.07 ms per query against a 56 ms embedding step, so it buys nothing and makes retrieval worse. You could raise efSearch to win recall back, but that also slows the queries.
3. **Chroma is about 14× slower per query in this setup.** That's most likely the cost of its Python client and its full database path (my reading; I didn't profile it). It also returns approximate results, at 0.96 recall.
4. **The pipeline needs a score for every chunk, not just a top-k list.** `retrieval.py` applies filters after scoring. The gate also reads the cosine of chunks that BM25 found, which may not be in the vector top-k at all. Brute force gives all 2,671 scores in one matrix multiply; an ANN index doesn't.

## When I would switch
| Trigger | Choice |
|---|---|
| Rows grow about 100× (hundreds of thousands) and search time starts to matter | FAISS HNSW in the same process, keeping the `scores`/`top_k` interface. Tune efSearch on recall@10. |
| Data changes live, or filtering by metadata at query time is needed | Chroma or Qdrant |
| The data moves to Postgres | pgvector: one database for listings, SQL filters and vectors |
| Millions of vectors, many writers, replicas | Qdrant, Weaviate or Milvus as a separate service |

## Limits of this benchmark
- It ran on a laptop, not the Railway container. There's a single dataset size (2,671) and no scaling curve.
- The Chroma timings include its Python client.
- FAISS HNSW used one setting (M=32, efSearch=64). I didn't try other parameter values.
- Recall here is measured against the exact search, not against human relevance labels. The project's eval E1 covers retrieval quality.
