"""Single egress door (SPEC 3.2, AGENTS law 5): only `humanai.cognition.egress` calls `Reasoner.transmit`, and
provider SDKs are imported only inside `humanai.providers` (the adapters, WP-13+). Fails on any bypass.
"""
import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit
SRC = Path(__file__).resolve().parents[2] / "src" / "humanai"
DOOR = Path("cognition") / "egress.py"
PROVIDER_SDKS = {"anthropic", "openai", "claude_agent_sdk", "claude_code_sdk", "openai_codex", "codex"}


def egress_offenders(root: Path) -> list[str]:
    out = []
    for f in sorted(root.rglob("*.py")):
        rel = f.relative_to(root)
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"), str(f))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "transmit" \
                    and rel != DOOR:
                out.append(f"{rel}:{node.lineno} calls .transmit() outside the egress door")
            mods = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            for m in mods:
                if m.split(".")[0] in PROVIDER_SDKS and rel.parts[0] != "providers":
                    out.append(f"{rel}:{node.lineno} imports provider SDK {m!r} outside humanai.providers")
    return out


def test_only_the_egress_door_transmits():
    assert egress_offenders(SRC) == []


def test_egress_guard_catches_a_bypass(tmp_path):
    (tmp_path / "cognition").mkdir()
    (tmp_path / "cognition" / "egress.py").write_text("reasoner.transmit(p, max_tokens=1)\n", encoding="utf-8")
    (tmp_path / "providers").mkdir()
    (tmp_path / "providers" / "claude.py").write_text("import anthropic\n", encoding="utf-8")
    (tmp_path / "retrieval").mkdir()
    (tmp_path / "retrieval" / "bad.py").write_text(
        "from openai import OpenAI\nself.reasoner.transmit(prompt, max_tokens=9)\n", encoding="utf-8")
    bad = str(Path("retrieval") / "bad.py")
    assert egress_offenders(tmp_path) == [f"{bad}:1 imports provider SDK 'openai' outside humanai.providers",
                                          f"{bad}:2 calls .transmit() outside the egress door"]
