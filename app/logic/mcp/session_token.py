"""Session tokens: how the assistant's own Claude Code process reaches the MCP server.

The agent in the runner must act with the permissions of the user who is chatting —
not with an API key of that user (it would work on the whole API, from anywhere,
for as long as it exists) and not with a service account. So each chat session gets
a token that is good for one thing only: the plugin's ``/mcp/session`` endpoint.

``lxmcp_<session id>.<expiry, unix seconds>.<HMAC-SHA256 signature>``

* It names a chat session, not a user. The endpoint looks the session up and acts
  for its owner — and only while that session exists, is not archived and has a turn
  running in the runner.
* It is stateless (nothing to store, valid on every instance) and signed with a key
  derived from the plugin↔bridge secret, which the agent cannot read.
* It expires; the plugin hands the runner a fresh one with the next message.

The token is a bearer credential inside the runner container. What it is worth
there, and why real changes need more than the token, is described in ``docs/mcp.md``.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import time
from typing import Optional

PREFIX = "lxmcp_"
DEFAULT_TTL_S = 2 * 3600
# A token is replaced with the next message once less than this is left of it.
REFRESH_MARGIN_S = 30 * 60
_KEY_CONTEXT = b"lyndrix-ai-assistant/mcp-session-token/v1"
_TOKEN_RE = re.compile(r"^lxmcp_([A-Za-z0-9_-]{8,64})\.(\d{1,12})\.([A-Za-z0-9_-]{43})$")


def derive_key(secret: str) -> bytes:
    """The signing key, derived from the plugin↔bridge secret (never that secret itself)."""
    if not secret:
        raise ValueError("no secret to derive the session-token key from")
    return hmac.new(secret.encode("utf-8"), _KEY_CONTEXT, hashlib.sha256).digest()


def _signature(key: bytes, session_id: str, expires_at: int) -> str:
    mac = hmac.new(key, f"{session_id}.{expires_at}".encode("ascii"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode("ascii").rstrip("=")


def mint(key: bytes, session_id: str, *, ttl_s: int = DEFAULT_TTL_S, now: Optional[float] = None) -> tuple[str, int]:
    """``(token, expires_at)`` for one chat session."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", session_id):
        raise ValueError("session id cannot be carried in a session token")
    expires_at = int(time.time() if now is None else now) + int(ttl_s)
    return f"{PREFIX}{session_id}.{expires_at}.{_signature(key, session_id, expires_at)}", expires_at


def verify(key: bytes, token: Optional[str], *, now: Optional[float] = None) -> Optional[str]:
    """The session id a valid, unexpired token was minted for — else ``None``."""
    match = _TOKEN_RE.match(token or "")
    if match is None:
        return None
    session_id, expires_raw, signature = match.groups()
    expires_at = int(expires_raw)
    if not hmac.compare_digest(signature.encode("ascii"), _signature(key, session_id, expires_at).encode("ascii")):
        return None
    if expires_at <= (time.time() if now is None else now):
        return None
    return session_id
