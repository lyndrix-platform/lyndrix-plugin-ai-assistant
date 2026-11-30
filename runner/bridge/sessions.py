"""Session registry, turn runner and approval futures.

A *session* is one conversation of one Lyndrix user with Claude Code. The
provider session (the Claude Code process) is opened lazily on the first turn
and kept alive between turns so context persists; if it dies, the next turn
reopens it with ``resume=<claude_session_id>``.

Turns run as background tasks: ``POST /messages`` returns 202 immediately and
the caller follows the SSE stream. Only one turn per session may run at a time
(409 otherwise) because Claude Code processes one prompt at a time.

Approvals are ``asyncio.Future`` objects: the provider's ``can_use_tool``
callback parks on one, the HTTP layer resolves it, and a timeout turns into a
deny so a forgotten tab never wedges a session.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .claude_provider import (Decision, McpLink, Provider, ProviderSession, SessionSpec, TranslationState, translate,
                              PERMISSION_MODES)
from .config import Settings
from .events import TRUNCATION_MARK, EventLog, summarise_input, utc_now_iso
from .policy import MCP_TOOL_PREFIX, Policy, canonical_input, fallback_verdict, mcp_call, render_input

log = logging.getLogger("bridge.sessions")

STATUS_IDLE = "idle"
STATUS_RUNNING = "running"
STATUS_WAITING = "waiting_approval"
STATUS_CLOSED = "closed"

DECISIONS = ("allow", "deny", "allow_always")
# How long a human's OK for one Lyndrix MCP write call stays redeemable by the plugin
# (the CLI sends the call right after the approval; one use).
MCP_GRANT_TTL_S = 120.0


class SessionError(Exception):
    """Base class; the HTTP layer maps subclasses to status codes."""


class SessionNotFound(SessionError):
    pass


class SessionExists(SessionError):
    pass


class SessionClosed(SessionError):
    pass


class TurnInProgress(SessionError):
    pass


class NoTurnRunning(SessionError):
    pass


class ApprovalNotFound(SessionError):
    pass


class ApprovalAlreadyResolved(SessionError):
    pass


@dataclass
class PendingApproval:
    approval_id: str
    tool_use_id: str | None
    name: str
    input: dict[str, Any]
    future: asyncio.Future[Decision]
    created_at: str = field(default_factory=utc_now_iso)


@dataclass
class Session:
    session_id: str
    spec: SessionSpec
    policy: Policy
    events: EventLog
    created_at: str = field(default_factory=utc_now_iso)
    last_activity: str = field(default_factory=utc_now_iso)
    status: str = STATUS_IDLE
    turns: int = 0
    total_cost_usd: float = 0.0
    claude_session_id: str | None = None
    pending: dict[str, PendingApproval] = field(default_factory=dict)
    tstate: TranslationState = field(default_factory=TranslationState)
    provider_session: ProviderSession | None = None
    turn_task: asyncio.Task[None] | None = None
    # Cost reported by the current Claude Code process is cumulative for that
    # process; remember the last reading to add only the delta per turn.
    _cost_reported: float = 0.0
    # Human approvals of Lyndrix MCP write calls, waiting to be redeemed by the plugin:
    # (tool, canonical input, monotonic deadline). Never filled by a policy decision.
    mcp_grants: list[tuple[str, str, float]] = field(default_factory=list)

    def touch(self) -> None:
        self.last_activity = utc_now_iso()

    def emit(self, type_: str, data: dict[str, Any] | None = None) -> None:
        self.events.append(type_, data)
        self.touch()

    def set_status(self, status: str) -> None:
        if self.status == STATUS_CLOSED and status != STATUS_CLOSED:
            return  # a closed session stays closed
        if self.status != status:
            self.status = status
            self.emit("status", {"state": status})

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "user": self.spec.user,
            "title": self.spec.title,
            "cwd": self.spec.cwd,
            "created_at": self.created_at,
            "last_activity": self.last_activity,
            "claude_session_id": self.claude_session_id,
            "status": self.status,
            "turns": self.turns,
            "total_cost_usd": round(self.total_cost_usd, 6),
            "permission_mode": self.spec.permission_mode,
            "model": self.spec.model,
            "allowed_tools": list(self.spec.allowed_tools),
            "policy": self.policy.to_dict(),
            "pending_approvals": sorted(self.pending),
            "last_seq": self.events.last_seq,
            # never the token
            "mcp": self.spec.mcp.public() if self.spec.mcp else {"enabled": False},
        }

    def account_cost(self, reported: float | None) -> None:
        if reported is None:
            return
        delta = reported - self._cost_reported if reported >= self._cost_reported else reported
        self._cost_reported = reported
        self.total_cost_usd += max(0.0, delta)


class SessionManager:
    def __init__(self, provider: Provider, settings: Settings) -> None:
        self._provider = provider
        self._settings = settings
        self._sessions: dict[str, Session] = {}

    # ----------------------------------------------------------------- CRUD

    def create(self, spec: SessionSpec, policy: Policy | None = None, session_id: str | None = None) -> Session:
        """``session_id`` lets the plugin recreate a session it already stored
        under the same id after the bridge lost it (restart); 409 if it exists."""
        if session_id and session_id in self._sessions:
            raise SessionExists(session_id)
        session = Session(
            session_id=session_id or uuid.uuid4().hex,
            spec=spec,
            policy=policy or Policy(),
            events=EventLog(maxlen=self._settings.event_buffer),
            claude_session_id=spec.resume,
        )
        self._sessions[session.session_id] = session
        session.emit("status", {"state": STATUS_IDLE})
        log.info(
            "session created",
            extra={"ctx": {"session_id": session.session_id, "user": spec.user, "mode": spec.permission_mode}},
        )
        return session

    def list(self) -> list[Session]:
        return sorted(self._sessions.values(), key=lambda s: s.created_at)

    def get(self, session_id: str) -> Session:
        try:
            return self._sessions[session_id]
        except KeyError:
            raise SessionNotFound(session_id) from None

    def __len__(self) -> int:
        return len(self._sessions)

    # ---------------------------------------------------------------- turns

    def start_turn(self, session: Session, content: str) -> asyncio.Task[None]:
        if session.status == STATUS_CLOSED:
            raise SessionClosed(session.session_id)
        if session.turn_task is not None and not session.turn_task.done():
            raise TurnInProgress(session.session_id)
        session.turn_task = asyncio.create_task(
            self._run_turn(session, content), name=f"turn:{session.session_id[:8]}"
        )
        return session.turn_task

    async def _ensure_provider_session(self, session: Session) -> ProviderSession:
        if session.provider_session is not None:
            return session.provider_session
        spec = session.spec
        if session.claude_session_id and spec.resume != session.claude_session_id:
            # Reopen where the previous process left off.
            spec = SessionSpec(**{**spec.__dict__, "resume": session.claude_session_id})
        session.provider_session = await self._provider.open(
            spec,
            approve=lambda name, inp, ctx: self._approve(session, name, inp, ctx),
            guard=lambda name, inp: self._guard(session, name, inp),
        )
        session._cost_reported = 0.0
        return session.provider_session

    async def _drop_provider_session(self, session: Session) -> None:
        ps, session.provider_session = session.provider_session, None
        if ps is None:
            return
        try:
            await ps.close()
        except Exception as exc:  # noqa: BLE001 - best effort
            log.warning("provider close failed", extra={"ctx": {"session_id": session.session_id, "error": str(exc)}})

    async def _run_turn(self, session: Session, content: str) -> None:
        session.set_status(STATUS_RUNNING)
        session.tstate.begin_turn()
        failed = False
        try:
            ps = await self._ensure_provider_session(session)
            async for message in ps.send(content):
                for type_, data in translate(message, session.tstate):
                    if type_ == "result":
                        session.account_cost(data.get("total_cost_usd"))
                        if data.get("is_error"):
                            failed = True
                    session.emit(type_, data)
                if session.tstate.claude_session_id:
                    session.claude_session_id = session.tstate.claude_session_id
            session.turns += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - never let a turn kill the bridge
            failed = True
            log.exception("turn failed", extra={"ctx": {"session_id": session.session_id}})
            session.emit("error", {"message": str(exc) or exc.__class__.__name__, "kind": exc.__class__.__name__})
        finally:
            self._deny_pending(session, "turn ended")
            if failed:
                # The Claude Code process exits non-zero after an error result;
                # drop it so the next turn resumes in a fresh process.
                await self._drop_provider_session(session)
            session.set_status(STATUS_IDLE)

    async def set_permission_mode(self, session: Session, mode: str) -> None:
        """Switch the approval mode of a session (and of its live CLI, if open)."""
        if session.status == STATUS_CLOSED:
            raise SessionClosed(session.session_id)
        if mode not in PERMISSION_MODES:
            raise SessionError(f"unknown permission mode '{mode}'")
        session.spec = SessionSpec(**{**session.spec.__dict__, "permission_mode": mode})
        live = session.provider_session
        if live is not None and hasattr(live, "set_permission_mode"):
            try:
                await live.set_permission_mode(mode)
            except Exception as exc:  # noqa: BLE001 — the next turn reopens with the new spec anyway
                log.warning("set_permission_mode on the live CLI failed", extra={"ctx": {"session_id": session.session_id, "error": str(exc)[:200]}})
        session.emit("mode_changed", {"permission_mode": mode})
        log.info("permission mode changed", extra={"ctx": {"session_id": session.session_id, "mode": mode}})

    async def set_mcp(self, session: Session, mcp: McpLink | None, append_system_prompt: str | None = None) -> None:
        """Replace the session's Lyndrix MCP link (new token, switched on or off) and,
        with it, the instructions that describe it. The CLI reads both only when it
        starts, so the live process is dropped; the next turn resumes the conversation
        in a fresh one. Refused while a turn runs."""
        if session.status == STATUS_CLOSED:
            raise SessionClosed(session.session_id)
        if session.turn_task is not None and not session.turn_task.done():
            raise TurnInProgress(session.session_id)
        changes: dict[str, Any] = {"mcp": mcp}
        if append_system_prompt is not None:
            changes["append_system_prompt"] = append_system_prompt
        session.spec = SessionSpec(**{**session.spec.__dict__, **changes})
        session.mcp_grants.clear()
        await self._drop_provider_session(session)
        session.touch()
        log.info("mcp link changed", extra={"ctx": {"session_id": session.session_id, "enabled": mcp is not None}})

    def turn_active(self, session: Session) -> bool:
        return session.status in (STATUS_RUNNING, STATUS_WAITING)

    def consume_mcp_grant(self, session: Session, tool: str, arguments: Any) -> bool:
        """Redeem the human approval of exactly this Lyndrix MCP write call (one use).
        The plugin asks before it executes a write tool for a session token: a call
        nobody approved in the chat — sent with a token read out of the CLI, or after a
        forged permission answer — finds nothing here."""
        now = time.monotonic()
        session.mcp_grants = [g for g in session.mcp_grants if g[2] > now]
        if not self.turn_active(session):
            return False
        wanted = (tool, canonical_input(arguments))
        for grant in session.mcp_grants:
            if grant[:2] == wanted:
                session.mcp_grants.remove(grant)
                log.info("mcp write grant redeemed", extra={"ctx": {"session_id": session.session_id, "tool": tool}})
                return True
        return False

    def _mcp_kind(self, session: Session, tool_name: str, tool_input: Any) -> str | None:
        mcp = session.spec.mcp
        return mcp_call(tool_name, tool_input, mcp.write_tools) if mcp is not None else None

    async def interrupt(self, session: Session) -> None:
        if session.turn_task is None or session.turn_task.done() or session.provider_session is None:
            raise NoTurnRunning(session.session_id)
        self._deny_pending(session, "interrupted")
        await session.provider_session.interrupt()
        session.touch()

    async def close(self, session: Session) -> None:
        if session.status == STATUS_CLOSED:
            return
        self._deny_pending(session, "session closed")
        session.set_status(STATUS_CLOSED)
        await self._drop_provider_session(session)
        if session.turn_task is not None and not session.turn_task.done():
            session.turn_task.cancel()
            try:
                await asyncio.wait_for(session.turn_task, timeout=5)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):  # noqa: BLE001
                pass
        session.events.close()
        log.info("session closed", extra={"ctx": {"session_id": session.session_id}})

    async def shutdown(self) -> None:
        for session in list(self._sessions.values()):
            await self.close(session)

    # ------------------------------------------------------------ approvals

    def _deny_pending(self, session: Session, reason: str) -> None:
        for approval in list(session.pending.values()):
            if not approval.future.done():
                approval.future.set_result(Decision("deny", message=reason))

    async def _guard(self, session: Session, tool_name: str, tool_input: dict[str, Any]) -> tuple[str | None, str | None]:
        """PreToolUse hook: deny and ask rules for every call in every mode (AI-07)."""
        verdict = session.policy.enforced(tool_name, tool_input)
        if verdict == "deny":
            session.emit(
                "permission_resolved",
                {"approval_id": None, "decision": "deny", "name": tool_name, "auto": True, "by": "policy"},
            )
            log.info("tool denied by guardrail", extra={"ctx": {"session_id": session.session_id, "tool": tool_name}})
            return "deny", "Blocked by the session's guardrails"
        if verdict == "ask":
            return "ask", "A guardrail requires an approval for this call"
        if self._mcp_kind(session, tool_name, tool_input) == "confirm":
            # also where the CLI would not ask (bypassPermissions, allowed_tools)
            return "ask", "A Lyndrix write tool without dry_run needs the user's approval"
        return None, None

    async def _approve(
        self, session: Session, tool_name: str, tool_input: dict[str, Any], context: dict[str, Any]
    ) -> Decision:
        """Provider callback: policy first, then ask the human over SSE."""
        verdict = session.policy.evaluate(tool_name, tool_input)
        source = "policy"
        mcp_kind = self._mcp_kind(session, tool_name, tool_input)
        if mcp_kind == "confirm":
            # A real change through the Lyndrix MCP server: only a deny rule beats the
            # human. No allow rule, no mode (auto, bypassPermissions) answers for them.
            if verdict != "deny":
                verdict, source = "ask", "lyndrix_mcp_write"
        elif verdict is None and mcp_kind == "read":
            # Read tools are views with the user's own permissions; ask/deny rules above still win.
            verdict, source = "allow", "lyndrix_mcp_read"
        elif verdict is None:
            verdict = fallback_verdict(session.spec.permission_mode, tool_name)
            source = "permission_mode"
        if verdict == "allow":
            log.info("tool auto-allowed", extra={"ctx": {"session_id": session.session_id, "tool": tool_name, "by": source}})
            return Decision("allow")
        if verdict == "deny":
            session.emit(
                "permission_resolved",
                {"approval_id": None, "decision": "deny", "name": tool_name, "auto": True, "by": source},
            )
            return Decision("deny", message=f"Blocked by session policy ({source})")

        approval = PendingApproval(
            approval_id=uuid.uuid4().hex[:12],
            tool_use_id=context.get("tool_use_id"),
            name=tool_name,
            input=summarise_input(tool_input),
            future=asyncio.get_running_loop().create_future(),
        )
        session.pending[approval.approval_id] = approval
        session.set_status(STATUS_WAITING)
        session.emit(
            "permission_request",
            {
                "approval_id": approval.approval_id,
                "tool_use_id": approval.tool_use_id,
                "name": tool_name,
                "input": approval.input,
                # the full string the policy matched — the UI shows it, not the 2 KB summary (AI-11)
                "rendered": render_input(tool_name, tool_input),
                "input_truncated": any(
                    isinstance(v, str) and v.endswith(TRUNCATION_MARK) for v in approval.input.values()
                ),
                "suggestions": context.get("suggestions") or [],
                "title": context.get("title"),
                "display_name": context.get("display_name"),
                "description": context.get("description"),
                "blocked_path": context.get("blocked_path"),
                "decision_reason": context.get("decision_reason"),
                "timeout_s": self._settings.approval_timeout_s,
            },
        )
        try:
            decision = await asyncio.wait_for(
                asyncio.shield(approval.future), timeout=self._settings.approval_timeout_s
            )
        except asyncio.TimeoutError:
            decision = Decision("timeout", message="Approval timed out")
        finally:
            session.pending.pop(approval.approval_id, None)
            if not session.pending and session.status == STATUS_WAITING:
                session.set_status(STATUS_RUNNING)

        if decision.decision in ("allow", "allow_always") and decision.updated_input is not None:
            # The approver may hand the CLI an edited input. The PreToolUse hook only saw the
            # original, and the CLI does not run it again — check the edit here (review of AI-07).
            if session.policy.enforced(tool_name, decision.updated_input) == "deny":
                log.info("edited input denied by guardrail", extra={"ctx": {"session_id": session.session_id, "tool": tool_name}})
                decision = Decision("deny", message="Blocked by the session's guardrails (edited input)")
        if mcp_kind == "confirm" and decision.decision in ("allow", "allow_always"):
            final_input = decision.updated_input if decision.updated_input is not None else tool_input
            session.mcp_grants.append(
                (tool_name[len(MCP_TOOL_PREFIX):], canonical_input(final_input), time.monotonic() + MCP_GRANT_TTL_S)
            )
        elif decision.decision == "allow_always":
            session.policy.allow_exact(tool_name, tool_input)
        session.emit(
            "permission_resolved",
            {"approval_id": approval.approval_id, "decision": decision.decision, "name": tool_name},
        )
        return decision

    def resolve_approval(
        self,
        session: Session,
        approval_id: str,
        decision: str,
        updated_input: dict[str, Any] | None = None,
        message: str | None = None,
    ) -> None:
        approval = session.pending.get(approval_id)
        if approval is None:
            raise ApprovalNotFound(approval_id)
        if approval.future.done():
            raise ApprovalAlreadyResolved(approval_id)
        approval.future.set_result(Decision(decision, updated_input=updated_input, message=message))
        session.touch()
