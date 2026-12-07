"""Scale corpus (WP-21; the WP-19 performance generator): synthetic project facts with unique entities.

Deliberately hard negatives: 12 templates in the fixture namespaces and scopes, so the labeled fixture queries are
answered among thousands of same-shaped facts (docs/perf.md, "Quality at scale"). Fixed seed; used by the gate's
`retrieval_scale` category (`humanai.eval.gate.scale_metrics`) and by `scripts/perf.py`.
"""
from __future__ import annotations

import random
import uuid
from datetime import datetime, timedelta, timezone

SEED = 20261204
IMPORT_BATCH = 1000  # records per capture-door import transaction
WINDOW_DAYS = 180    # a wide-window query's date range: wide enough to exceed [retrieval] time_prefilter_max_ids
YEAR = (datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 11, 27, tzinfo=timezone.utc))  # synth's dates

SYL = ["ka", "lo", "mi", "ra", "ven", "tor", "sel", "qui", "dan", "bri", "mo", "zen", "pa", "lu", "rex", "ti",
       "nor", "vel", "cas", "fi", "go", "har", "jun", "ost", "ple", "sun", "wy", "xan", "yor", "ell"]
PEOPLE = ["Ana Ruiz", "Ben Okafor", "Chen Wei", "Divya Nair", "Erik Holm", "Fatima Zahra", "Goran Petrov",
          "Hana Sato", "Ivo Novak", "Jade Brooks", "Kofi Mensah", "Lena Vogel", "Mateo Rossi", "Nia Clarke"]
DBS = ["PostgreSQL", "SQLite", "DynamoDB", "Redis", "Cassandra", "MongoDB", "ClickHouse", "MariaDB"]
SINKS = ["Loki", "Elasticsearch", "Datadog", "a rotating local file", "Splunk", "CloudWatch"]
LANGS = ["Python", "Rust", "Go", "TypeScript", "Java", "C#", "Kotlin", "Elixir"]
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
ERRS = ["a timeout talking to the cache", "an expired signing certificate", "a missing environment variable",
        "a flaky clock-dependent assertion", "an out-of-memory kill", "a schema migration that never ran"]
FIXES = ["the fixture was pinned", "the certificate was rotated", "the variable was added to CI",
         "the clock was injected", "the heap limit was raised", "the migration was re-applied"]
STYLES = ["short bullet points", "a changelog table", "plain prose with a summary first", "one line per ticket"]
FILLER = ["The team discussed this in the weekly sync and nobody objected.",
          "This came up again during the quarterly planning review.",
          "A note was added to the onboarding guide so new people see it early.",
          "Someone suggested revisiting it after the next major release, but no date was set.",
          "The decision was recorded in the project wiki with a link to the original thread.",
          "There is a dashboard panel for it, although few people look at it regularly."]

TEMPLATES = [  # (memory, query); {e} = unique entity
    ("{e} stores its records in {db}.", "which database does {e} keep its data in?"),
    ("The on-call owner for {e} this quarter is {p}.", "who is on call for {e}?"),
    ("{e} is deployed every {day} at {h}:00.", "on what day and time does {e} get released?"),
    ("Build {e} with `{tool} build --target {t}`.", "what command builds {e}?"),
    ("{e} exposes its health endpoint on port {port}.", "which port serves the {e} health check?"),
    ("The budget for {e} in Q{q} is {amt} dollars.", "how much money is allocated to {e} for Q{q}?"),
    ("Logs for {e} are shipped to {sink}.", "where do the logs of {e} end up?"),
    ("{e} was rewritten from {l1} to {l2} last year.", "what language is {e} written in now?"),
    ("On {date} the {e} test suite failed with {err} until {fix}.", "why did the {e} tests break on {date}?"),
    ("{p} asked that {e} release notes use {style}.", "how should the release notes for {e} be formatted?"),
    ("{e} must not be restarted during the {day} batch window.", "when is it unsafe to restart {e}?"),
    ("The staging copy of {e} runs at {e2}.internal:{port}.", "what is the staging address for {e}?"),
]


def _name(rng: random.Random, used: set[str]) -> str:
    while True:
        n = "".join(rng.choice(SYL) for _ in range(rng.choice((3, 4)))).capitalize()
        if n not in used:
            used.add(n)
            return n


def synth(n: int, rng: random.Random, used: set[str]) -> list[dict]:
    """n synthetic memories, each {key, ns, scope, content, query, entity, episodic, at}; 0-4 filler sentences."""
    out = []
    for _ in range(n):
        e = _name(rng, used)
        mem, q = rng.choice(TEMPLATES)
        d = datetime(2026, 1, 1) + timedelta(days=rng.randrange(330))
        i = rng.randrange(len(ERRS))
        v = dict(e=e, db=rng.choice(DBS), p=rng.choice(PEOPLE), day=rng.choice(DAYS), h=rng.randrange(6, 22),
                 tool=rng.choice(["make", "cargo", "gradle", "npm run", "just"]), t=rng.choice(["prod", "edge", "arm64"]),
                 port=rng.randrange(1025, 65000), q=rng.randrange(1, 5), amt=rng.randrange(5, 900) * 1000,
                 sink=rng.choice(SINKS), l1=rng.choice(LANGS), l2=rng.choice(LANGS), date=d.strftime("%B %d"),
                 err=ERRS[i], fix=FIXES[i], style=rng.choice(STYLES),
                 e2=e.lower())
        content = " ".join([mem.format(**v), *rng.sample(FILLER, rng.choice((0, 0, 1, 2, 4)))])
        at = d.replace(tzinfo=timezone.utc) + timedelta(hours=9, seconds=len(out) % 3600)  # no extra draw
        ns, scope = rng.choices([("orion", "project"), ("vega", "project"), ("me", "user")], [4, 3, 3])[0]
        out.append({"key": f"syn-{e}", "ns": ns, "scope": scope, "content": content, "query": q.format(**v),
                    "entity": e, "episodic": "{date}" in mem, "at": at})
    return out


def record(ns: str, x: dict, at: datetime):
    from humanai.contracts import MemoryRecord
    return MemoryRecord.model_validate({
        "id": str(uuid.uuid4()), "record_version": 1, "namespace": ns, "scope": x["scope"],
        "kind": "episodic" if x["episodic"] else "semantic", "content": x["content"], "entity_refs": [x["entity"]],
        "event_time": at.isoformat(), "recorded_time": at.isoformat(),
        "provenance": {"source_actor": "user", "source_type": "import"}, "epistemic_status": "user_asserted",
        "confidence": 0.9, "importance": 0.5, "salience": 0.5, "access": {"access_count": 0}, "lifecycle": "active",
        "revision": {}, "indexing": {"content_version": 1, "status": "pending"},
        "retention": {"sensitivity": "normal", "protected": False}, "attribution": {"mode": "direct"}})


def corpus(n: int, used: set[str]) -> tuple[list[dict], random.Random]:
    """The first n synthetic memories and the generator, positioned for the query samples below."""
    rng = random.Random(SEED)
    return synth(n, rng, used), rng


def _view(x: dict) -> dict:
    return {"ns": x["ns"] if x["ns"] != "me" else "orion", "scopes": ["project", "user"], "user_ns": "me"}


def synthetic_queries(items: list[dict], n: int, rng: random.Random) -> list[dict]:
    """n paraphrase queries, each labeled with its one memory (the perf report's synthetic set)."""
    return [{"query": x["query"], **_view(x), "relevant": [x["key"]], "set": "synthetic", "id": x["key"],
             "category": "synthetic"} for x in rng.sample(items, n)]


def window_queries(items: list[dict], n: int, rng: random.Random) -> list[dict]:
    """n queries about a dated episode, each with a WINDOW_DAYS date range around it, kept inside the corpus's
    dates, so the window holds thousands of other memories (more than the dense prefilter cap)."""
    span = timedelta(days=WINDOW_DAYS)
    out = []
    for x in rng.sample([x for x in items if x["episodic"]], n):
        start = min(max(x["at"] - span / 2, YEAR[0]), YEAR[1] - span)
        out.append({"query": x["query"], **_view(x), "relevant": [x["key"]], "set": "window", "id": x["key"],
                    "category": "wide_window", "time_range": (start, start + span)})
    return out
