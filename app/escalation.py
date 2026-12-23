"""Одна попытка передачи оператору в рамках хода, с карточкой или без неё."""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass

from app import audit, cards, permissions

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Result:
    outcome: str
    ticket_id: str = ""
    audit_failed: bool = False

    def text(self) -> str:
        if self.ticket_id:
            text = f"Обращение оператору создано. Номер тикета — {self.ticket_id}."
        elif self.outcome == "denied":
            text = "Передача оператору отклонена. Обращение не создано."
        else:
            text = "Исход передачи неизвестен. Проверьте список обращений перед повтором."
        if self.audit_failed:
            text += " Не удалось записать событие аудита."
        return text

    def tool_result(self) -> dict:
        if self.ticket_id:
            return {"ticket_id": self.ticket_id, "status": "open"}
        return {"error": self.outcome}


def _parse(data) -> Result:
    if isinstance(data, dict):
        ticket = data.get("ticket_id")
        if (isinstance(ticket, str) and re.fullmatch(r"t_[a-zA-Z0-9_-]+", ticket)
                and data.get("status") == "open" and "error" not in data and data.get("ok", True) is True):
            return Result("escalated", ticket)
        if not ticket and data.get("error") in ("denied", "forbidden") and data.get("status") != "open":
            return Result("denied")
    return Result("unknown")


async def request(session, args: dict, card=None) -> Result:
    async with session.action_lock:
        if not session.guard_state.get("handoff"):
            return Result("denied")
        if session.ticket is not None:
            return session.ticket
        if (session.action_result is not None or not session.guard_state.get("ok")
                or not permissions.admit(session.allowlist, "create_ticket", args).allowed):
            return Result("denied")
        if card is not None:
            current = cards.active(session)
            if not current or current.pending_id != card.pending_id:
                return Result("denied")

        # Даже при потере ответа запретить повтор со стороны агента и резерва.
        session.ticket = Result("unknown")
        try:
            session.note("create_ticket")
            data = await session.pool.call("actions", "create_ticket", args)
            session.ticket = _parse(data)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("trace=%s ticket_error=%s", session.trace_id, type(exc).__name__)
        finally:
            result = session.ticket
            if card is not None and result.outcome != "denied":
                cards.settle(session, card, "rejected")
            try:
                audit.append(session.user.sub, "escalation",
                             "error" if result.outcome == "unknown" else result.outcome,
                             trace_id=session.trace_id, session_id=session.session_id,
                             args={"action": card.action} if card else {},
                             detail=result.ticket_id or result.outcome)
            except Exception as exc:
                log.error("trace=%s ticket_id=%s audit_error=%s", session.trace_id,
                          result.ticket_id, type(exc).__name__)
                session.ticket = Result(result.outcome, result.ticket_id, audit_failed=True)
        return session.ticket
