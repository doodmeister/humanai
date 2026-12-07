"""Machine-readable regression scorecard (SPEC 11.1, 11.2): statuses, categories, scenarios, the gate verdict.

Statuses: `passed`, `degraded` (a reported miss that is not a correctness failure, e.g. latency), `failed`,
`not_run` (never counted as passed). The gate fails when any required category in scope is `failed` or `not_run`;
model-assisted checks are required only when a provider was configured for the run (`--live`), otherwise they
are `not_run` with the reason and never become a pass.
"""
from __future__ import annotations

import json
import platform
import sys
import tomllib
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from importlib import metadata

SCORECARD_VERSION = 1
PASSED, DEGRADED, FAILED, NOT_RUN = "passed", "degraded", "failed", "not_run"
_RANK = {FAILED: 3, NOT_RUN: 2, DEGRADED: 1, PASSED: 0}

# SPEC 11.2 categories, in report order. `scope` says which part of the gate produces them.
CATEGORIES = {
    "invariants": ("Deterministic invariants", "suites+core"),
    "claim_receipt": ("Claim vs receipt", "core"),
    "retrieval": ("Retrieval, held-out", "core"),
    "retrieval_scale": ("Retrieval, held-out at 10,000 memories", "core"),
    "false_memory": ("False-memory resistance", "core"),
    "belief_revision": ("Contradiction repair / belief revision", "core"),
    "longitudinal": ("Longitudinal continuity", "core"),
    "ablation": ("Personality/attention/drive ablation", "core"),
    "executive": ("Executive outcomes", "suites"),
    "procedure": ("Procedure learning", "suites"),
    "model_assisted": ("Model-assisted checks", "live"),
    "latency": ("Latency targets", "core"),
}
REPORT_ONLY = {"latency"}  # a miss is `degraded`, never `failed`


@dataclass
class Check:
    name: str
    status: str
    detail: str = ""
    scenarios: tuple[str, ...] = ()
    component: str = ""  # the component a failure diagnoses (embedding, neo4j, selfstate, ...)


@dataclass
class Category:
    id: str
    status: str = NOT_RUN
    required: bool = True
    metrics: dict = field(default_factory=dict)
    threshold: dict = field(default_factory=dict)
    checks: list[Check] = field(default_factory=list)
    reason: str = ""  # why not run

    @property
    def title(self) -> str:
        return CATEGORIES[self.id][0]


def worst(statuses) -> str:
    s = list(statuses)
    return max(s, key=_RANK.__getitem__) if s else NOT_RUN


def ratio(k: int, n: int) -> float:
    return k / n if n else 0.0


def settle(c: Category) -> Category:
    """Category status from its checks (a category with no checks stays `not_run`)."""
    if c.checks:
        c.status = worst(x.status for x in c.checks)
        if c.id in REPORT_ONLY and c.status == FAILED:
            c.status = DEGRADED
    return c


def diagnosis(cats: dict[str, Category]) -> list[str]:
    out = []
    for c in cats.values():
        for x in c.checks:
            if x.status == FAILED:
                out.append(f"{c.id}: {x.component or '?'}: {x.name}: {x.detail}"[:600])
        if c.status == NOT_RUN and c.required:
            out.append(f"{c.id}: not run: {c.reason or 'no result'}")
    return out


def verdict(cats: dict[str, Category], in_scope: set[str]) -> tuple[bool, list[str]]:
    """(gate passed, reasons). Required categories in scope must be `passed` or `degraded`."""
    bad = [f"{c.id} {c.status}" + (f" ({c.reason})" if c.reason else "") for c in cats.values()
           if c.id in in_scope and c.required and c.status in (FAILED, NOT_RUN)]
    return not bad, bad


def scenarios(cats: dict[str, Category], homes: dict[str, list[str]]) -> dict[str, dict]:
    """Per-scenario outcome (SPEC 11.1: publish per scenario, never hide one behind an average)."""
    out = {}
    for sid, home in homes.items():
        got = [(c.id, x) for c in cats.values() for x in c.checks if sid in x.scenarios]
        st = worst(x.status for _, x in got) if got else NOT_RUN
        counts = {k: sum(x.status == k for _, x in got) for k in (PASSED, DEGRADED, FAILED, NOT_RUN)}
        out[sid] = {"status": st, "counts": counts, "checks": [f"{cid}/{x.name}: {x.status}" for cid, x in got],
                    "home": home}
    return out


def versions(s, layout) -> dict:
    def v(dist):
        try:
            return metadata.version(dist)
        except metadata.PackageNotFoundError:
            return None
    m = s.embedding.models[s.embedding.active]
    return {"humanai": v("humanai"), "python": sys.version.split()[0], "os": platform.platform(),
            "machine": platform.machine(), "neo4j": s.neo4j.version, "embedding_model": s.embedding.active,
            "embedding_repo": getattr(m, "repo", None), "embedding_revision": m.revision,
            **{d: v(d) for d in ("neo4j", "lancedb", "onnxruntime", "fastapi", "claude-agent-sdk", "openai-codex")},
            "settings_version": s.settings_version}


def config_diff(defaults: dict, effective: dict, prefix: str = "") -> dict:
    """Keys whose effective value differs from the shipping defaults (dotted path -> value)."""
    out = {}
    for k, v in effective.items():
        p = f"{prefix}{k}"
        d = defaults.get(k)
        if isinstance(v, dict) and isinstance(d, dict):
            out.update(config_diff(d, v, p + "."))
        elif v != d:
            out[p] = v
    return out


def build(cats: dict[str, Category], *, scope: str, in_scope: set[str], homes: dict, s, layout, overrides: dict,
          thresholds: dict, mode: dict, started: datetime, live: list[str]) -> dict:
    from humanai.settings import DEFAULTS
    ok, reasons = verdict(cats, in_scope)
    defaults = tomllib.loads(DEFAULTS.read_text(encoding="utf-8"))
    eff = s.model_dump(mode="json")
    differs = config_diff(defaults, eff)
    return {
        "scorecard_version": SCORECARD_VERSION, "thresholds_version": thresholds.get("thresholds_version"),
        "started_at": started.isoformat(), "finished_at": datetime.now(timezone.utc).isoformat(),
        "scope": scope, "complete": in_scope == set(CATEGORIES) - ({"model_assisted"} if not live else set()),
        "gate": {"passed": ok, "reasons": reasons, "diagnosis": diagnosis(cats)},
        "versions": versions(s, layout),
        "configuration": {"gate_overrides": overrides,
                          "differs_from_shipping_defaults": {k: v for k, v in differs.items() if k not in overrides}},
        "mode": mode, "live_providers": live,
        "categories": {k: {**{x: y for x, y in asdict(c).items() if x not in ("id", "checks")}, "title": c.title,
                           "checks": [asdict(x) for x in c.checks]} for k, c in cats.items()},
        "scenarios": scenarios(cats, homes),
    }


def table(card: dict) -> str:
    rows = ["| category | status | metrics | failing checks |", "| --- | --- | --- | --- |"]
    for k, c in card["categories"].items():
        m = ", ".join(f"{a}={b:.3f}" if isinstance(b, float) else f"{a}={b}" for a, b in c["metrics"].items()
                      if not isinstance(b, (dict, list)))
        bad = [x["name"] for x in c["checks"] if x["status"] in (FAILED, DEGRADED)]
        rows.append(f"| {c['title']} | {c['status']}{' (' + c['reason'] + ')' if c['reason'] else ''} | {m} | "
                    f"{'; '.join(bad)[:300]} |")
    sc = card["scenarios"]
    rows += ["", "| scenario | status | passed/degraded/failed/not run |", "| --- | --- | --- |",
             *(f"| {k} | {v['status']} | {'/'.join(str(n) for n in v['counts'].values())} |" for k, v in sc.items())]
    g = card["gate"]
    rows += ["", f"gate: {'PASSED' if g['passed'] else 'FAILED'} (scope {card['scope']})"]
    rows += [f"  - {r}" for r in g["reasons"]] + [f"  diagnosis: {d}" for d in g["diagnosis"]]
    return "\n".join(rows)


def dumps(card: dict) -> str:
    return json.dumps(card, indent=1, default=str, ensure_ascii=False)
