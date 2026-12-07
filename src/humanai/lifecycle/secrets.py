"""User-only secrets file (SPEC 3.1): DACL with only the current user (Windows) / mode 0600 (Linux)."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from humanai.lifecycle.state import replace_retrying

WIN = sys.platform == "win32"


def _user_sid():
    import win32api
    import win32security
    tok = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32security.TOKEN_QUERY)
    return win32security.GetTokenInformation(tok, win32security.TokenUser)[0]


def restrict_to_user(path: Path) -> None:
    if not WIN:
        os.chmod(path, 0o600)
        return
    import ntsecuritycon as con
    import win32security
    dacl = win32security.ACL()
    dacl.AddAccessAllowedAce(win32security.ACL_REVISION, con.FILE_ALL_ACCESS, _user_sid())
    win32security.SetNamedSecurityInfo(
        str(path), win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
        None, None, dacl, None)


def restrict_dir_to_user(path: Path) -> None:
    """Directory whose files and subdirectories inherit a current-user-only DACL."""
    if not WIN:
        os.chmod(path, 0o700)
        return
    import ntsecuritycon as con
    import win32security
    dacl = win32security.ACL()
    dacl.AddAccessAllowedAceEx(win32security.ACL_REVISION, con.OBJECT_INHERIT_ACE | con.CONTAINER_INHERIT_ACE,
                               con.FILE_ALL_ACCESS, _user_sid())
    win32security.SetNamedSecurityInfo(
        str(path), win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
        None, None, dacl, None)


def user_only(path: Path) -> tuple[bool, str]:
    """True if no principal other than the current user is granted access."""
    if not WIN:
        mode = path.stat().st_mode & 0o077
        return mode == 0, f"mode {oct(path.stat().st_mode & 0o777)}"
    import win32security
    sd = win32security.GetNamedSecurityInfo(str(path), win32security.SE_FILE_OBJECT, win32security.DACL_SECURITY_INFORMATION)
    dacl = sd.GetSecurityDescriptorDacl()
    if dacl is None:
        return False, "NULL DACL (everyone has access)"
    me = _user_sid()
    others = []
    for i in range(dacl.GetAceCount()):
        (ace_type, _flags), _mask, sid = dacl.GetAce(i)
        if ace_type == win32security.ACCESS_ALLOWED_ACE_TYPE and sid != me:
            others.append(win32security.LookupAccountSid(None, sid)[0])
    return not others, ("only current user" if not others else f"also granted to: {', '.join(others)}")


def write(path: Path, data: dict) -> None:
    """Create/replace the file with restricted permissions BEFORE any secret is written into it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(b"")
    restrict_to_user(tmp)
    tmp.write_text(json.dumps(data), encoding="utf-8")
    replace_retrying(tmp, path)
    restrict_to_user(path)


def read(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
