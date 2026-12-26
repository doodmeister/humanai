"""Single door for canonical writes (SPEC 3.2, AGENTS law 5): only `capture` (via `graph`) writes canonical
memory or outbox events. Fails if any other module calls a canonical write method or issues Cypher writes.
"""
import ast
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit
SRC = Path(__file__).resolve().parents[2] / "src" / "humanai"
WRITE_METHODS = {"create_memory", "update_memory", "delete_memory", "commit_memories", "record_event",
                 "upsert_goal", "ack_outbox", "archive_memory", "touch_access", "expire_event", "compact_outbox",
                 "ensure_tombstone", "import_records", "scrub"}
ALLOWED = {"capture": WRITE_METHODS, "graph": WRITE_METHODS | {"*cypher*"},
           "purge": {"scrub"},  # WP-33: files only, no canonical record
           "projector": {"ack_outbox"}}  # the projector records its own progress on outbox events
CYPHER_WRITE = re.compile(r"\b(CREATE|MERGE|DELETE|DETACH|SET|REMOVE|FOREACH|LOAD CSV)\b")


def offenders(root: Path) -> list[str]:
    out = []
    for f in sorted(root.rglob("*.py")):
        pkg = f.relative_to(root).parts[0].removesuffix(".py")
        allowed = ALLOWED.get(pkg, set())
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"), str(f))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in WRITE_METHODS and node.func.attr not in allowed:
                    out.append(f"{f.relative_to(root)}:{node.lineno} calls .{node.func.attr}()")
            if (isinstance(node, ast.Constant) and isinstance(node.value, str) and "*cypher*" not in allowed
                    and re.search(r"\b(MATCH|RETURN|UNWIND|CALL)\b", node.value) and CYPHER_WRITE.search(node.value)):
                out.append(f"{f.relative_to(root)}:{node.lineno} Cypher write {node.value[:50]!r}")
    return out


def test_only_capture_writes_canonical_memory():
    assert offenders(SRC) == []


def test_guard_catches_a_bypass(tmp_path):
    (tmp_path / "capture").mkdir()
    (tmp_path / "capture" / "ok.py").write_text("store.create_memory(r)\n", encoding="utf-8")
    (tmp_path / "retrieval").mkdir()
    (tmp_path / "retrieval" / "bad.py").write_text(
        "store.update_memory(r, 1)\n"
        "store.driver.execute_query('MATCH (m:Memory) SET m.content = $c', {})\n"
        "store.driver.execute_query('MATCH (m:Memory) RETURN m', {})\n", encoding="utf-8")
    (tmp_path / "projector.py").write_text("store.ack_outbox([1])\nstore.delete_memory('n', 'x')\n", encoding="utf-8")
    bad = str(Path("retrieval") / "bad.py")
    assert offenders(tmp_path) == ["projector.py:2 calls .delete_memory()", f"{bad}:1 calls .update_memory()",
                                   f"{bad}:2 Cypher write 'MATCH (m:Memory) SET m.content = $c'"]