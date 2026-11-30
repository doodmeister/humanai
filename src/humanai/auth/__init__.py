"""Client profiles and revocable bearer tokens (SPEC 9).

`config/profiles.json` holds the profiles plus a SHA-256 of each token, never the token. Each token
lives alone in `config/tokens/<profile_id>.token`, readable only by the current user; registration
entries reference the profile id / token file path, never the token value.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets as _rand
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from humanai.contracts import ClientKind, ClientProfile, Scope
from humanai.lifecycle import secrets
from humanai.settings import Layout, Settings

CLI_ROLES = ["operator"]  # human-facing CLI: may pause/resume/reindex/delete
COMPANION_ROLES = ["companion"]  # MCP clients: memory tools only


class ScopeDenied(Exception):
    pass


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class ProfileStore:
    def __init__(self, s: Settings, layout: Layout):
        self.s, self.layout = s, layout
        self._lock = threading.Lock()
        self._cache: tuple[float, dict] | None = None

    def _load(self) -> dict[str, dict]:
        f = self.layout.profiles_file
        try:
            mtime = f.stat().st_mtime_ns
        except FileNotFoundError:
            return {}
        if self._cache is None or self._cache[0] != mtime:  # revocation takes effect on the next request
            self._cache = (mtime, secrets.read(f).get("profiles", {}))
        return self._cache[1]

    def _save(self, profiles: dict[str, dict]) -> None:
        secrets.write(self.layout.profiles_file, {"profiles": profiles})
        self._cache = None

    def token_file(self, profile_id: str | uuid.UUID) -> Path:
        return self.layout.tokens / f"{profile_id}.token"

    def create(self, kind: ClientKind, namespace: str, scopes: list[Scope], roles: list[str],
               label: str = "") -> tuple[ClientProfile, Path]:
        token = _rand.token_urlsafe(self.s.auth.token_bytes)
        prof = ClientProfile(profile_id=uuid.uuid4(), client_kind=kind, namespace=namespace,
                             allowed_scopes=scopes, roles=roles, created_at=datetime.now(timezone.utc))
        self.layout.tokens.mkdir(parents=True, exist_ok=True)
        path = self.token_file(prof.profile_id)
        secrets.write(path, {"profile_id": str(prof.profile_id), "token": token})
        with self._lock:
            profiles = dict(self._load())
            profiles[str(prof.profile_id)] = {"profile": prof.model_dump(mode="json"), "token_sha256": _sha(token),
                                              "label": label}
            self._save(profiles)
        return prof, path

    def list(self) -> list[tuple[ClientProfile, str]]:
        return [(ClientProfile.model_validate(v["profile"]), v.get("label", "")) for v in self._load().values()]

    def get(self, profile_id: str) -> ClientProfile | None:
        v = self._load().get(str(profile_id))
        return ClientProfile.model_validate(v["profile"]) if v else None

    def revoke(self, profile_id: str) -> ClientProfile:
        with self._lock:
            profiles = dict(self._load())
            if str(profile_id) not in profiles:
                raise KeyError(profile_id)
            p = ClientProfile.model_validate(profiles[str(profile_id)]["profile"])
            if p.revoked_at is None:
                p = p.model_copy(update={"revoked_at": datetime.now(timezone.utc)})
                profiles[str(profile_id)] = {**profiles[str(profile_id)], "profile": p.model_dump(mode="json")}
                self._save(profiles)
        self.token_file(profile_id).unlink(missing_ok=True)
        return p

    def remove(self, profile_id: str) -> None:
        """Forget a profile entirely (used for doctor's temporary probe profile)."""
        with self._lock:
            profiles = dict(self._load())
            profiles.pop(str(profile_id), None)
            self._save(profiles)
        self.token_file(profile_id).unlink(missing_ok=True)

    def authenticate(self, token: str | None) -> ClientProfile | None:
        """The profile for a live token; None for missing, unknown or revoked tokens."""
        if not token:
            return None
        digest = _sha(token)
        for v in self._load().values():
            if hmac.compare_digest(v["token_sha256"], digest):
                p = ClientProfile.model_validate(v["profile"])
                return None if p.revoked_at else p
        return None

    def read_token(self, profile_id: str) -> str:
        return secrets.read(self.token_file(profile_id)).get("token", "")

    def cli_profile(self) -> ClientProfile:
        """The local user's CLI profile, created on first use (all scopes, operator role)."""
        for p, label in self.list():
            if label == "cli" and p.revoked_at is None and self.token_file(p.profile_id).exists():
                return p
        p, _ = self.create(ClientKind.cli, self.s.auth.default_namespace, list(Scope), CLI_ROLES, label="cli")
        return p


def narrow(profile: ClientProfile, requested: Scope | None) -> list[Scope]:
    """Tool arguments may only narrow the profile's scopes, never widen them (SPEC 9)."""
    if requested is None:
        return list(profile.allowed_scopes)
    if requested not in profile.allowed_scopes:
        raise ScopeDenied(f"scope {requested.value!r} is not allowed for this client profile")
    return [requested]
