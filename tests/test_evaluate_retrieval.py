import runpy
from pathlib import Path


def test_selective_retrieval_protects_anchors_and_limits_reranking():
    select = runpy.run_path(
        str(Path(__file__).parents[1] / "scripts/evaluate-retrieval.py")
    )["selective"]
    scores = {"strong": 0.1, "weak": 0.2, "translation": 0.9, "noise": 0.4}
    assert select([], set(), scores, 2) == ["translation"]
    assert select(["strong", "weak"], {"strong"}, scores, 2) == ["strong", "weak"]
    assert select(["weak"], set(), scores, 1) == ["weak"]
    assert select(["weak"], set(), scores, 1, rerank=True) == ["translation"]
