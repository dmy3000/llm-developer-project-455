"""Одна попытка передачи оператору в рамках хода, с карточкой или без неё."""
from __future__ import annotations

import asyncio
import logging
import hashlib
import json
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


def delivery_for(session, key, message, pending_id):
    payload = json.dumps([message, pending_id], ensure_ascii=False).encode()
    return dict(key=key, digest=hashlib.sha256(payload).hexdigest(),
                trace=session.trace_id, session=session.session_id, automatic=False)


def recover(session):
    """Поиск по владельцу и ID, включая потерю ответа после записи."""
    from services.store import delivered_ticket
    if not session.delivery:
        return None
    row = delivered_ticket(session.user.sub, session.delivery["key"])
    if not row:
        return None
    original = row["delivery"]
    if original["digest"] != session.delivery["digest"]:
        return Result("denied")
    session.delivery = original
    try:
        audit.ticket_success(session.user.sub, row["id"])
    except Exception:
        return Result("escalated", row["id"], audit_failed=True)
    return Result("escalated", row["id"])


async def request(session, args: dict, card=None, *, automatic=False) -> Result:
    async with session.action_lock:
        if set(args) - {"subject", "note"} or not (automatic or session.guard_state.get("handoff")):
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
            if session.delivery:
                session.delivery["automatic"] = automatic
                args = dict(args, delivery=session.delivery)
            data = await session.pool.call("actions", "create_ticket", args)
            session.ticket = Result("denied") if isinstance(data, dict) and data.get("error") == "conflict" else _parse(data)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("trace=%s ticket_error=%s", session.trace_id, type(exc).__name__)
        finally:
            if session.delivery and session.ticket.outcome == "unknown":
                try:
                    session.ticket = recover(session) or session.ticket
                except Exception:
                    log.warning("trace=%s ticket_lookup_failed", session.trace_id)
            result = session.ticket
            if card is not None and result.outcome != "denied":
                cards.settle(session, card, "rejected")
            try:
                if result.ticket_id and session.delivery:
                    audit.ticket_success(session.user.sub, result.ticket_id)
                else:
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
