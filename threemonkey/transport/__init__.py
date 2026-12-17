"""Authenticated transport (P0-5): pairing/token auth, WSS server+client.

Security invariants live in server.validate_bind, auth.PairingStore/
TokenStore and the per-connection replay/rate/size gates — see §10 of
MASTER_SPEC_v2 and docs/PROTOCOL.md.
"""
from .auth import (
    ANY_SCOPE_OPERATIONS,
    CONTROL_OPERATIONS,
    OBSERVE_OPERATIONS,
    UNSUPPORTED_OPERATIONS,
    AuthError,
    PairingStore,
    Scope,
    Session,
    TokenStore,
)
from .server import (
    CLOSE_FORBIDDEN,
    CLOSE_PROTOCOL,
    CLOSE_RATE,
    CLOSE_UNAUTHORIZED,
    SecurityError,
    TransportConfig,
    TransportError,
    TransportServer,
    validate_bind,
)
from .client import ClientError, HostClient

__all__ = [
    "ANY_SCOPE_OPERATIONS", "CONTROL_OPERATIONS", "OBSERVE_OPERATIONS",
    "UNSUPPORTED_OPERATIONS", "AuthError", "PairingStore", "Scope", "Session",
    "TokenStore", "CLOSE_FORBIDDEN", "CLOSE_PROTOCOL", "CLOSE_RATE",
    "CLOSE_UNAUTHORIZED", "SecurityError", "TransportConfig", "TransportError",
    "TransportServer", "validate_bind", "ClientError", "HostClient",
]