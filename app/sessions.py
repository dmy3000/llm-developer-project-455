"""Сессии чата: identity, соединения с MCP, история планировщика.

Одна сессия = один пользователь чата. При открытии сессии backend —
доверенный клиент — выпускает у издателя токены для всех MCP-серверов
(по одному на resource, RFC 8707) и держит открытые соединения; claims
токена определяют, какие инструменты увидит модель.
"""
from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from core import config, db
from core.mcpclient import McpPool
from core.tokens import Tokens
from app import escalation, permissions


@dataclass
class Session:
    login: str
    user: config.User
    tokens: Tokens
    pool: McpPool
    claims: dict = field(default_factory=dict)   # claims токена сессии
    allowlist: permissions.Allowlist | None = None
    thread: list = field(default_factory=list)   # история планировщика
    trace: list[str] = field(default_factory=list)
    trace_id: str = ""                           # сквозной id текущего хода
    planner: object | None = None                # собирается лениво на первом ходе
    candidate: object | None = None              # не опубликована до проверки выхода
    pep: object | None = None                    # клиент PDP, заводится лениво
    guard_state: dict = field(default_factory=lambda: {"ok": True})  # verdikt guardrail хода
    session_id: str = field(default_factory=lambda: f"sess_{uuid.uuid4().hex[:8]}")

    turn_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    action_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    action_result: tuple | None = None
    ticket: escalation.Result | None = None
    delivery: dict | None = None
    kb_searches: list[dict] | None = None  # только на время проверяемого хода

    @asynccontextmanager
    async def turn(self):
        from inference.providers import finish_turn

        async with self.turn_lock:
            self.trace_id = f"tr_{uuid.uuid4().hex[:12]}"
            self.action_result = None
            self.guard_state["ok"] = False
            self.guard_state["handoff"] = False
            try:
                yield self.trace_id
            finally:
                self.kb_searches = None
                finish_turn(self.trace_id)
                self.action_result = None
                self.ticket = None
                self.delivery = None
                self.guard_state["handoff"] = False
                self.guard_state["ok"] = False
                if self.candidate is not None:
                    from app import cards
                    cards.settle(self, self.candidate, "denied")

    def note(self, tool: str) -> None:
        self.trace.append(tool)


SESSIONS: dict[str, Session] = {}


async def open_session(login: str) -> Session:
    user = config.USERS.get(login)
    if user is None:
        raise KeyError(f"неизвестный пользователь: {login}")

    tokens = Tokens(login)
    claims = await tokens.claims("accounts")
    pool = McpPool(tokens, resource_keys=("accounts", "transactions", "kb", "actions"))
    await pool.connect()

    session = Session(
        login=login, user=user, tokens=tokens, pool=pool,
        claims=claims, allowlist=permissions.allowlist_from_claims(claims),
    )
    db.execute(
        "insert into sessions(session_id, login, sub) values (%s, %s, %s)",
        (session.session_id, login, user.sub),
    )
    SESSIONS[session.session_id] = session
    return session


def pep_of(session: Session):
    """Клиент PDP сессии (лениво): субъектные факты — из claims токена."""
    from app.pep import Pep

    if session.pep is None:
        session.pep = Pep(session.session_id, session.claims, session.guard_state)
    return session.pep


def get(session_id: str) -> Session | None:
    return SESSIONS.get(session_id)
