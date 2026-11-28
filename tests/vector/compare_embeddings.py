"""WP-04 baseline-vs-alternative embedding comparison (SPEC 3). Run: uv run python tests/vector/compare_embeddings.py

Synthetic set (fixed seed): 40 facts, each with a paraphrased query that avoids the fact's key words,
plus 40 topical distractors that share vocabulary but answer a different question. Reports
recall@1/@5, MRR, single-query embed latency p50/p95 over 200 timed queries after warmup,
RSS growth on model load, and model size. Real models via the same EmbeddingProvider the index uses.
"""
import random
import statistics
import sys
import time

import numpy as np
import psutil

from humanai.embedding import EmbeddingProvider, model_dir
from humanai.settings import load

SEED = 20261128
PAIRS = [
    ("The user prefers tabs over spaces for indentation.", "how does the person like their code indented?"),
    ("Tests must be run from the repository root, not from the tests folder.", "where should I launch the test suite from?"),
    ("The user's daughter is named Maya and she is seven years old.", "how old is their kid?"),
    ("Neo4j for this app listens on port 7697 on loopback only.", "which port does the graph database use?"),
    ("The user dislikes long summaries at the end of answers.", "should I recap everything at the end of a reply?"),
    ("Deployments to production happen only on Tuesdays.", "what weekday do releases go live?"),
    ("The build failed because the Java version was 17 instead of 21.", "why did compilation break last time?"),
    ("The user is allergic to peanuts.", "any food restrictions I should know about?"),
    ("The project's main branch is protected and needs one review.", "can I push straight to main?"),
    ("The user wants commit messages prefixed with the work packet id.", "how should commit titles start?"),
    ("Backups are stored on the external drive labeled ARCHIVE.", "where do the backup copies live?"),
    ("The team standup is at 9:30 every weekday morning.", "when is the daily sync meeting?"),
    ("The user's favourite programming language is Rust.", "which language do they enjoy coding in most?"),
    ("The API rate limit is 50 requests per minute.", "how many calls can we make each minute?"),
    ("The user moved from Chicago to Denver in March.", "where do they live now?"),
    ("Windows Defender slows down pip installs on this machine.", "why is package installation sluggish here?"),
    ("The user prefers metric units for all measurements.", "should distances be in miles or kilometres?"),
    ("The quarterly report is due on the fifteenth of the month after quarter end.", "deadline for the quarter's write-up?"),
    ("Docker and virtual machines are forbidden on this workstation.", "can I spin up a container to run the database?"),
    ("The user reads email only in the afternoon.", "when will they see a message I send?"),
    ("The embedding model must run on CPU without a GPU.", "do we need graphics hardware for vectors?"),
    ("The cat's name is Biscuit and it needs medication twice a day.", "how often does the pet take its pills?"),
    ("The user wants answers in British English spelling.", "colour or color in my responses?"),
    ("The staging database is reset every Sunday night.", "when does the test environment get wiped?"),
    ("The user's manager is called Priya.", "who do they report to?"),
    ("Integration tests take about four minutes to finish.", "how long does the full slow test run last?"),
    ("The user drinks coffee black with no sugar.", "how do they take their morning brew?"),
    ("Passwords must never be printed in logs.", "is it okay to log the credential for debugging?"),
    ("The office Wi-Fi drops every day around noon.", "why does the network cut out at lunchtime?"),
    ("The user is learning Japanese and practices on weekends.", "what language are they studying?"),
    ("The marathon the user is training for is in October.", "when is their big race?"),
    ("Code reviews should focus on correctness before style.", "what matters most when checking a pull request?"),
    ("The laptop battery lasts only two hours now.", "how long can the notebook run unplugged?"),
    ("The user does not want notifications after 8 pm.", "can I ping them late in the evening?"),
    ("The invoice system exports CSV files with semicolons.", "what delimiter do the billing exports use?"),
    ("The user's birthday is on the 3rd of February.", "when should I wish them many happy returns?"),
    ("The flaky test is caused by a race in the file watcher.", "why does that one check fail randomly?"),
    ("The user prefers dark mode in every application.", "light or dark theme for the UI?"),
    ("The service must bind only to 127.0.0.1.", "should the server listen on all network interfaces?"),
    ("The user plays guitar in a jazz trio on Fridays.", "what do they do musically at the end of the week?"),
]
DISTRACTORS = [
    "Spaces in file paths must be quoted in PowerShell.", "The tests folder contains fixtures generated with a seed.",
    "Maya is also the name of a 3D modelling program.", "Port 7687 is Neo4j's default Bolt port.",
    "Long-running summaries are generated during idle time.", "Tuesday's meeting was cancelled.",
    "Java 21 is a long-term support release.", "Peanut butter is a common sandwich spread.",
    "The main function parses command-line arguments.", "Work packets are listed in PLAN.md.",
    "The archive format is zip.", "Morning light improves alertness.", "Rust is a reddish-brown iron oxide.",
    "Minute details matter in contracts.", "Denver is known as the Mile High City.",
    "Windows Update restarts the machine at night.", "The metric for retrieval quality is recall at five.",
    "Quarterly taxes are paid four times a year.", "Containers ship goods across oceans.",
    "Email clients support rich text.", "GPUs accelerate deep learning training.",
    "Biscuits are baked at high temperature.", "British weather is famously changeable.",
    "Sunday is the first day of the week in some calendars.", "Managers approve vacation requests.",
    "Four minutes is the record for the mile.", "Coffee beans are roasted seeds.",
    "Logs rotate after reaching ten megabytes.", "Noon is twelve o'clock in the day.",
    "Japanese cuisine includes sushi and ramen.", "October is the tenth month.",
    "Style guides recommend consistent naming.", "Battery chemistry affects lifespan.",
    "Notifications can be grouped by app.", "CSV stands for comma-separated values.",
    "February is the shortest month.", "File watchers detect changes on disk.",
    "Dark matter makes up much of the universe.", "127.0.0.1 is the loopback address.",
    "Jazz originated in New Orleans.",
]


def evaluate(name: str) -> dict:
    s, layout = load()
    proc = psutil.Process()
    rss0 = proc.memory_info().rss
    t0 = time.perf_counter()
    e = EmbeddingProvider(s, layout, name)
    e.embed(["warmup"])
    load_s = time.perf_counter() - t0
    rss = proc.memory_info().rss - rss0
    corpus = [f for f, _ in PAIRS] + DISTRACTORS
    order = list(range(len(corpus)))
    random.Random(SEED).shuffle(order)
    docs = e.embed([corpus[i] for i in order])
    pos = {orig: k for k, orig in enumerate(order)}
    queries = e.embed([q for _, q in PAIRS], query=True)
    ranks = []
    for qi, qv in enumerate(queries):
        ranking = np.argsort(-(docs @ qv))
        ranks.append(int(np.where(ranking == pos[qi])[0][0]) + 1)
    timed = [q for _, q in PAIRS] * 5  # 200 timed single queries after warmup
    lat = []
    for q in timed:
        t = time.perf_counter()
        e.embed([q], query=True)
        lat.append((time.perf_counter() - t) * 1000)
    lat.sort()
    size = sum((model_dir(layout, e.cfg) / f).stat().st_size for f in e.cfg.files) / 1e6
    return {"model": name, "recall@1": sum(r == 1 for r in ranks) / len(ranks),
            "recall@5": sum(r <= 5 for r in ranks) / len(ranks), "mrr": statistics.fmean(1 / r for r in ranks),
            "p50_ms": lat[len(lat) // 2], "p95_ms": lat[int(len(lat) * 0.95) - 1], "load_s": load_s,
            "rss_mb": rss / 1e6, "size_mb": size}


def main() -> int:
    rows = [evaluate(n) for n in ("minilm", "bge_small")]
    cols = ["model", "recall@1", "recall@5", "mrr", "p50_ms", "p95_ms", "load_s", "rss_mb", "size_mb"]
    print(f"{len(PAIRS)} queries, {len(PAIRS) + len(DISTRACTORS)} docs, seed {SEED}, 200 timed queries per model")
    print("| " + " | ".join(cols) + " |\n|" + " --- |" * len(cols))
    for r in rows:
        print("| " + " | ".join(r[c] if isinstance(r[c], str) else f"{r[c]:.3f}" for c in cols) + " |")
    return 0


if __name__ == "__main__":
    sys.exit(main())
