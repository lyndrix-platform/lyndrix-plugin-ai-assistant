"""What the agent may reach: its own Lyndrix identity and allowed Vault spaces.

The assistant gets a dedicated Lyndrix user (``ai-assistant``, system flag
``bot``) with an API key the plugin issues once and keeps in the plugin's Vault
space. The runner container receives ``LYNDRIX_API_URL`` / ``LYNDRIX_API_KEY``
so Claude Code can call the Lyndrix REST API with exactly the permissions the
operator grants that user — roles and groups are managed in the normal Users
page, nothing is hard-wired here beyond the plugin's own ``agent`` role.

Vault spaces: the operator lists the KV spaces (paths below the ``lyndrix``
mount, e.g. ``plugins/lyndrix.plugin.docker``) the agent may read. The agent
fetches them through this plugin's API; every read is logged.

TODO(agent): user/api-key creation and arbitrary Vault reads use core-internal
modules (``core.components.auth.logic.*``, ``core.components.vault.logic.kv_helper``)
because ``core.api`` has no surface for them yet — expose them there and drop
these imports.
"""
from __future__ import annotations

import secrets
from typing import Iterable, Optional

from core.api import get_logger

log = get_logger("Plugin:AI:Access")

ASSISTANT_USERNAME = "ai-assistant"
ASSISTANT_ROLE = "role:lyndrix.plugin.ai_assistant:agent"
API_KEY_LABEL = "lyndrix-ai-runner"
# Label of the keys behind a chat session's MCP calls (see mint_delegation_key).
DELEGATION_KEY_LABEL = "ai-assistant-mcp-delegation"
DELEGATION_KEY_MAX_AGE_S = 300


def ensure_assistant_user() -> dict:
    """Create the bot user if missing; returns ``{username, created, roles}``. Blocking."""
    from core.components.auth.logic.hashing import hash_password
    from core.components.auth.logic.models import User
    from core.components.database.logic.db_service import db_instance

    with db_instance.SessionLocal() as s:
        user = s.query(User).filter(User.username == ASSISTANT_USERNAME).first()
        if user is not None:
            roles = list(user.roles or [])
            changed = False
            if "bot" not in roles:
                roles.append("bot")
                changed = True
            if ASSISTANT_ROLE not in roles:
                roles.append(ASSISTANT_ROLE)
                changed = True
            if changed:
                user.roles = sorted(set(roles))
                s.commit()
            return {"username": ASSISTANT_USERNAME, "created": False, "roles": sorted(set(roles))}
        # A random password nobody knows: the account is API-key only.
        user = User(
            username=ASSISTANT_USERNAME,
            hashed_password=hash_password(secrets.token_urlsafe(32)),
            full_name="Lyndrix KI-Assistent",
            email=None,
            roles=["bot", ASSISTANT_ROLE],
            groups=[],
            extra_permissions=[],
        )
        s.add(user)
        try:
            s.commit()
        except Exception as exc:  # noqa: BLE001 — a peer/parallel call created it first (1062)
            s.rollback()
            if "1062" not in str(exc) and "UNIQUE" not in str(exc).upper():
                raise
            return {"username": ASSISTANT_USERNAME, "created": False, "roles": ["bot", ASSISTANT_ROLE]}
    log.info(f"Created the assistant account '{ASSISTANT_USERNAME}' (bot).")
    return {"username": ASSISTANT_USERNAME, "created": True, "roles": ["bot", ASSISTANT_ROLE]}


def issue_api_key() -> str:
    """Mint a fresh API key for the assistant (old keys with our label are revoked). Blocking."""
    from core.components.auth.logic.api_key_service import api_key_service

    try:
        for info in api_key_service.list_for_user(ASSISTANT_USERNAME):
            if getattr(info, "label", "") == API_KEY_LABEL and not getattr(info, "revoked", False):
                api_key_service.revoke(info.id, ASSISTANT_USERNAME)
    except Exception as exc:  # noqa: BLE001 — an unrevoked old key is not fatal
        log.debug(f"Could not revoke previous assistant keys: {exc}")
    raw, _info = api_key_service.create(ASSISTANT_USERNAME, label=API_KEY_LABEL)
    return raw


def assistant_key_valid(raw: Optional[str]) -> bool:
    """Whether a stored key still authenticates as the assistant (an admin may have
    revoked it in the UI; the plugin then kept injecting a dead key). Blocking."""
    if not raw:
        return False
    from core.components.auth.logic.api_key_service import api_key_service

    resolved = api_key_service.verify(str(raw))
    return resolved is not None and getattr(resolved, "username", None) == ASSISTANT_USERNAME


def revoke_assistant_keys() -> int:
    """Revoke every live key this plugin issued to the assistant account (plugin
    disabled: nothing may keep acting as the agent). Idempotent; blocking."""
    from core.components.auth.logic.api_key_service import api_key_service

    revoked = 0
    for info in api_key_service.list_for_user(ASSISTANT_USERNAME):
        if getattr(info, "label", "") == API_KEY_LABEL and not getattr(info, "revoked", False):
            if api_key_service.revoke(info.id, ASSISTANT_USERNAME):
                revoked += 1
    if revoked:
        log.info(f"Revoked {revoked} API key(s) of '{ASSISTANT_USERNAME}'.")
    return revoked


def mint_delegation_key(username: str) -> tuple[str, int]:
    """A Lyndrix API key of ``username`` for ONE in-process MCP call; ``(raw, id)``. Blocking.

    The core authorizes every API route from the credential of the request, and it has
    no way to say "this in-process call is made for user X". So a call the MCP server
    makes for a chat session carries a key of the session's owner that exists only for
    that call: created here, used inside this process, deleted by
    :func:`drop_delegation_key` in the same request. It never leaves the core.

    TODO(agent): replace with a delegated identity for in-process dispatch once
    ``core.api`` offers one — then no row is written at all.
    """
    from core.components.auth.logic.api_key_service import api_key_service

    raw, info = api_key_service.create(username, label=DELEGATION_KEY_LABEL)
    return raw, int(info.id)


def drop_delegation_key(key_id: int, username: str) -> None:
    """Delete a delegation key (the row, not just a revoke flag). Blocking, never raises."""
    try:
        from core.components.auth.logic.api_key_service import api_key_service

        api_key_service.delete(key_id, username)
    except Exception as exc:  # noqa: BLE001 — the sweep removes what is left behind
        log.warning(f"Could not delete the MCP delegation key {key_id} of '{username}' — {exc}")


def purge_delegation_keys(max_age_s: int = DELEGATION_KEY_MAX_AGE_S) -> int:
    """Delete delegation keys a crashed request left behind (older than any call can
    run; ``0`` = all of them, for a disabled plugin). Blocking."""
    from datetime import datetime, timedelta

    from core.components.auth.logic.api_key_service import api_key_service
    from core.components.auth.logic.models import UserApiKey
    from core.components.database.logic.db_service import db_instance

    cutoff = datetime.utcnow() - timedelta(seconds=max_age_s)
    with db_instance.SessionLocal() as s:
        rows = s.query(UserApiKey.id, UserApiKey.username).filter(
            UserApiKey.label == DELEGATION_KEY_LABEL, UserApiKey.created_at <= cutoff).all()
    removed = sum(1 for key_id, username in rows if api_key_service.delete(int(key_id), str(username)))
    if removed:
        log.info(f"Removed {removed} leftover MCP delegation key(s).")
    return removed


def parse_vault_spaces(raw: Optional[str]) -> list[str]:
    """``"plugins/a, plugins/b"`` → ``["plugins/a", "plugins/b"]`` (no traversal, no empties)."""
    out: list[str] = []
    for part in str(raw or "").replace("\n", ",").split(","):
        p = part.strip().strip("/")
        if p and ".." not in p and p not in out:
            out.append(p)
    return out


def read_vault_space(space: str, allowed: Iterable[str]) -> dict:
    """Key/values of one allowed space (KeyError when not allowed). Blocking."""
    space = str(space or "").strip().strip("/")
    if not space or space not in set(allowed):
        raise KeyError(space)
    from core.components.vault.logic.kv_helper import read_secret_dict

    return read_secret_dict(space) or {}
