"""Opt-in login startup, user-level (SPEC 3.1). Windows: HKCU Run value plus the Explorer
StartupApproved flag (the same switch as Task Manager > Startup), so `off` can disable the entry
without deleting it. A Task Scheduler logon task needs elevation here (decisions.md #12).
Linux: XDG autostart .desktop file with `Hidden=true` when disabled.
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

from humanai.settings import Layout, Settings, default_root

WIN = sys.platform == "win32"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
EXEC_RESERVED = re.compile(r"""[\s"'\\><~|&;$*?#()`]""")  # Desktop Entry spec: arguments that must be quoted
ENABLED, DISABLED = b"\x02" + b"\x00" * 11, b"\x03" + b"\x00" * 11


def entry_name(s: Settings, layout: Layout) -> str:
    if layout.root.resolve() == default_root().resolve():
        return s.autostart.entry_name
    return f"{s.autostart.entry_name}-{hashlib.sha256(str(layout.root.resolve()).encode()).hexdigest()[:8]}"


def command(layout: Layout) -> list[str]:
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")  # no console window at login
    return [str(pyw if WIN and pyw.exists() else exe), "-m", "humanai", "--root", str(layout.root), "start", "--login"]


def _desktop(name: str) -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "autostart" / f"{name}.desktop"


def _desktop_exec(argv: list[str]) -> str:
    """Desktop Entry spec `Exec` value: only double quotes quote, `%` is doubled (field codes), and the
    string-value escaping applies on top, so every backslash is written twice."""
    def quote(a: str) -> str:
        a = a.replace("%", "%%")
        if a and not EXEC_RESERVED.search(a):
            return a
        return ('"' + re.sub(r'(["`$\\])', r"\\\1", a) + '"').replace("\\", "\\\\").replace("\n", "\\n")
    return " ".join(map(quote, argv))


def status(name: str) -> str:
    """'absent' | 'enabled' | 'disabled'."""
    if not WIN:
        f = _desktop(name)
        if not f.exists():
            return "absent"
        return "disabled" if "Hidden=true" in f.read_text(encoding="utf-8") else "enabled"
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, name)
    except FileNotFoundError:
        return "absent"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, APPROVED_KEY) as k:
            flag, _ = winreg.QueryValueEx(k, name)
        return "disabled" if flag[0] & 1 else "enabled"
    except FileNotFoundError:
        return "enabled"


def _set_flag(name: str, enabled: bool) -> None:
    if not WIN:
        f = _desktop(name)
        lines = [l for l in f.read_text(encoding="utf-8").splitlines() if not l.startswith("Hidden=")]
        f.write_text("\n".join(lines + [f"Hidden={'false' if enabled else 'true'}"]) + "\n", encoding="utf-8")
        return
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, APPROVED_KEY) as k:
        winreg.SetValueEx(k, name, 0, winreg.REG_BINARY, ENABLED if enabled else DISABLED)


def install(name: str, argv: list[str]) -> None:
    if not WIN:
        f = _desktop(name)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f"[Desktop Entry]\nType=Application\nName={name}\nExec={_desktop_exec(argv)}\nHidden=false\n", encoding="utf-8")
        return
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
        winreg.SetValueEx(k, name, 0, winreg.REG_SZ, subprocess.list2cmdline(argv))
    _set_flag(name, True)


def enable(name: str) -> None:
    _set_flag(name, True)


def disable(name: str) -> None:
    _set_flag(name, False)


def remove(name: str) -> None:
    if not WIN:
        _desktop(name).unlink(missing_ok=True)
        return
    import winreg
    for key in (RUN_KEY, APPROVED_KEY):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, name)
        except FileNotFoundError:
            pass
