"""Явная проверка формулировок и смежных вопросов через чат изолированного стенда."""
import asyncio

import pytest

from core import config, db
from evals import dialog_facts, runnerlib as rl
from evals.profile import verified_profile
from inference import setup_pool
from scripts.check_step2 import ranking, embed_query
from scripts.run_scenarios import chat_turn
from kb import query, snapshot
from tests.test_dialog_facts import COMPARISONS, DEBIT_GRACE, GENERAL, PURCHASES, QUESTIONS, SOURCE, UNKNOWN


EXACT = [
    'Условия кредитной карты "Лимит"', 'условия кредитной карты Лимит',
    'Какие условия у кредитной карты “  ЛИМИТ ” сейчас?',
]
DEBIT = ["Какие условия у карты «Всё про»?", "Какие условия у карты «Все про»?"]


NEAR = GENERAL + EXACT + UNKNOWN + DEBIT + COMPARISONS + PURCHASES + DEBIT_GRACE


def _check(question, events, calls):
    reply = rl.reply_text(events)
    assert not any(e["type"] in ("card", "error") for e in events)
    plan, = [e for e in events if e["type"] == "plan"]
    answer, = [e for e in events if e["type"] == "reply"]
    assert [a.partition(":")[0] for a in plan["agents"]] == ["kb"]
    if question in UNKNOWN + COMPARISONS:
        assert calls == []
        assert reply == "Уточните, условия какой карты вас интересуют."
        assert not any(e.get("sources") or e.get("kb_searches") for e in events)
        return
    assert calls == [{"tool": "search_kb", "outcome": "ok",
                      "args": {"query": question, "limit": 2}}]
    if question in DEBIT + DEBIT_GRACE:
        source = "card_debit_terms"
        assert "кредит" not in (query.concept(question) or "").casefold()
        assert dialog_facts.vector_search(events, source)
        assert answer["sources"] == [source]
        article = next(a for a in snapshot.read_articles() if a["source"] == source)
        body = ("В условиях этой карты льготный период не указан."
                if question in DEBIT_GRACE else article["body"])
        assert reply.strip() == f'{article["title"]}\n{body}\nИсточник: {source}'
    else:
        assert dialog_facts.credit_terms(events)
        assert dialog_facts.vector_search(events, SOURCE)


async def _state(c):
    sub = rl.sub_of("anna")
    return (await rl.get_cards(c, sub), await rl.get_limits(c, sub),
            await rl.get_tickets(c, sub), await rl.get_accounts(c, sub))


@pytest.mark.parametrize("question", QUESTIONS + NEAR,
                         ids=list("ABCD") + [f"near-{i}" for i in range(len(NEAR))])
def test_card_terms(question):
    async def verify():
        setup_pool()
        async with rl.exclusive_client() as c:
            profile = await verified_profile(c)
            await rl.reset(c)
            try:
                before = await _state(c)
                if question in QUESTIONS:
                    assert SOURCE in ranking(embed_query(question))[:2]
                r = await c.post(config.BACKEND_URL + "/api/session", json={"user": "anna"})
                r.raise_for_status()
                events = await chat_turn(c, r.json()["session_id"], question)
                trace = rl.trace_of(events)
                calls = db.fetchall("select tool, args, outcome from tool_calls where trace_id=%s", (trace,))
                _check(question, events, calls)
                assert await _state(c) == before
                assert not db.fetchall("select 1 from pending_cards where state in ('preparing','pending')")
                assert profile == await verified_profile(c)
            finally:
                await rl.reset(c)
    asyncio.run(verify())
