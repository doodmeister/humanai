"""WP-06 retrieval quality (SPEC 11, 11.2; S4): real MiniLM + LanceDB + Neo4j full-text, production settings.

The dev split is for tuning and only reported; the held-out split is gated by the versioned thresholds file.
"""
import json

import pytest

from humanai.retrieval.evaluation import evaluate, gate, table

pytestmark = pytest.mark.integration


def _report(res, tmp_path):
    print("\n" + table(res))
    for mode, m in res["modes"].items():
        for f in m["failures"]:
            print(f"  miss [{mode}] {f['id']} {f['category']}: {f['query']!r} want {f['relevant']} got {f['top5']}")
    (tmp_path / f"retrieval_{res['split']}.json").write_text(json.dumps(res, indent=1), encoding="utf-8")


def test_dev_split_reported(env, corpus, tmp_path):
    prefix, ids = corpus
    res = evaluate(env.svc, "dev", ids, prefix)
    _report(res, tmp_path)
    assert all(m["scope_leaks"] == 0 for m in res["modes"].values())


def test_heldout_gate(env, corpus, tmp_path):
    prefix, ids = corpus
    res = evaluate(env.svc, "heldout", ids, prefix)
    _report(res, tmp_path)
    assert gate(res) == []
