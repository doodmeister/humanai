"""App-owned native Neo4j Community: Java detection, pinned+checksummed provisioning, hardened
local-only config, Unicode-safe launch, authenticated readiness, network inspection (SPEC 3, 3.1).

Windows launch runs Neo4j's JVM bootloader directly (decisions.md #10): Neo4j's PowerShell wrapper
and the bootloader both fail on non-ASCII paths, so every path handed to Java is ASCII (8.3 short
form, or an ASCII fallback location) and the argv is a list, never a command string.
"""
from __future__ import annotations

import hashlib
import ipaddress
import os
import re
import secrets as pysecrets
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

import psutil

from humanai.lifecycle import procs, registry, secrets
from humanai.settings import Layout, Settings, linux_data_home

WIN = sys.platform == "win32"
BOOT_MAIN = "org.neo4j.server.startup.Neo4jCommand"
BOOTSTRAP = r"scripts\bootstrap.ps1" if WIN else "sh scripts/bootstrap.sh"
ADMIN_MAIN = "org.neo4j.server.startup.Neo4jAdminCommand"
SECRET_KEY = "neo4j_password"
CONSOLE_LOG = "neo4j-console.log"


class Neo4jError(Exception):
    pass


# ---------- Java ----------

def find_java(s: Settings) -> Path | None:
    exe = "java.exe" if WIN else "java"
    for base in (s.java.home, os.environ.get("JAVA_HOME", "")):
        if base and (Path(base) / "bin" / exe).exists():
            return Path(base) / "bin" / exe
    found = shutil.which("java")
    return Path(found) if found else None


def java_major(java: Path, timeout: float) -> tuple[int, str]:
    r = subprocess.run([str(java), "-version"], capture_output=True, text=True, timeout=timeout,
                       stdin=subprocess.DEVNULL)
    lines = (r.stderr or r.stdout or "").splitlines()
    # The JVM may print "Picked up JAVA_TOOL_OPTIONS/_JAVA_OPTIONS: ..." before the version line.
    first = next((ln for ln in lines if re.search(r'version "\d', ln)), lines[0] if lines else "")
    m = re.search(r'version "(\d+)(?:\.(\d+))?', first)
    if not m:
        raise Neo4jError(f"cannot parse `java -version`: {first!r}")
    major = int(m.group(1))
    return (int(m.group(2)) if major == 1 else major), first


# ---------- paths ----------

@dataclass(frozen=True)
class Paths:
    home: Path       # Java-safe (ASCII) forms of every path given to the JVM
    conf: Path
    data: Path
    logs: Path
    run: Path
    fallback: bool   # True when 8.3 names were unavailable and the ASCII fallback root is used
    note: str


def _fallback_root(s: Settings, layout: Layout) -> Path:
    default = (os.environ.get("SystemDrive", "C:") + "\\HumanAILocal-ascii" if WIN
               else linux_data_home() / s.paths.ascii_fallback_dir_linux)
    base = Path(s.paths.ascii_fallback_root or default)
    return base / hashlib.sha256(str(layout.root.resolve()).encode()).hexdigest()[:12]


def ascii_fallback_dir(s: Settings, layout: Layout) -> Path:
    """This root's directory under the ASCII fallback location, created and restricted to the current user."""
    fb = _fallback_root(s, layout)
    if not str(fb).isascii():
        raise Neo4jError(f"ASCII fallback root {fb} is not ASCII; set paths.ascii_fallback_root")
    fb.mkdir(parents=True, exist_ok=True)
    secrets.restrict_dir_to_user(fb)
    return fb


def resolve_paths(s: Settings, layout: Layout, safe=procs.java_safe_path) -> Paths:
    want = {
        "home": Path(s.neo4j.home) if s.neo4j.home else layout.root / "neo4j" / f"neo4j-community-{s.neo4j.version}",
        "conf": layout.neo4j_conf_dir,
        "data": Path(s.neo4j.data_dir) if s.neo4j.data_dir else layout.data / "neo4j",
        "logs": layout.logs / "neo4j",
        "run": layout.run / "neo4j",
    }
    for p in want.values():
        p.mkdir(parents=True, exist_ok=True)
    got = {k: safe(p) for k, p in want.items()}
    if all(v is not None for v in got.values()):
        # incident 2026-11-28: a short path must name the SAME directory as its long form, or Neo4j's
        # data (and its initial password) silently go elsewhere
        alias = [k for k in want if not os.path.samefile(got[k], want[k])]
        if alias:
            raise Neo4jError(f"8.3 path for {', '.join(alias)} resolves to a different directory "
                             f"({', '.join(f'{got[k]} != {want[k]}' for k in alias)}); refusing to start")
        shorted = [k for k in want if got[k] != want[k]]
        note = f"8.3 short paths for {', '.join(shorted)}" if shorted else "all paths ASCII"
        return Paths(**got, fallback=False, note=note)
    fb = ascii_fallback_dir(s, layout)
    paths = {k: fb / k for k in want}
    for p in paths.values():
        p.mkdir(parents=True, exist_ok=True)
    bad = [k for k, v in got.items() if v is None]
    return Paths(**paths, fallback=True,
                 note=f"8.3 short names unavailable for {', '.join(bad)}; using ASCII fallback {fb} (decisions.md #11)")


def installed_version(home: Path) -> str | None:
    jars = sorted((home / "lib").glob("neo4j-kernel-*.jar"))
    return jars[0].stem.removeprefix("neo4j-kernel-") if jars else None


# ---------- provisioning ----------

def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch_distribution(s: Settings, layout: Layout, say=print) -> Path:
    url, sha = (s.neo4j.url_windows, s.neo4j.sha256_windows) if WIN else (s.neo4j.url_linux, s.neo4j.sha256_linux)
    if not sha:
        raise Neo4jError(f"no pinned SHA-256 for {url}; refusing an unverified download")
    cache = Path(s.neo4j.download_cache) if s.neo4j.download_cache else layout.cache
    cache.mkdir(parents=True, exist_ok=True)
    dest = cache / url.rsplit("/", 1)[1]
    if dest.exists() and _sha256(dest) == sha:
        say(f"neo4j: cached {dest} (sha256 verified)")
        return dest
    last = ""
    for attempt in range(1, s.neo4j.download_attempts + 1):
        part = dest.with_name(dest.name + ".part")
        try:
            say(f"neo4j: downloading {url} (attempt {attempt}/{s.neo4j.download_attempts})")
            with urllib.request.urlopen(url, timeout=s.neo4j.download_timeout_seconds) as r, open(part, "wb") as f:
                shutil.copyfileobj(r, f, 1 << 20)
            got = _sha256(part)
            if got != sha:
                part.unlink(missing_ok=True)
                raise Neo4jError(f"checksum mismatch for {url}: got {got}, pinned {sha}")
            os.replace(part, dest)
            return dest
        except (OSError, Neo4jError) as e:
            last = str(e)
    raise Neo4jError(f"download failed after {s.neo4j.download_attempts} attempts: {last}")


def unpack(archive: Path, home: Path, say=print) -> None:
    """Unpack into `home` (which may already exist, empty). Archive contents have one top folder."""
    if installed_version(home):
        return
    tmp = home.parent / f".unpack-{os.getpid()}"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    say(f"neo4j: unpacking to {home}")
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as z:
            z.extractall(tmp)
    else:
        with tarfile.open(archive) as t:
            t.extractall(tmp, filter="data")
    (inner,) = list(tmp.iterdir())
    home.mkdir(parents=True, exist_ok=True)
    for child in inner.iterdir():
        shutil.move(str(child), str(home / child.name))
    shutil.rmtree(tmp, ignore_errors=True)


def hardening(s: Settings, p: Paths) -> dict[str, str]:
    """Local-only operation (SPEC 3.1): loopback listeners, unused listeners off, no phone-home/discovery."""
    host, port = s.neo4j.host, s.neo4j.bolt_port
    return {
        "server.default_listen_address": host,
        "server.default_advertised_address": host,
        "server.bolt.listen_address": f"{host}:{port}",
        "server.bolt.advertised_address": f"{host}:{port}",
        "server.http.enabled": "false",
        "server.https.enabled": "false",
        "dbms.routing.enabled": "false",
        "dbms.usage_report.enabled": "false",
        "dbms.fleet_manager.enabled": "false",
        "server.fleet_discovery.enabled": "false",
        "server.bolt.telemetry.enabled": "false",
        "db.logs.query.enabled": "OFF",
        "dbms.security.auth_enabled": "true",
        "server.directories.data": p.data.as_posix(),
        "server.directories.logs": p.logs.as_posix(),
        "server.directories.run": p.run.as_posix(),
        "server.memory.heap.initial_size": s.neo4j.heap_initial,
        "server.memory.heap.max_size": s.neo4j.heap_max,
        "server.memory.pagecache.size": s.neo4j.pagecache,
        # WP-33: the transaction log repeats every text ever written, deleted ones included
        "db.tx_log.rotation.size": s.neo4j.tx_log_rotation_size,
        "db.tx_log.rotation.retention_policy": s.neo4j.tx_log_retention,
        "db.checkpoint.interval.time": s.neo4j.checkpoint_interval,
    }


def write_config(s: Settings, p: Paths) -> Path:
    over = hardening(s, p)
    base = (p.home / "conf" / "neo4j.conf").read_text(encoding="utf-8").splitlines()
    kept = [l for l in base if l.split("=", 1)[0].strip() not in over]
    body = "\n".join(kept + ["", "# ---- HumanAI managed (regenerated on install/start; edit settings.toml instead) ----"]
                     + [f"{k}={v}" for k, v in over.items()]) + "\n"
    for xml in ("server-logs.xml", "user-logs.xml"):
        src = p.home / "conf" / xml
        if src.exists():
            shutil.copyfile(src, p.conf / xml)
    out = p.conf / "neo4j.conf"
    out.write_text(body, encoding="utf-8")
    return out


def jvm_env(java: Path, p: Paths) -> dict:
    env = dict(os.environ)
    env.update(JAVA_HOME=str(java.parent.parent), NEO4J_HOME=str(p.home), NEO4J_CONF=str(p.conf))
    return env


def jvm_argv(java: Path, main: str, *args: str) -> list[str]:
    # cwd must be the (ASCII) home: relative classpath and basedir keep non-ASCII off the command line.
    return [str(java), "-cp", "lib/*", "-Dbasedir=.", main, *args]


def new_password() -> str:
    # leading letter: a token starting with '-' is parsed as an option by neo4j-admin (exit 64, incident 2026-11-28)
    return "p" + pysecrets.token_urlsafe(24)


def ensure_password(s: Settings, layout: Layout, java: Path, p: Paths, say=print) -> None:
    if secrets.read(layout.secrets_file).get(SECRET_KEY):
        return
    if (p.data / "dbms").exists():
        raise Neo4jError(f"Neo4j data at {p.data} is initialized but {layout.secrets_file} has no password; "
                         "restore the secrets file or move the data directory aside")
    pw = new_password()
    secrets.write(layout.secrets_file, {**secrets.read(layout.secrets_file), SECRET_KEY: pw})
    argv = (jvm_argv(java, ADMIN_MAIN, "dbms", "set-initial-password", pw) if WIN
            else [str(p.home / "bin" / "neo4j-admin"), "dbms", "set-initial-password", pw])
    r = subprocess.run(argv, cwd=str(p.home), env=jvm_env(java, p), capture_output=True, text=True,
                       timeout=s.neo4j.ready_timeout_seconds, stdin=subprocess.DEVNULL)
    if r.returncode != 0 or not (p.data / "dbms" / "auth.ini").exists():
        secrets.write(layout.secrets_file, {k: v for k, v in secrets.read(layout.secrets_file).items() if k != SECRET_KEY})
        why = "exited 0 but wrote no auth.ini under " + str(p.data) if r.returncode == 0 else f"failed ({r.returncode})"
        raise Neo4jError(f"set-initial-password {why}: {(r.stdout + r.stderr).strip()[-400:]}")
    say(f"neo4j: initial password set and stored in {layout.secrets_file} (user-only)")


def install(s: Settings, layout: Layout, say=print) -> Paths:
    java = find_java(s)
    if not java:
        raise Neo4jError("no Java found (set java.home or JAVA_HOME); Neo4j needs Java " + "/".join(map(str, s.java.supported_majors)))
    major, _ = java_major(java, s.java.probe_timeout_seconds)
    if major not in s.java.supported_majors:
        raise Neo4jError(f"Java {major} at {java} unsupported; need {s.java.supported_majors}")
    p = resolve_paths(s, layout)
    say(f"neo4j: paths: {p.note}")
    unpack(fetch_distribution(s, layout, say), p.home, say)
    if installed_version(p.home) != s.neo4j.version:
        raise Neo4jError(f"{p.home} holds Neo4j {installed_version(p.home)}, settings pin {s.neo4j.version}")
    write_config(s, p)
    ensure_password(s, layout, java, p, say)
    return p


# ---------- runtime ----------

def uri(s: Settings) -> str:
    return s.neo4j.external_uri if s.neo4j.mode == "external" else f"bolt://{s.neo4j.host}:{s.neo4j.bolt_port}"


def probe(s: Settings, layout: Layout, timeout: float = 5.0) -> tuple[str, str]:
    """("ok" | "rejected" | "down", detail). `rejected` = Neo4j answered and refused our credentials."""
    from neo4j import GraphDatabase
    from neo4j.exceptions import AuthError
    pw = secrets.read(layout.secrets_file).get(SECRET_KEY)
    if not pw:
        return "rejected", f"no Neo4j password in {layout.secrets_file}"
    try:
        with GraphDatabase.driver(uri(s), auth=(s.neo4j.user, pw), connection_timeout=timeout,
                                  max_transaction_retry_time=0) as d:
            rec = d.execute_query("RETURN 1 AS ok", database_=s.neo4j.database).records[0]
            return ("ok" if rec["ok"] == 1 else "down"), f"authenticated query OK at {uri(s)}"
    except AuthError as e:
        return "rejected", f"AuthError: {e}"
    except Exception as e:  # driver raises many types; all mean "not ready yet"
        return "down", f"{type(e).__name__}: {e}"


def check_auth(s: Settings, layout: Layout, timeout: float = 5.0) -> tuple[bool, str]:
    status, detail = probe(s, layout, timeout)
    return status == "ok", detail


def log_tail(layout: Layout, n: int = 1500) -> str:
    f = layout.logs / CONSOLE_LOG
    return f.read_bytes()[-n:].decode(errors="replace") if f.exists() else ""


def launch(s: Settings, layout: Layout, say=print) -> tuple[subprocess.Popen, list[str]]:
    java = find_java(s)
    if not java:
        raise Neo4jError("no Java found")
    p = resolve_paths(s, layout)
    if installed_version(p.home) != s.neo4j.version:
        raise Neo4jError(f"Neo4j {s.neo4j.version} not installed at {p.home}; run {BOOTSTRAP}")
    write_config(s, p)
    log = layout.logs / CONSOLE_LOG
    procs.rotate_log(log, s.paths.log_keep_files)
    argv = jvm_argv(java, BOOT_MAIN, "console") if WIN else [str(p.home / "bin" / "neo4j"), "console"]
    proc, warnings = procs.launch_detached_console(argv, p.home, jvm_env(java, p), log)
    registry.add(layout, registry.owned_from(psutil.Process(proc.pid), "neo4j", stop="console_ctrl",
                                             ports=[s.neo4j.bolt_port], argv0=Path(argv[0]).name))
    return proc, warnings


def wait_ready(s: Settings, layout: Layout, proc: subprocess.Popen) -> float:
    t0 = time.monotonic()
    while True:
        status, detail = probe(s, layout)
        if status == "ok":
            return time.monotonic() - t0
        if status == "rejected":
            # fail fast: polling with a wrong password keeps Neo4j's auth lockout active (incident 2026-11-28)
            raise Neo4jError(f"Neo4j rejected the stored credentials ({detail}); the password in "
                             f"{layout.secrets_file} does not match this instance's data directory")
        if proc.poll() is not None:
            raise Neo4jError(f"Neo4j exited with {proc.returncode} before ready:\n{log_tail(layout)}")
        if time.monotonic() - t0 > s.neo4j.ready_timeout_seconds:
            raise Neo4jError(f"Neo4j not ready after {s.neo4j.ready_timeout_seconds}s ({detail}):\n{log_tail(layout)}")
        time.sleep(s.neo4j.ready_poll_seconds)


def register_jvms(layout: Layout, proc: subprocess.Popen, port: int) -> None:
    """Record the server JVM(s) the bootloader spawned, so ownership covers the whole tree."""
    try:
        kids = [k for k in psutil.Process(proc.pid).children(recursive=True) if k.name().lower().startswith("java")]
    except psutil.Error:
        kids = []
    registry.add(layout, *[registry.owned_from(k, "neo4j-jvm", ports=[port], argv0=k.name()) for k in kids])


def _loopback(ip: str) -> bool:
    a = ipaddress.ip_address(ip.split("%")[0])
    return a.is_loopback or bool(getattr(a, "ipv4_mapped", None) and a.ipv4_mapped.is_loopback)


def network_report(entries: list[registry.Owned]) -> tuple[list[str], list[str]]:
    """(listening addresses, violations) for the given owned processes."""
    pids = {e.pid for e in entries if e.process()}
    listening, bad = [], []
    for c in psutil.net_connections(kind="inet"):
        if c.pid not in pids:
            continue
        if c.status == psutil.CONN_LISTEN:
            # with IPv6 enabled, Linux lists Java's IPv4 listener as ::ffff:127.0.0.1 (decisions.md #71)
            listening.append(f"{c.laddr.ip.removeprefix('::ffff:')}:{c.laddr.port}")
            if not _loopback(c.laddr.ip):
                bad.append(f"listening on non-loopback {c.laddr.ip}:{c.laddr.port} (pid {c.pid})")
        elif c.raddr and not _loopback(c.raddr.ip):
            bad.append(f"connection to non-loopback {c.raddr.ip}:{c.raddr.port} [{c.status}] (pid {c.pid})")
    return listening, bad
