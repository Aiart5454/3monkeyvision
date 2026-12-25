"""Pairing and session credentials (MASTER_SPEC_v2 §10, §16.4).

- one-time pairing codes: 128 bits of CSPRNG, 5 min TTL, max 5 attempts
- session tokens: 256 bits of CSPRNG, short-lived, scoped (observe/control/viewer)
- tokens are stored hashed; raw secrets never enter logs, repr or errors
"""
from __future__ import annotations

import hashlib
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Iterable

PAIRING_CODE_BYTES = 16           # 128 bits (spec §16.4)
PAIRING_TTL_SECONDS = 300.0       # 5 minutes
PAIRING_MAX_ATTEMPTS = 5
TOKEN_BYTES = 32                  # 256 bits
DEFAULT_TOKEN_TTL_SECONDS = 3600.0

# Operations that inject input — require the control scope.
CONTROL_OPERATIONS = frozenset({
    "click", "move", "drag", "scroll", "type", "hotkey",
    "wait_until", "watch", "execute_sequence",
})
# Read-only operations — require the observe scope.
OBSERVE_OPERATIONS = frozenset({"observe", "find", "ground", "verify", "get_history"})
# Session/lifecycle operations allowed for any authenticated session:
# the local kill switch outranks everything (spec §10).
ANY_SCOPE_OPERATIONS = frozenset({"stop", "pause", "resume"})
# Declared but not implemented yet — answered honestly, never faked.
UNSUPPORTED_OPERATIONS = frozenset({"open_viewer", "takeover"})


class Scope(str, Enum):
    OBSERVE = "observe"
    CONTROL = "control"
    VIEWER = "viewer"


class AuthError(Exception):
    """Authentication/pairing rejection. `reason` is safe to log."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class Session:
    session_id: str
    token_id: str
    scopes: frozenset[str]
    expires_at: float  # wall-clock (time.time)

    def has(self, scope: str) -> bool:
        return scope in self.scopes


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


class PairingStore:
    """Host-side one-time enrollment codes.

    The host UI issues a code; the agent redeems it exactly once within
    the TTL for a scoped session token. Failed attempts are counted per
    code; the code dies after `max_attempts` redemptions (success or not).
    """

    def __init__(
        self,
        *,
        ttl_seconds: float = PAIRING_TTL_SECONDS,
        max_attempts: int = PAIRING_MAX_ATTEMPTS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_seconds <= 0 or max_attempts < 1:
            raise ValueError("ttl_seconds > 0 and max_attempts >= 1 required")
        self._ttl = float(ttl_seconds)
        self._max_attempts = int(max_attempts)
        self._clock = clock
        self._lock = threading.Lock()
        # code-hash -> (scopes, expires_at, attempts)
        self._codes: dict[str, tuple[frozenset[str], float, int]] = {}

    def issue(self, scopes: Iterable[str] = (Scope.OBSERVE.value, Scope.CONTROL.value)) -> str:
        """Create a one-time code. Returns the raw code (shown on host UI only)."""
        code = secrets.token_hex(PAIRING_CODE_BYTES)
        with self._lock:
            self._codes[_hash(code)] = (frozenset(scopes), self._clock() + self._ttl, 0)
        return code

    def redeem(self, code: str) -> frozenset[str]:
        """Validate a pairing code and return its scopes WITHOUT consuming it.

        The code is consumed by `confirm()` after the token was successfully
        delivered; a client whose exchange was interrupted may retry until
        the attempts bound or the TTL expires. Raises AuthError with a
        log-safe reason: unknown_code / code_expired / code_exhausted.
        The raw code never appears in exceptions or logs.
        """
        if not isinstance(code, str) or not code:
            raise AuthError("unknown_code")
        key = _hash(code)
        with self._lock:
            entry = self._codes.get(key)
            if entry is None:
                raise AuthError("unknown_code")
            scopes, expires_at, attempts = entry
            if self._clock() > expires_at:
                del self._codes[key]
                raise AuthError("code_expired")
            if attempts + 1 > self._max_attempts:
                del self._codes[key]
                raise AuthError("code_exhausted")
            self._codes[key] = (scopes, expires_at, attempts + 1)
            return scopes

    def confirm(self, code: str) -> None:
        """Consume the code after successful token delivery (one-time use)."""
        if not isinstance(code, str):
            return
        with self._lock:
            self._codes.pop(_hash(code), None)

    def pending(self) -> int:
        with self._lock:
            return len(self._codes)

    def __repr__(self) -> str:  # never leaks codes
        return f"<PairingStore pending={self.pending()}>"


@dataclass
class _TokenRecord:
    token_id: str
    scopes: frozenset[str]
    expires_at: float
    revoked: bool = False


class TokenStore:
    """Short-lived scoped session tokens. Stores hashes, never raw secrets."""

    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._tokens: dict[str, _TokenRecord] = {}  # sha256(token) -> record

    def issue(
        self,
        scopes: Iterable[str],
        *,
        ttl_seconds: float = DEFAULT_TOKEN_TTL_SECONDS,
    ) -> tuple[str, Session]:
        """Create a session token. Returns (raw_token, session) — the raw
        token is shown to the caller once and must go to the OS credential
        store, never into logs, git or CLI args."""
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0")
        token = secrets.token_urlsafe(TOKEN_BYTES)
        record = _TokenRecord(
            token_id=uuid.uuid4().hex,
            scopes=frozenset(scopes),
            expires_at=self._clock() + float(ttl_seconds),
        )
        with self._lock:
            self._tokens[_hash(token)] = record
        session = Session(
            session_id=uuid.uuid4().hex,
            token_id=record.token_id,
            scopes=record.scopes,
            expires_at=record.expires_at,
        )
        return token, session

    def authenticate(self, token: str) -> Session:
        """Validate a token; returns a fresh Session for the connection.

        Raises AuthError: unknown_token / revoked / expired (log-safe).
        """
        if not isinstance(token, str) or not token:
            raise AuthError("unknown_token")
        with self._lock:
            record = self._tokens.get(_hash(token))
            if record is None:
                raise AuthError("unknown_token")
            if record.revoked:
                raise AuthError("revoked")
            if self._clock() > record.expires_at:
                raise AuthError("expired")
            return Session(
                session_id=uuid.uuid4().hex,
                token_id=record.token_id,
                scopes=record.scopes,
                expires_at=record.expires_at,
            )

    def revoke(self, token: str) -> bool:
        with self._lock:
            record = self._tokens.get(_hash(token))
            if record is None:
                return False
            record.revoked = True
            return True

    def revoke_token_id(self, token_id: str) -> None:
        with self._lock:
            for record in self._tokens.values():
                if record.token_id == token_id:
                    record.revoked = True

    def purge_expired(self) -> int:
        now = self._clock()
        with self._lock:
            dead = [k for k, r in self._tokens.items() if now > r.expires_at]
            for k in dead:
                del self._tokens[k]
            return len(dead)

    def count(self) -> int:
        with self._lock:
            return len(self._tokens)

    def list_tokens(self) -> list[dict]:
        """UI-safe inventory for the host Agents panel (audit P0: authorized
        agent management + access revocation). Never exposes raw tokens or
        hashes — only token ids, scopes and liveness."""
        now = self._clock()
        with self._lock:
            return [
                {
                    "token_id": r.token_id,
                    "scopes": sorted(r.scopes),
                    "expires_in_s": max(0, int(r.expires_at - now)),
                    "revoked": r.revoked,
                    "expired": now > r.expires_at,
                }
                for r in self._tokens.values()
            ]

    def __repr__(self) -> str:  # never leaks tokens
        return f"<TokenStore tokens={self.count()}>"