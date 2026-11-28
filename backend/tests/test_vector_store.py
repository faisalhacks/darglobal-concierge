import numpy as np

from backend.app.vector_store import NumpyVectorStore


def unit(rows):
    a = np.array(rows, dtype=np.float32)
    return a / np.linalg.norm(a, axis=1, keepdims=True)


def test_scores_are_cosines_and_top_k_is_sorted():
    vs = NumpyVectorStore(unit([[1, 0], [0, 1], [1, 1], [-1, 0]]))
    q = unit([[1, 0]])[0]
    assert np.allclose(vs.scores(q), [1, 0, 0.70710677, -1], atol=1e-6)
    top = vs.top_k(q, 2)
    assert [i for i, _ in top] == [0, 2] and top[0][1] >= top[1][1]
    assert len(vs) == 4 and vs.dim == 2


def test_top_k_edge_cases_and_float64_input():
    vs = NumpyVectorStore(np.eye(3))  # float64 in, float32 kept
    assert vs.vecs.dtype == np.float32
    top = vs.top_k(np.array([0, 0, 1], dtype=np.float32), 10)  # k > n: every row, best first
    assert len(top) == 3 and top[0] == (2, 1.0)
    assert vs.top_k(np.array([1, 0, 0], dtype=np.float32), 0) == []
