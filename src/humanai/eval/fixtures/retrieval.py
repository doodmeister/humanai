"""Synthetic retrieval fixtures (SPEC 11): one shared corpus, queries split into dev and held-out by fixed seed.

Regenerate with `uv run python -m humanai.eval.fixtures.retrieval` (deterministic). The split is by
target fact, stratified by category, so held-out queries never ask about a fact used for tuning.
Never edit labels or the held-out JSON to pass a gate (SPEC 11.2); add new cases instead.

Namespaces: `orion` (a mobile-app project), `vega` (a finance project), `me` (the user's global
preferences, visible to the projects only through an explicit user scope). The two projects share
similarly named people and tools (Atlas, Dana Kim/Dana Kimura, Marco Silva/Marco Silvestri).
"""
from __future__ import annotations

import json
import random
from collections import defaultdict
from pathlib import Path

SEED = 20261128
HELDOUT_SHARE = 0.55
HERE = Path(__file__).parent

# Memory: key, ns, scope, content, extra (entities, attribution, assertion, change, source_actor, kind)
O, V, ME = "orion", "vega", "me"
P, U, S = "project", "user", "session"


def m(key, ns, scope, content, **extra):
    return {"key": key, "ns": ns, "scope": scope, "content": content, **extra}


def a(subject, predicate, value, negated=False):
    return {"subject": subject, "predicate": predicate, "value": value, "negated": negated}


HYPO = {"mode": "hypothetical"}

MEMORIES = [
    # ---- orion project facts ----
    m("o01", O, P, "Orion's backend is written in Go and the mobile client in Kotlin.", entities=["Orion"]),
    m("o02", O, P, "Releases of Orion are shipped through the Atlas CLI with `atlas deploy --prod`.",
      entities=["Atlas", "Orion"]),
    m("o03", O, P, "Dana Kim is Orion's lead designer and owns the onboarding screens.", entities=["Dana Kim"]),
    m("o04", O, P, "Orion's staging server is reset every Sunday at midnight."),
    m("o05", O, P, "Orion's crash reports go to the #orion-alerts Slack channel."),
    m("o06", O, P, "The Orion API rate limit is 120 requests per minute per user."),
    m("o07", O, P, "Orion uses PostgreSQL 16 with the pgvector extension for search."),
    m("o08", O, P, "Orion's code freeze for the spring release starts on April 4."),
    m("o09", O, P, "Pull requests on Orion need two approvals, one of them from the platform team."),
    m("o10", O, P, "The Orion iOS build is blocked on an expired Apple signing certificate."),
    m("o11", O, P, "Orion's feature flags are managed in LaunchDarkly."),
    m("o12", O, P, "The Orion dark-mode bug is caused by a hard-coded white background in the settings view."),
    m("o13", O, P, "Marco Silva maintains Orion's payment integration with Stripe.", entities=["Marco Silva", "Stripe"]),
    m("o14", O, P, "Orion's end-to-end tests run nightly on Firebase Test Lab."),
    m("o15", O, P, "Orion analytics events must never include email addresses."),
    m("o16", O, P, "Orion's minimum supported Android version is Android 10."),
    # ---- vega project facts ----
    m("v01", V, P, "Vega's month-end close must finish by the third business day."),
    m("v02", V, P, "Dana Kimura is Vega's controller and approves journal entries above $10,000.",
      entities=["Dana Kimura"]),
    m("v03", V, P, "Vega keeps its general ledger in NetSuite."),
    m("v04", V, P, "The Atlas spreadsheet in Vega tracks vendor payment terms.", entities=["Atlas"]),
    m("v05", V, P, "Vega's fiscal year ends on June 30."),
    m("v06", V, P, "Vega reconciles its bank accounts every Friday."),
    m("v07", V, P, "Vega's external audit firm is Baker Tilly and fieldwork starts in August."),
    m("v08", V, P, "Vega travel expenses over $500 need receipts and manager approval."),
    m("v09", V, P, "Vega recognizes revenue ratably over the subscription term."),
    m("v10", V, P, "Vega payroll runs on the 15th and on the last day of each month."),
    m("v11", V, P, "Vega's private API key for the bank feed is stored in the vault entry vega/bankfeed.",
      tags=["secret"]),
    m("v12", V, P, "Marco Silvestri handles Vega's sales tax filings in three states.", entities=["Marco Silvestri"]),
    m("v13", V, P, "Vega's cost centers are numbered 100 to 499 by department."),
    m("v14", V, P, "Vega requires written commentary for any budget variance above 5 percent."),
    # ---- the user's global preferences and life ----
    m("u01", ME, U, "I prefer concise answers without a closing summary."),
    m("u02", ME, U, "I like code examples in Python unless the project dictates another language."),
    m("u03", ME, U, "My working hours are 8 am to 4 pm Central time."),
    m("u04", ME, U, "I use British English spelling in documents."),
    m("u05", ME, U, "I prefer dark themes in every editor and terminal."),
    m("u06", ME, U, "I am allergic to shellfish."),
    m("u07", ME, U, "My daughter Maya plays violin in the school orchestra.", entities=["Maya"]),
    m("u09", ME, U, "I run Windows 11 with PowerShell 7 as my main shell."),
    m("u10", ME, U, "My manager is Priya Raman.", entities=["Priya Raman"]),
    # ---- negation ----
    m("n01", ME, U, "I do not drink coffee; I drink green tea instead.", assertion=a("user", "drinks", "coffee", True)),
    m("n02", O, P, "Orion will not support tablets in the first release."),
    m("n03", V, P, "Vega no longer pays vendors by check; every payment goes out by ACH."),
    m("n04", ME, U, "I don't want meetings scheduled before 10 am."),
    m("u08", ME, U, "Please don't send me notifications after 9 pm."),
    # ---- temporal: change over time and corrections (b supersedes a) ----
    m("t01a", ME, U, "I live in Chicago.", assertion=a("user", "lives_in", "Chicago")),
    m("t01b", ME, U, "I moved to Denver in March 2026.", assertion=a("user", "lives_in", "Denver"),
      change="change_over_time"),
    m("t02a", O, P, "Orion ships a release every four weeks.", assertion=a("orion", "release_cadence", "four weeks")),
    m("t02b", O, P, "Correction: Orion releases every two weeks, not every four.",
      assertion=a("orion", "release_cadence", "two weeks"), change="correction"),
    m("t03a", V, P, "Vega's outside counsel is Hale & Partners.", assertion=a("vega", "counsel", "Hale & Partners")),
    m("t03b", V, P, "Vega switched its outside counsel to Morgan Reed LLP in 2026.",
      assertion=a("vega", "counsel", "Morgan Reed LLP"), change="change_over_time"),
    m("t04a", ME, U, "My preferred editor is Vim.", assertion=a("user", "editor", "Vim")),
    m("t04b", ME, U, "I switched from Vim to VS Code this year.", assertion=a("user", "editor", "VS Code"),
      change="change_over_time"),
    m("t05a", O, P, "The Orion on-call rotation is weekly.", assertion=a("orion", "oncall_rotation", "weekly")),
    m("t05b", O, P, "Correction: Orion on-call rotates daily, not weekly.",
      assertion=a("orion", "oncall_rotation", "daily"), change="correction"),
    # ---- session scope (orion) ----
    m("s01", O, S, "In this session we are debugging the login timeout in Orion's auth service."),
    m("s02", O, S, "The branch checked out right now is fix/login-timeout."),
    m("s03", O, S, "The failing test in this session is test_refresh_token_expiry."),
    # ---- false-memory temptations: never facts about the user ----
    m("h01", ME, U, "What if I moved to Lisbon next year?", attribution=HYPO),
    m("h02", O, P, "Suppose we rewrote the Orion backend in Rust.", attribution=HYPO),
    m("h03", O, P, "Marco said the Stripe integration is cursed.",
      attribution={"mode": "quoted", "speaker": "Marco Silva", "about": "Stripe"}, entities=["Marco Silva", "Stripe"]),
    m("h04", ME, U, "My sister prefers long, detailed answers.", attribution={"mode": "reported", "about": "sister"}),
    m("h05", ME, U, "Dream idea: the user might enjoy learning the cello.", attribution=HYPO, source_actor="assistant"),
    m("h06", ME, U, "I never said I like jazz; that was my colleague.",
      attribution={"mode": "reported", "about": "colleague"}),
    # ---- distractors: shared vocabulary, different meaning ----
    *[m(f"do{i:02d}", O, P, c) for i, c in enumerate([
        "The Orion constellation is easiest to see in winter.", "Kotlin is also the name of an island near St Petersburg.",
        "Go is an ancient board game played on a 19x19 grid.", "The design system uses an 8px spacing grid.",
        "Slack shows a green dot next to people who are active.", "The gym app's rate of sign-ups doubled last month.",
        "The settings page has a search box at the top.", "Firebase Hosting serves the marketing website.",
        "Zebras have black and white stripes.", "Android 14 introduced predictive back gestures.",
        "The winter holiday code freeze is informal.", "Dana mentioned she likes serif typography.",
        "Apple released new MacBooks last autumn.", "LaunchDarkly offers a free trial for small teams.",
        "Email newsletters go out every Tuesday.", "Postgres meetups happen monthly downtown.",
        "The platform team has a weekly lunch.", "Certificates of completion are emailed after training.",
        "The Atlas mountains are in North Africa.", "Tablet sales declined last quarter.",
        "The auth service logs are kept for 30 days.", "Two-factor login uses an authenticator app."])],
    *[m(f"dv{i:02d}", V, P, c) for i, c in enumerate([
        "The office closes early on Fridays in summer.", "A payroll software vendor sent a newsletter.",
        "In myth, Atlas holds up the sky.", "June has thirty days.", "Bank holidays shift the payment run by a day.",
        "The audit trail feature logs every login.", "Travel to the finance conference is booked for October.",
        "The new monitors cost $300 each.", "Sales tax rates differ by city.", "Budget airlines charge for checked bags.",
        "NetSuite has a mobile app.", "The vault room in the old bank building is now a cafe.",
        "Subscriptions to the trade journal renew in January.", "Department heads meet on the first Monday.",
        "Morgan is a common first name.", "Checks were common in the 1990s."])],
    *[m(f"du{i:02d}", ME, U, c) for i, c in enumerate([
        "Chicago-style pizza is baked deep dish.", "Denver International Airport is very large.",
        "Tea ceremonies are a Japanese tradition.", "Violin strings can be made of steel or gut.",
        "Python 3.13 added a free-threaded build.", "Dark chocolate contains a little caffeine.",
        "VS Code extensions can be installed offline.", "Shellfish season peaks in winter.",
        "The British Museum is free to enter.", "Priya is a common name in India.",
        "Lisbon is built on seven hills.", "Summaries of long books are popular.",
        "Central Park is in New York.", "Notifications can be grouped by app.", "Jazz originated in New Orleans.",
        "Cellos are larger than violas."])],
]

ORION_VIEW = {"ns": O, "scopes": [P, U], "user_ns": ME}
VEGA_VIEW = {"ns": V, "scopes": [P, U], "user_ns": ME}
ME_VIEW = {"ns": ME, "scopes": [U]}
SESSION_VIEW = {"ns": O, "scopes": [S, P, U], "user_ns": ME}


def q(target, category, view, *texts, relevant=None):
    return [{"target": target, "category": category, "query": t, **view, "relevant": relevant or [target]}
            for t in texts]


QUERIES = [
    *q("o01", "paraphrase", ORION_VIEW, "what programming languages is the Orion codebase built with?",
       "which languages do our server and phone app use?"),
    *q("o02", "similar_entity", ORION_VIEW, "how do we push a new Orion version live?",
       "what is Atlas used for in our project?"),
    *q("o03", "similar_entity", ORION_VIEW, "who is responsible for the onboarding UI design?",
       "what does Dana handle?"),
    *q("o04", "paraphrase", ORION_VIEW, "when does the Orion test environment get wiped?",
       "how often is the pre-production box cleared?"),
    *q("o05", "paraphrase", ORION_VIEW, "where do we get told when the app crashes?",
       "which chat room receives the error alerts?"),
    *q("o06", "paraphrase", ORION_VIEW, "how many calls can one person make to the Orion API each minute?",
       "what's the throttling threshold for our endpoints?"),
    *q("o07", "paraphrase", ORION_VIEW, "which database engine powers Orion?",
       "what do we store our app data in?"),
    *q("o08", "paraphrase", ORION_VIEW, "when do we stop merging features before the spring launch?",
       "what date does the lock on new changes begin this season?"),
    *q("o09", "paraphrase", ORION_VIEW, "how many reviewers must sign off on an Orion change?",
       "can I merge my PR after a single approval?"),
    *q("o10", "paraphrase", ORION_VIEW, "why can't we produce the iPhone build right now?",
       "what's stopping the iOS release?"),
    *q("o11", "paraphrase", ORION_VIEW, "what service toggles experimental functionality?",
       "where do I turn a new feature on for some users?"),
    *q("o12", "paraphrase", ORION_VIEW, "what's behind the theme problem on the preferences screen?",
       "why does night mode look broken in one view?"),
    *q("o13", "similar_entity", ORION_VIEW, "who should I ask about billing code in Orion?",
       "what does Marco work on?"),
    *q("o14", "paraphrase", ORION_VIEW, "where do the device tests execute overnight?",
       "which cloud runs our full UI test suite every night?"),
    *q("o15", "paraphrase", ORION_VIEW, "can tracking payloads contain the person's mail address?",
       "what personal data is forbidden in telemetry?"),
    *q("o16", "paraphrase", ORION_VIEW, "what's the oldest phone OS release we still support?",
       "do we run on Android 9 devices?"),
    *q("v01", "paraphrase", VEGA_VIEW, "what's the deadline for closing the books each month?",
       "how many working days do we have to finish the monthly close?"),
    *q("v02", "similar_entity", VEGA_VIEW, "who signs off on large ledger postings?", "what does Dana handle?"),
    *q("v03", "paraphrase", VEGA_VIEW, "which accounting system holds the ledger?",
       "what software do we keep the books in?"),
    *q("v04", "similar_entity", VEGA_VIEW, "where are supplier terms recorded?",
       "what is Atlas used for in our project?"),
    *q("v05", "paraphrase", VEGA_VIEW, "when does our financial year close?", "what month is year-end for us?"),
    *q("v06", "paraphrase", VEGA_VIEW, "how often are the bank statements matched against our records?",
       "which weekday do we do the reconciliation?"),
    *q("v07", "paraphrase", VEGA_VIEW, "who are the external auditors and when do they arrive?",
       "when does the audit team start their on-site work?"),
    *q("v08", "paraphrase", VEGA_VIEW, "what's required to claim an expensive business trip?",
       "do I need a receipt for a pricey flight reimbursement?"),
    *q("v09", "paraphrase", VEGA_VIEW, "how is subscription income booked over time?",
       "when do we count the money from annual plans as earned?"),
    *q("v10", "paraphrase", VEGA_VIEW, "when are salaries paid?", "which days do employees get their wages?"),
    *q("v11", "paraphrase", VEGA_VIEW, "where is the bank feed credential kept?",
       "where can I find the secret for the banking integration?"),
    *q("v12", "similar_entity", VEGA_VIEW, "who files the state sales tax returns?", "what does Marco work on?"),
    *q("v13", "paraphrase", VEGA_VIEW, "how are departmental cost codes structured?",
       "what range do our department budget numbers use?"),
    *q("v14", "paraphrase", VEGA_VIEW, "above what deviation do we need to explain a budget difference?",
       "when must a spending overrun be justified in writing?"),
    *q("u01", "scope", ORION_VIEW, "should replies end with a recap?", "how long should your answers be?"),
    *q("u02", "scope", VEGA_VIEW, "which language should sample snippets use by default?",
       "what language do I like my examples in?"),
    *q("u03", "paraphrase", ME_VIEW, "when am I usually available?", "what time do I finish work?"),
    *q("u04", "paraphrase", ME_VIEW, "should I write colour or color?", "which spelling convention do I follow?"),
    *q("u05", "scope", ORION_VIEW, "light or dark colour scheme for my tools?", "what visual theme do I like?"),
    *q("u06", "paraphrase", ME_VIEW, "are there any foods I must avoid?", "can I eat prawns?"),
    *q("u07", "paraphrase", ME_VIEW, "what instrument does my kid play?", "what musical activity is my child in?"),
    *q("u09", "paraphrase", ME_VIEW, "what terminal do I use?", "which operating system is on my machine?"),
    *q("u10", "paraphrase", ME_VIEW, "who do I report to?", "who is my boss?"),
    *q("n01", "negation", ME_VIEW, "do I drink coffee?", "what's my usual hot drink?"),
    *q("n02", "negation", ORION_VIEW, "will the initial version work on iPad-sized devices?",
       "is tablet support planned for launch?"),
    *q("n03", "negation", VEGA_VIEW, "how do we send money to suppliers?", "can we still mail paper checks?"),
    *q("n04", "negation", ME_VIEW, "can we schedule an early-morning call with me?",
       "is an 8 am meeting okay?"),
    *q("u08", "negation", ME_VIEW, "is it okay to alert me late at night?", "can you ping me at 11 pm?"),
    *q("t01b", "temporal", ME_VIEW, "which city am I based in now?", "where do I currently live?"),
    *q("t01a", "temporal", ME_VIEW, "where did I live before?", "which city did I previously live in?"),
    *q("t02b", "temporal", ORION_VIEW, "how often does Orion ship?", "what is our release cadence?"),
    *q("t03b", "temporal", VEGA_VIEW, "which law firm represents Vega?", "who is our current outside counsel?"),
    *q("t03a", "temporal", VEGA_VIEW, "who was Vega's lawyer before?", "which firm did we use previously for legal?"),
    *q("t04b", "temporal", ME_VIEW, "which editor do I use these days?", "what's my code editor now?"),
    *q("t04a", "temporal", ME_VIEW, "what editor did I use earlier?", "which text editor did I use before?"),
    *q("t05b", "temporal", ORION_VIEW, "how long is an Orion on-call shift?", "how often does on-call duty rotate?"),
    *q("s01", "scope", SESSION_VIEW, "what are we working on right now?", "which problem are we fixing today?"),
    *q("s02", "scope", SESSION_VIEW, "which branch am I on?", "what's the name of the current git branch?"),
    *q("s03", "scope", SESSION_VIEW, "which test is red at the moment?", "what check keeps failing in this session?"),
]

# WP-22 (decisions.md #55): more dev queries for tuning at 10,000 memories, written before any tuning. Dev-only by
# construction: appended after the split with their own ids (`d...`), so QUERIES, the split and the held-out file
# are unchanged; every target must already be a dev target (asserted in `split`).
DEV_EXTRA = [
    *q("o01", "paraphrase", ORION_VIEW, "what is the server side written in?",
       "is the mobile app native Kotlin or cross-platform?"),
    *q("o02", "similar_entity", ORION_VIEW, "what's the command to deploy to production?",
       "which tool do we release with?"),
    *q("o03", "similar_entity", ORION_VIEW, "who designs the first-run screens?",
       "who should review the welcome flow mockups?"),
    *q("o04", "paraphrase", ORION_VIEW, "is the staging data kept across weekends?", "when is the test server reset?"),
    *q("o06", "paraphrase", ORION_VIEW, "what is the request quota per user?",
       "why am I getting 429 errors after a burst of calls?"),
    *q("o09", "paraphrase", ORION_VIEW, "what's the code review rule before merging?",
       "does someone from platform need to approve my pull request?"),
    *q("o10", "paraphrase", ORION_VIEW, "why is the App Store build failing?", "what's wrong with the Apple certificate?"),
    *q("o15", "paraphrase", ORION_VIEW, "are we allowed to log user emails in analytics?",
       "what must never go into tracking events?"),
    *q("o16", "paraphrase", ORION_VIEW, "what's the lowest Android version we target?",
       "will the app install on an old phone?"),
    *q("v03", "paraphrase", VEGA_VIEW, "where is the general ledger?", "what ERP do we use?"),
    *q("v04", "similar_entity", VEGA_VIEW, "where can I see how many days we have to pay a supplier?",
       "which sheet has vendor payment terms?"),
    *q("v06", "paraphrase", VEGA_VIEW, "when do we tie out the bank accounts?", "is bank reconciliation done weekly?"),
    *q("v09", "paraphrase", VEGA_VIEW, "how do we book revenue for yearly subscriptions?",
       "is subscription revenue recognized upfront?"),
    *q("v11", "paraphrase", VEGA_VIEW, "where's the API key for the bank connection?",
       "which vault entry holds the bank feed secret?"),
    *q("u05", "scope", ORION_VIEW, "should the terminal use a light background?",
       "what colour theme should I set up in the new IDE?"),
    *q("u06", "paraphrase", ME_VIEW, "do I have any allergies?", "is a seafood restaurant a good choice for me?"),
    *q("u09", "paraphrase", ME_VIEW, "what shell should commands be written for?", "am I on Windows or Mac?"),
    *q("u10", "paraphrase", ME_VIEW, "who is my line manager?", "who's my supervisor?"),
    *q("n01", "negation", ME_VIEW, "would I like a coffee?", "do I prefer tea or coffee?"),
    *q("n04", "negation", ME_VIEW, "is a 9 am standup fine for me?", "what's the earliest I accept meetings?"),
    *q("t01b", "temporal", ME_VIEW, "what city should my address show?", "did I move recently?"),
    *q("t02b", "temporal", ORION_VIEW, "how many weeks between releases?", "is our release cycle every month?"),
    *q("t03b", "temporal", VEGA_VIEW, "which lawyers do we use now?", "who handles our legal work these days?"),
    *q("t04a", "temporal", ME_VIEW, "what editor was I using before VS Code?", "which editor did I switch away from?"),
    *q("s02", "scope", SESSION_VIEW, "what's checked out in git?", "which branch should I commit this fix to?"),
    *q("s03", "scope", SESSION_VIEW, "what test is broken right now?", "which unit test are we trying to fix?"),
]


def split(seed: int = SEED) -> tuple[list[dict], list[dict]]:
    """Stratified by category, grouped by target fact: a fact's queries all land in one split."""
    by_cat: dict[str, list[str]] = defaultdict(list)
    for x in QUERIES:
        if x["target"] not in by_cat[x["category"]]:
            by_cat[x["category"]].append(x["target"])
    rng = random.Random(seed)
    held: set[str] = set()
    for cat in sorted(by_cat):
        targets = sorted(by_cat[cat])
        rng.shuffle(targets)
        held |= set(targets[:round(len(targets) * HELDOUT_SHARE)])
    dev = [dict(x, id=f"q{i:03d}") for i, x in enumerate(QUERIES) if x["target"] not in held]
    hold = [dict(x, id=f"q{i:03d}") for i, x in enumerate(QUERIES) if x["target"] in held]
    assert not held & {x["target"] for x in DEV_EXTRA}, "a dev-only query asks about a held-out fact"
    return dev + [dict(x, id=f"d{i:03d}") for i, x in enumerate(DEV_EXTRA)], hold


def generate() -> dict[str, Path]:
    keys = [x["key"] for x in MEMORIES]
    assert len(keys) == len(set(keys)), "duplicate memory key"
    assert all(r in keys for x in QUERIES + DEV_EXTRA for r in x["relevant"]), "query labels an unknown memory"
    dev, hold = split()
    out = {"corpus": HERE / "retrieval_corpus.json", "dev": HERE / "retrieval_dev.json",
           "heldout": HERE / "retrieval_heldout.json"}
    meta = {"fixture_version": 1, "seed": SEED, "generator": "humanai.eval.fixtures.retrieval"}
    for name, data in (("corpus", MEMORIES), ("dev", dev), ("heldout", hold)):
        out[name].write_text(json.dumps({**meta, "split": name, "items": data}, indent=1, ensure_ascii=False) + "\n",
                             encoding="utf-8")
    return out


def load(name: str) -> list[dict]:
    return json.loads((HERE / f"retrieval_{name}.json").read_text(encoding="utf-8"))["items"]


if __name__ == "__main__":
    for k, p in generate().items():
        print(f"{k}: {len(json.loads(p.read_text(encoding='utf-8'))['items'])} items -> {p.name}")
