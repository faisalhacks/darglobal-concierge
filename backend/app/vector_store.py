"""Vector store: the chunk embedding matrix and the cosine search over it.

======================================================================================================================
DECISION: plain NumPy, exact (brute-force) search. No vector database.
Measured, not guessed: backend/scripts/bench_vector_store.py, results in docs/VECTOR_STORE.md.

What it is: data/index/embeddings.npy is a 2,671 x 384 float32 matrix (one L2-normalised row per chunk; ~4 MB),
loaded memory-mapped. A query is one matrix-vector product: `scores = vecs @ q`. With unit-length vectors the dot
product IS the cosine similarity.

Why this, at this size:
  1. Exact. Brute force always returns the true nearest chunks; an ANN index (HNSW/IVF) can miss some.
  2. Fast enough. ~1 ms per query at 2,671 rows (see the benchmark); the ONNX query embedding costs more than that.
  3. A score for EVERY chunk. retrieval.py needs the full score vector, not just a top-k list:
     - it filters (filter_fn) AFTER scoring, so a filtered-out top hit must not leave the result short;
     - the gate reads the cosine of hits that BM25 found, which may not be in the vector top-k at all.
     An ANN index only returns its top-k, so both would need extra work.
  4. Nothing extra to run: no server, no second copy of the data, no index to keep in sync, smaller Docker image.

Why not the alternatives (now):
  - FAISS: the right next step if rows grow ~100x. IndexFlatIP is the same exact search as this file
    (no gain); IndexHNSWFlat is faster at large n but approximate. A new native dependency for no gain today.
  - Chroma: an embedded DB with HNSW plus metadata filters and persistence. Useful when documents change often
    or when filtering by metadata at query time. Here the index is rebuilt offline and baked into the image, and
    filters are plain Python; it would add a large dependency and approximate results.
  - Qdrant / Weaviate / Milvus: separate servers. Good for millions of vectors, many writers, replicas;
    too much to operate for a ~4 MB matrix on one small Railway container.
  - pgvector: the best choice if the data already lived in Postgres (one database, SQL filters + vectors).
    Listings live in SQLite here, so it would mean a new database.

When to switch: when the rows reach the hundreds of thousands, query latency starts to matter, or the data
updates live: FAISS HNSW (in process), or pgvector/Qdrant if a server is acceptable.
Keep this interface (`scores`, `top_k`) and swap the class.
======================================================================================================================
"""
from __future__ import annotations

import numpy as np


class NumpyVectorStore:
    """Exact cosine search over an in-memory (or memory-mapped) matrix of unit-length vectors."""

    def __init__(self, vecs: np.ndarray):
        self.vecs = vecs if vecs.dtype == np.float32 else vecs.astype(np.float32)

    def __len__(self) -> int:
        return int(self.vecs.shape[0])

    @property
    def dim(self) -> int:
        return int(self.vecs.shape[1])

    def scores(self, q: np.ndarray) -> np.ndarray:
        """Cosine similarity of the query with every row (q must be unit length, like the rows)."""
        return self.vecs @ q

    def top_k(self, q: np.ndarray, k: int) -> list[tuple[int, float]]:
        """The k best rows as (row index, cosine), best first. argpartition = O(n) instead of a full sort."""
        s = self.scores(q)
        k = min(k, len(s))
        if k <= 0:
            return []
        idx = np.argpartition(-s, k - 1)[:k]
        idx = idx[np.argsort(-s[idx])]
        return [(int(i), float(s[i])) for i in idx]
