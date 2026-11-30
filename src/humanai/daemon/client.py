"""Thin HTTP client of the daemon (stdlib only, so CLI clients start fast and never open stores)."""
from __future__ import annotations

import json
import urllib.error
import urllib.request

from humanai.lifecycle import registry, secrets
from humanai.settings import Layout, Settings


class DaemonDown(Exception):
    pass


class ApiCallError(Exception):
    def __init__(self, status: int, body: dict):
        err = body.get("error", {})
        super().__init__(f"{err.get('code', status)}: {err.get('message', body)}")
        self.status, self.body, self.code = status, body, err.get("code")


def endpoint(layout: Layout) -> dict:
    """daemon.json of a live, registered daemon, else DaemonDown."""
    meta = secrets.read(layout.daemon_file)
    pid = meta.get("pid")
    if not pid or meta.get("clean_exit") or not any(e.pid == pid for e in registry.alive(layout, "daemon")):
        raise DaemonDown("daemon is not running; run `humanai start`")
    return meta


def cli_token(s: Settings, layout: Layout) -> str:
    from humanai.auth import ProfileStore
    store = ProfileStore(s, layout)
    return store.read_token(str(store.cli_profile().profile_id))


def call(layout: Layout, method: str, path: str, body: dict | None = None, token: str | None = None,
         timeout: float = 30, meta: dict | None = None) -> dict:
    meta = meta or endpoint(layout)
    host = meta["host"] if ":" not in meta["host"] else f"[{meta['host']}]"
    req = urllib.request.Request(f"http://{host}:{meta['port']}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {token or meta['control_token']}",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read() or b"{}")
        except ValueError:
            payload = {}
        raise ApiCallError(e.code, payload) from None
    except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
        raise DaemonDown(f"daemon not reachable at {host}:{meta['port']}: {e}") from None
