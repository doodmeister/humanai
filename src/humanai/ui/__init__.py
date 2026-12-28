"""Inspection UI (SPEC 10): `humanai ui` serves small server-rendered pages on loopback and is ONLY a client of
the daemon's HTTP API, authenticated as a `ui` client profile with the operator role. It opens no store, ledger
or daemon internals: every view is an API read and every action (correct, delete, pause/resume, approve/reject,
a conversation turn) is an API call, so the daemon's auth, scopes and single doors apply unchanged.

Browser access: a random login key (printed, or opened in the browser) sets an HttpOnly SameSite=Strict session
cookie; every request must carry it and name this server in `Host` (no DNS rebinding); every POST must come from
this origin (no cross-site forms). Pages contain no script; stored content is always HTML-escaped.
"""
from __future__ import annotations

import hmac
import html
import json
import secrets
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from humanai.daemon.client import ApiCallError, DaemonDown, StartRefused, call_starting
from humanai.settings import Layout, Settings

COOKIE = "humanai_ui"
CSP = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
NAV = (("/", "Health"), ("/chat", "Conversation"), ("/memory", "Memory"), ("/goals", "Goals & jobs"),
       ("/history", "Reflection & outcomes"))
STYLE = """body{font:14px/1.45 system-ui,sans-serif;margin:0 auto;max-width:72rem;padding:0 1rem;color:#222}
nav a{margin-right:1rem}table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid #ddd;padding:.3rem;
text-align:left;vertical-align:top}.flash{background:#eef6ee;padding:.5rem}.err{background:#fbeaea;padding:.5rem}
.muted{color:#666}form.inline{display:inline}textarea{width:100%}code{font-size:12px}details{margin:.3rem 0}"""


def e(x) -> str:
    return html.escape("" if x is None else str(x), quote=True)


def ui_profile(s: Settings, layout: Layout, namespace: str) -> str:
    """The token of this namespace's UI profile (kind ui, operator role), created on first use."""
    from humanai.auth import ProfileStore
    from humanai.contracts import ClientKind, Scope
    store, label = ProfileStore(s, layout), f"ui:{namespace}"
    for p, lab in store.list():
        if lab == label and p.revoked_at is None and store.token_file(p.profile_id).exists():
            return store.read_token(str(p.profile_id))
    layout.ensure()
    p, _ = store.create(ClientKind.ui, namespace, list(Scope), ["operator"], label=label)
    return store.read_token(str(p.profile_id))


class Api:
    """The UI's only data source: authenticated calls to the daemon (starting it on demand, never when off)."""

    def __init__(self, s: Settings, layout: Layout, token: str):
        self.s, self.layout, self.token = s, layout, token

    def __call__(self, method: str, path: str, body: dict | None = None) -> dict:
        return call_starting(self.s, self.layout, method, path, body, self.token, self.s.ui.request_timeout_seconds)

    def tool(self, name: str, body: dict) -> dict:
        return self("POST", f"/v1/tools/{name}", body)


# ---------------- pages (pure renderers over API results) ----------------

def page(title: str, body: str, flash: str | None = None, error: str | None = None) -> str:
    nav = "".join(f'<a href="{h}">{e(t)}</a>' for h, t in NAV)
    return (f"<!doctype html><html><head><meta charset='utf-8'><title>{e(title)} - HumanAI</title>"
            f"<style>{STYLE}</style></head><body><nav>{nav}</nav><h1>{e(title)}</h1>"
            + (f"<p class='flash'>{e(flash)}</p>" if flash else "") + (f"<p class='err'>{e(error)}</p>" if error else "")
            + body + "</body></html>")


def button(action: str, label: str, fields: dict | None = None) -> str:
    hidden = "".join(f"<input type='hidden' name='{e(k)}' value='{e(v)}'>" for k, v in (fields or {}).items())
    return f"<form class='inline' method='post' action='{e(action)}'>{hidden}<button>{e(label)}</button></form>"


def kv(d: dict) -> str:
    return "<table>" + "".join(f"<tr><th>{e(k)}</th><td>{e(v if not isinstance(v, (dict, list)) else json.dumps(v, ensure_ascii=False))}</td></tr>"
                               for k, v in d.items()) + "</table>"


def tasks_table(tasks: list[dict]) -> str:
    if not tasks:
        return "<p class='muted'>none</p>"
    rows = "".join(
        f"<tr><td><a href='/tasks/{e(t['id'])}'>{e(t['id'][:8])}</a></td><td>{e(t['updated_at'][:19] if t['updated_at'] else '')}</td>"
        f"<td>{e(t['origin'])} / {e(t['idle_unit'] or t['kind'])}</td><td>{e(t['state'])}</td>"
        f"<td>{e((t['objective'] or '')[:160])}</td><td>{e((t['summary'] or '')[:300])}</td></tr>" for t in tasks)
    return f"<table><tr><th>task</th><th>updated</th><th>origin / kind</th><th>state</th><th>objective</th><th>result</th></tr>{rows}</table>"


def render_health(st: dict, pending: list[dict], gate: str | None) -> str:
    paused = st.get("paused")
    head = (f"<p>Scheduled cognition is <b>{'paused' if paused else 'running'}</b> (memory keeps serving either way). "
            + (button("/resume", "Resume") if paused else button("/pause", "Pause")) + "</p>")
    cog = st.get("cognition") or {}
    health = {"daemon": f"pid {st.get('pid')}, up {st.get('uptime_seconds')} s, cpu {st.get('cpu_percent')}%, "
                        f"rss {st.get('rss_mb')} MB", "cold start": st.get("cold_start"),
              "vector index": st.get("vector_generation"), "projection lag (outbox events)": st.get("projection_lag"),
              "in flight": st.get("in_flight") or "nothing", "task counts": cog.get("counts"),
              "reasoner": cog.get("reasoner") or "none configured", "egress": {k: cog.get(k) for k in
                                                                              ("no_egress", "autonomous_model_calls")},
              "last background operation": st.get("last_background"), "last reconcile": cog.get("last_reconcile"),
              "providers": st.get("providers"), "retention": st.get("retention"), "deleted text on disk": st.get("purge"), "learning": st.get("learning"),
              "reflection": st.get("reflection"), "goals": st.get("goals"), "idle holds": st.get("holds") or "none"}
    reqs = "".join(f"<tr><td>{e(r['id'])}</td><td>{e(r['kind'])}</td><td>{e(r['target'])}</td>"
                   f"<td><code>{e(json.dumps(r.get('tool_input'), ensure_ascii=False)[:300])}</code></td>"
                   f"<td>{button(f'/requests/{r['id']}/approve', 'Approve')} {button(f'/requests/{r['id']}/reject', 'Reject')}</td></tr>"
                   for r in pending)
    return (head + "<h2>Pending approvals</h2>" + (f"<table>{reqs}</table>" if reqs else "<p class='muted'>none</p>")
            + "<h2>Budgets (rolling 24 h)</h2>" + kv(st.get("budgets") or {}) + "<h2>Capability health</h2>" + kv(health)
            + "<h2>Regression gate</h2><p>" + e(gate or "no gate run recorded (`humanai eval --fail-on-gate`)") + "</p>")


def render_chat(tasks: list[dict]) -> str:
    form = ("<form method='post' action='/chat'><textarea name='message' rows='3' required></textarea>"
            "<button>Send</button></form><p class='muted'>Each message is a foreground cognitive turn (a ledger task); "
            "open a task for its trace.</p>")
    turns = "".join(f"<div><p><b>you</b> <span class='muted'>{e((t['created_at'] or '')[:19])}</span>: {e(t['objective'])}</p>"
                    f"<p><b>assistant</b> <span class='muted'>[{e(t['state'])}, <a href='/tasks/{e(t['id'])}'>trace</a>]"
                    f"</span>: {e(t['summary'] or '')}</p></div><hr>" for t in tasks)
    return form + (turns or "<p class='muted'>no conversation yet</p>")


def render_search(q: str, res: dict | None) -> str:
    form = (f"<form method='get' action='/memory'><input name='q' value='{e(q)}' size='60' required> "
            "<button>Search</button></form>")
    if res is None:
        return form
    rows = "".join(
        f"<tr><td><a href='/memory/{e(h['record']['id'])}'>{e(h['record']['id'][:8])}</a></td><td>{e(h['record']['kind'])}</td>"
        f"<td>{e(h['record']['lifecycle'])} / {e(h['record']['epistemic_status'])}</td><td>{e(h['record']['content'][:240])}</td>"
        f"<td>{h['score']:.3f}</td><td class='muted'>{e(h['reason'][:160])}</td></tr>" for h in res["hits"])
    return (form + f"<p class='muted'>mode {e(res['mode'])}" + (f"; degraded: {e(res['degraded'])}" if res["degraded"] else "")
            + "</p>" + (f"<table><tr><th>id</th><th>kind</th><th>lifecycle / status</th><th>content</th><th>score</th>"
                        f"<th>why</th></tr>{rows}</table>" if rows else "<p class='muted'>no hits</p>"))


def render_record(r: dict, related: dict[str, dict]) -> str:
    def link(i) -> str:
        x = related.get(str(i))
        return (f"<a href='/memory/{e(i)}'>{e(str(i)[:8])}</a> " + (f"<span class='muted'>({e(x['lifecycle'])}: "
                f"{e(x['content'][:80])})</span>" if x else "<span class='muted'>(not available: deleted or out of "
                                                            "scope)</span>"))
    rev, prov = r["revision"], r["provenance"]
    chain = {"supersedes": rev["supersedes"], "superseded by": [rev["superseded_by"]] if rev["superseded_by"] else [],
             "contradicts": rev["contradicts"], "derived from": prov["source_memory_ids"]}
    links = "".join(f"<tr><th>{e(k)}</th><td>{'<br>'.join(link(i) for i in v)}</td></tr>" for k, v in chain.items() if v)
    meta = {k: r.get(k) for k in ("id", "record_version", "namespace", "scope", "kind", "lifecycle", "epistemic_status",
                                  "confidence", "importance", "event_time", "recorded_time", "valid_from", "valid_to",
                                  "attribution", "assertion", "tags", "retention", "access")}
    actions = ""
    if r["lifecycle"] not in ("superseded", "deleted"):
        a = r.get("assertion")
        value = (f"<label>{e(a['subject'])} {e(a['predicate'])} is now <input name='value' size='30' "
                 f"placeholder='stored: {e(('not ' if a['negated'] else '') + a['value'])}'></label> "
                 "<span class='muted'>left empty, the stored value is cleared</span><br>") if a else ""
        actions = (f"<h2>Correct</h2><form method='post' action='/memory/{e(r['id'])}/correct'>"
                   f"<input type='hidden' name='expected_version' value='{e(r['record_version'])}'>"
                   f"<textarea name='correction' rows='2' required>{e(r['content'])}</textarea>"
                   f"{value}"
                   "<input name='evidence' placeholder='evidence (optional)' size='60'> <button>Save correction</button>"
                   "<p class='muted'>A correction supersedes this version; history is kept.</p></form>")
    actions += ("<h2>Delete</h2><p class='muted'>Removes the record from recall, vectors and caches; only a "
                "content-free tombstone remains.</p>" + button(f"/memory/{r['id']}/delete", "Delete this memory"))
    asked = "".join(f"<li>{e(q)}</li>" for q in r.get("questions") or [])
    return (f"<blockquote>{e(r['content'])}</blockquote>" + (f"<h2>Questions it answers</h2><ul>{asked}</ul>" if asked else "") + "<h2>Provenance</h2>" + kv(prov)
            + ("<h2>Revisions and links</h2><table>" + links + "</table>" if links else "")
            + "<h2>Record</h2>" + kv(meta) + actions)


def render_goals(goals: list[dict], open_tasks: list[dict], recent: list[dict]) -> str:
    rows = "".join(
        f"<tr><td>{e(g['goal']['id'][:8])}</td><td>{e(g['goal']['description'])}</td><td>{e(g['goal']['status'])}</td>"
        f"<td>{e(g['goal']['authorization'])}</td><td>{e(g['goal']['priority'])}</td><td>{e(g['goal']['due_at'] or '')}</td>"
        f"<td>{'ready' if g['ready'] else e('; '.join(g['blocked_reasons']))}</td></tr>" for g in goals)
    return (("<table><tr><th>goal</th><th>description</th><th>status</th><th>authorization</th><th>priority</th>"
             f"<th>due</th><th>readiness</th></tr>{rows}</table>") if rows else "<p class='muted'>no open goals</p>") + \
        "<h2>Open jobs</h2>" + tasks_table(open_tasks) + "<h2>Recent jobs</h2>" + tasks_table(recent)


def render_trace(tr: dict) -> str:
    acts = "".join(
        f"<tr><td>{e(a['result']['act'])}</td><td>{e(a['result']['operation'])}</td><td>{e(a['result']['status'])}</td>"
        f"<td>{e((a['result'].get('receipt') or {}).get('id', ''))}</td><td>{e(', '.join(a['result']['evidence_ids']))}</td>"
        f"<td>{e(a['result']['observed_cost'])}</td><td>{e(a['result'].get('detail') or '')}</td></tr>" for a in tr["acts"])
    return (kv(tr["task"]) + "<h2>Acts</h2>" + (f"<table><tr><th>act</th><th>operation</th><th>status</th><th>receipt</th>"
                                                f"<th>evidence</th><th>cost</th><th>detail</th></tr>{acts}</table>"
                                                if acts else "<p class='muted'>none</p>")
            + "<details><summary>Receipts, payload and open requests (raw)</summary><pre>"
            + e(json.dumps({k: tr[k] for k in ("receipts", "payload", "pending_requests")}, indent=1, ensure_ascii=False))
            + "</pre></details>")


# ---------------- HTTP ----------------

class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, api: Api, gate_file, namespace: str):
        super().__init__(addr, Handler)
        self.api, self.gate_file, self.namespace = api, gate_file, namespace
        self.login_key, self.session = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        h, p = self.server_address[:2]
        self.origin = f"http://{h}:{p}"
        self.hosts = {f"{h}:{p}", f"localhost:{p}"}

    @property
    def login_url(self) -> str:
        return f"{self.origin}/login?key={self.login_key}"


class Handler(BaseHTTPRequestHandler):
    server: Server
    protocol_version = "HTTP/1.1"

    def log_message(self, *a) -> None:  # no request logging: URLs can carry search text
        pass

    def _send(self, code: int, body: str, headers: dict | None = None) -> None:
        data = body.encode("utf-8")
        self.send_response(code)
        for k, v in {"Content-Type": "text/html; charset=utf-8", "Content-Length": str(len(data)),
                     "Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                     "Cache-Control": "no-store", **(headers or {})}.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, to: str, msg: str | None = None, extra: dict | None = None) -> None:
        if msg:
            to += ("&" if "?" in to else "?") + "msg=" + urllib.parse.quote(msg)
        self._send(303, "", {"Location": to, **(extra or {})})

    def _guard(self, post: bool) -> str | None:
        srv = self.server
        if self.headers.get("Host") not in srv.hosts:
            return "unknown Host"
        if post and self.headers.get("Origin") != srv.origin:
            return "cross-origin or origin-less form submission"
        url = urllib.parse.urlsplit(self.path)
        if url.path == "/login" and not post:
            return None
        jar = dict(c.strip().split("=", 1) for c in (self.headers.get("Cookie") or "").split(";") if "=" in c)
        if not hmac.compare_digest(jar.get(COOKIE, "").encode(), srv.session.encode()):
            return "not logged in: open the login URL that `humanai ui` printed"
        return None

    def do_GET(self) -> None:
        self._dispatch(False)

    def do_POST(self) -> None:
        self._dispatch(True)

    def _dispatch(self, post: bool) -> None:
        if why := self._guard(post):
            return self._send(403, page("Forbidden", "", error=why))
        url = urllib.parse.urlsplit(self.path)
        q = dict(urllib.parse.parse_qsl(url.query))
        form = {}
        if post:
            n = int(self.headers.get("Content-Length") or 0)
            form = dict(urllib.parse.parse_qsl(self.rfile.read(n).decode("utf-8")))
        try:
            if url.path == "/login":
                return self._login(q)
            parts = [urllib.parse.unquote(x) for x in url.path.strip("/").split("/") if x]
            (self._post if post else self._get)(parts, q, form)
        except StartRefused as x:
            self._send(503, page("Unavailable", "", error=f"{x.code}: {x.message}"))
        except DaemonDown as x:
            self._send(503, page("Unavailable", "", error=f"unavailable: {x}"))
        except ApiCallError as x:
            err = x.body.get("error", {})
            self._send(x.status if 400 <= x.status < 600 else 502,
                       page("Error", "", error=f"{err.get('code', x.status)}: {err.get('message', x.body)}"))

    def _login(self, q: dict) -> None:
        if not hmac.compare_digest(q.get("key", "").encode(), self.server.login_key.encode()):
            return self._send(403, page("Forbidden", "", error="wrong login key"))
        self._redirect("/", extra={"Set-Cookie": f"{COOKIE}={self.server.session}; HttpOnly; SameSite=Strict; Path=/"})

    def _get(self, parts: list[str], q: dict, _form: dict) -> None:
        api, lim, msg = self.server.api, None, q.get("msg")
        title = f"namespace {self.server.namespace}"
        match parts:
            case []:
                st = api("GET", "/v1/status")
                body = render_health(st, api("GET", "/v1/requests")["pending"], self._gate())
                return self._send(200, page(f"Health - {title}", body, msg))
            case ["chat"]:
                tasks = api("GET", "/v1/tasks?view=conversation")["tasks"]
                return self._send(200, page("Conversation", render_chat(tasks), msg))
            case ["memory"]:
                res = api("POST", "/v1/tools/memory_search", {"query": q["q"], "limit": lim}) if q.get("q") else None
                return self._send(200, page("Memory search", render_search(q.get("q", ""), res), msg))
            case ["memory", mid]:
                got = api("POST", "/v1/tools/memory_get", {"ids": [mid]})
                if not got["records"]:
                    return self._send(404, page("Memory", "", msg, error="not found: deleted or out of this profile's scope"))
                r = got["records"][0]
                ids = {*r["revision"]["supersedes"], *r["revision"]["contradicts"], *r["provenance"]["source_memory_ids"],
                       *([r["revision"]["superseded_by"]] if r["revision"]["superseded_by"] else [])}
                rel = {x["id"]: x for x in api("POST", "/v1/tools/memory_get", {"ids": sorted(ids)})["records"]} if ids else {}
                return self._send(200, page(f"Memory {mid[:8]}", render_record(r, rel), msg))
            case ["goals"]:
                body = render_goals(api("GET", "/v1/goals?status=open")["goals"], api("GET", "/v1/tasks?view=open")["tasks"],
                                    api("GET", "/v1/tasks?view=all")["tasks"])
                return self._send(200, page("Goals & jobs", body, msg))
            case ["history"]:
                body = ("<h2>Reflection and dream units</h2>" + tasks_table(api("GET", "/v1/tasks?view=reflection")["tasks"])
                        + "<h2>Reported outcomes</h2>" + tasks_table(api("GET", "/v1/tasks?view=outcome")["tasks"]))
                return self._send(200, page("Reflection & outcome history", body, msg))
            case ["tasks", tid]:
                return self._send(200, page(f"Task {tid[:8]}", render_trace(api("GET", f"/v1/tasks/{urllib.parse.quote(tid)}")), msg))
        self._send(404, page("Not found", "", error="no such page"))

    def _post(self, parts: list[str], _q: dict, form: dict) -> None:
        api = self.server.api
        match parts:
            case ["pause"] | ["resume"]:
                api("POST", f"/v1/{parts[0]}")
                return self._redirect("/", f"{parts[0]}d")
            case ["requests", rid, ("approve" | "reject") as decision]:
                out = api("POST", f"/v1/requests/{urllib.parse.quote(rid)}/{decision}", {"reason": form.get("reason")})
                return self._redirect("/", f"request {rid}: {out['request']['state']}; task resumed: {out['task_resumed']}")
            case ["chat"]:
                out = api("POST", "/v1/tools/cognition_request", {"objective": form.get("message", "")})
                return self._redirect("/chat", f"task {out['task_id']}: {out['state']}")
            case ["memory", mid, "correct"]:
                out = api("POST", "/v1/tools/memory_correct", {
                    "memory_id": mid, "correction": form.get("correction", ""), "evidence": form.get("evidence") or None,
                    "value": (form.get("value") or "").strip() or None,
                    "expected_version": int(form.get("expected_version") or 0)})
                said = f"corrected: new version supersedes {mid}" if out["supersedes"] else \
                    f"kept beside {mid}, which comes from a stronger source"
                return self._redirect(f"/memory/{out['memory_id']}", f"{said}; indexing {out['indexing_status']}"
                                      + (f". Still in conflict. {out['question']}" if out["question"] else ""))
            case ["memory", mid, "delete"]:
                out = api("POST", "/v1/memory/delete", {"memory_id": mid})
                return self._redirect("/memory", f"deleted {mid}: {out['detail']}")
        self._send(404, page("Not found", "", error="no such action"))

    def _gate(self) -> str | None:
        try:
            c = json.loads(self.server.gate_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        g = c.get("gate", {})
        return (f"last run {c.get('finished_at', '')[:19]}Z, scope {c.get('scope')}: "
                + ("passed" if g.get("passed") else "FAILED: " + "; ".join(g.get("reasons", []))[:300]))


def make_server(s: Settings, layout: Layout, namespace: str | None = None, port: int | None = None) -> Server:
    from humanai.auth import ProfileStore
    ns = namespace or ProfileStore(s, layout).cli_profile().namespace
    api = Api(s, layout, ui_profile(s, layout, ns))
    return Server((s.ui.host, s.ui.port if port is None else port), api, layout.data / "eval" / "last_scorecard.json", ns)


def main(s: Settings, layout: Layout, namespace: str | None, port: int | None, open_browser: bool) -> int:
    srv = make_server(s, layout, namespace, port)
    print(f"humanai ui: namespace {srv.namespace!r} at {srv.origin} (loopback; a client of the daemon API).")
    print(f"login URL (keep it private; valid while this runs): {srv.login_url}")
    print("Ctrl-C stops the UI; the daemon keeps running (`humanai stop` / `off` for that).", flush=True)
    if open_browser:
        import webbrowser
        webbrowser.open(srv.login_url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("humanai ui: stopped", file=sys.stderr)
    finally:
        srv.server_close()
    return 0
