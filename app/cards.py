"""Карточки подтверждений: состояние оркестратора, не текст промпта.

Готовый каркас контрактов: prepare-инструмент возвращает карточку, обёртка
кладёт её в pending_cards (Postgres) и сессию; «да» следующего хода
обслуживается кодом, а не LLM. TTL держит база: истёкшая карточка
принять «да» не может.

На шаге прав решения о карточке переезжают в политику Dogwood
(Prepare → ConfirmCard → Execute), каркас остаётся, добавляется PEP.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from core import config, db

YES = ("да", "ага", "давай", "конечно", "подтверждаю", "подтверди", "верно", "угу", "продолжай")
NO = ("нет", "не надо", "отмена", "отменить", "откажись", "не нужно", "стоп")



@dataclass
class Card:
    pending_id: str
    action: str
    details: dict
    view: dict
    session_id: str
    sub: str
    ttl_sec: int = 0

    def public_view(self, ttl_sec: int) -> dict:
        return {**self.view, "action": self.action, "ttl_sec": ttl_sec}


def create(session, action: str, details: dict, view: dict, *, staged: bool = False) -> Card:
    """Новая карточка на сессию: прежняя активная сбрасывается в replaced."""
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(
            "update pending_cards set state = 'replaced'"
            " where session_id = %s and state in ('pending','preparing')",
            (session.session_id,),
        )
        pending_id = f"p_{uuid.uuid4().hex[:8]}"
        expires = datetime.now(timezone.utc) + timedelta(seconds=config.CARD_TTL_SEC)
        cur.execute(
            "insert into pending_cards(pending_id, session_id, sub, action, details, card, expires_at, state)"
            " values (%s, %s, %s, %s, %s, %s, %s, %s)",
            (
                pending_id, session.session_id, session.user.sub, action,
                _json(details), _json(view), expires, "preparing" if staged else "pending",
            ),
        )
        conn.commit()
    card = Card(pending_id, action, details, view, session.session_id, session.user.sub)
    if staged:
        session.candidate = card
    return card


def publish(session, card: Card) -> Card | None:
    """Разрешаем показ только проверенной карточки без продления срока."""
    row = db.fetchone(
        "update pending_cards set state='pending' where pending_id=%s and session_id=%s"
        " and sub=%s and state='preparing' and expires_at > clock_timestamp() returning pending_id",
        (card.pending_id, session.session_id, session.user.sub),
    )
    if not row:
        return None
    session.candidate = None
    return active(session)


def active(session) -> Card | None:
    row = db.fetchone(
        "select pending_id, action, details, card, sub,"
        " ceil(extract(epoch from expires_at - clock_timestamp()))::int as ttl"
        " from pending_cards where session_id=%s and sub=%s and state='pending'"
        " and expires_at > clock_timestamp() order by created_at desc limit 1",
        (session.session_id, session.user.sub),
    )
    if not row or row["ttl"] <= 0:
        return None
    return Card(row["pending_id"], row["action"], row["details"], row["card"],
                session.session_id, row["sub"], row["ttl"])


def is_closed(session, pending_id: str) -> bool:
    """Снять привязку можно только по подтверждённому состоянию своей карточки."""
    row = db.fetchone(
        "select state, expires_at <= clock_timestamp() as expired from pending_cards"
        " where pending_id=%s and session_id=%s and sub=%s",
        (pending_id, session.session_id, session.user.sub),
    )
    if not row:
        return False
    return row["state"] in {"confirmed", "rejected", "denied", "expired", "replaced"} or (
        row["state"] == "pending" and row["expired"]
    )


def settle(session, card: Card, state: str) -> None:
    db.execute(
        "update pending_cards set state=%s where pending_id=%s and session_id=%s"
        " and sub=%s and state in ('pending','preparing')",
        (state, card.pending_id, session.session_id, session.user.sub),
    )
    if session.candidate is card:
        session.candidate = None


_READ = re.compile(
    r"(?:(?:покажи|скажи|расскажи|подскажи|проверь|объясни|уточни)(?:те)?|"
    r"почему|зачем|сколько|где|когда|как|как(?:ие|ой|ая|ую|ое|их|ом|им)|что|кто|"
    r"можно ли|есть ли|нет ли|могу ли|будет ли|нужно ли|привет|здравствуйте)\b"
)
_PERSON = (r"(?:(?:жив(?:ой|ым|ого|ому) )?(?:(?:оператор|человек|менеджер|специалист)(?:а|у|ом)?|"
           r"поддержк(?:а|и|у|ой)))")
_HANDOFF = re.compile(
    rf"(?:(?:(?:можно|можете)(?: ли)? |хочу |нужен |нужна )?"
    rf"(?:(?:позови(?:те)?|позвать|соедини(?:те|ть)?|переведи(?:те)?|перевести|"
    rf"подключи(?:те|ть)?|связаться|поговорить|вызови(?:те)?|вызвать) )?"
    rf"(?:меня )?(?:с |на |к |в )?{_PERSON}(?: поддержки)?|"
    r"(?:оформи|создай|открой)(?:те)? (?:тикет|обращение)(?: в поддержку)?)"
)
_ACTION = re.compile(r"(?:заблокируй|блокируй|поставь|установи|подними|увеличь|снизь|"
                     r"измени|поменяй|обнови|смени|повысить|заблокировать|изменить)(?:те)?\b")


def classify_answer(text: str, *, has_card: bool = True) -> str:
    """topic — только чтение, request — обычное планирование остальных задач."""
    phrase = " ".join(text.casefold().split()).rstrip("!.").strip()
    if phrase in NO or re.fullmatch(r"(?:нет[, ]+)?не подтверждаю", phrase):
        return "no"
    if phrase in YES:
        return "yes"

    words = re.sub(r"\s+", " ", re.sub(r"\bпожалуйста\b|[,;]", " ", phrase)).strip()
    words = re.sub(r"^(?:привет|здравствуйте) ", "", words)
    request = re.sub(r"^(?:да|нет|ага|угу|конечно|а) ", "", words)
    if not has_card:
        request = re.sub(r"^но (?:сначала )?", "", request)
    if _HANDOFF.fullmatch(request) or (
        request.startswith(("можно ", "можете ")) and _HANDOFF.fullmatch(request.rstrip("?"))
    ):
        return "operator"
    if _READ.match(words) or _READ.match(request):
        return "topic"
    if re.match(r"(?:да|нет|наверное|ага|угу|верно|конечно)\b", words):
        return "uncertain"
    if re.search(r"\b(?:подтверждаю|подтверди|подтверждай)\b", words):
        return "uncertain"
    if re.search(rf"\b{_PERSON}\b", words):
        if re.search(r"\b(?:не|без)\b", words):
            if re.search(r"\b(?:покажи|скажи|подскажи|расскажи)(?:те)?\b", words):
                return "topic"
            return "no_handoff" if words.startswith(("не ", "без ")) else "uncertain"
        return "topic" if "?" in words else "uncertain"
    if _ACTION.match(request):
        return "action"
    return "request"


def _json(value) -> str:
    import json

    return json.dumps(value, ensure_ascii=False)
