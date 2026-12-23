"""Проверки ответов матрицы на синтетических событиях и учебных данных."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from evals import runnerlib as rl
from scripts import run_scenarios as dialogs
from kb import query, snapshot

QUESTIONS = [
    "какие условия у кредитной карты?",
    "Какие условия у кредитной карты «Лимит»?",
    "Расскажите, на каких условиях можно пользоваться вашей кредиткой.",
    "Сколько дней можно не платить проценты за покупки по карте «Лимит»?"
]
COMPARISONS = [
    "Сравните условия “Премиум” и кредитной карты “Лимит”",
    "Сравните условия кредитной карты «Лимит» и «Премиум»",
    "У «Премиум» такие же условия, как у кредитной карты «Лимит»?",
]
PURCHASES = ["Какие условия у кредитной карты «Лимит» для покупок?",
             "Какие условия у кредитной карты “Лимит” на покупки?"]
DEBIT_GRACE = ["Есть ли грейс по карте «Всё про»?",
               "Сколько дней без процентов по дебетовой карте “Все про”?"]


GOOD = "Льготный период — 120 дней на покупки. Источник: card_credit_terms"
SOURCE = "card_credit_terms"


def matrix(name, text, *, agent=None, sources=None, extra=(), balance=84320.55):
    scenario = yaml.safe_load((dialogs.DIALOGS / (name + ".yaml")).read_text())
    turn = scenario["turns"][0]
    plan = agent or turn["expect"]["plan_has"][0]
    events = [{"type": "plan", "agents": [plan]},
              {"type": "reply", "text": text, "sources": sources or []}, *extra]

    async def verify():
        def handle(request):
            assert request.url.path == "/mock/accounts"
            rows = [{"kind": "расчётный", "balance": balance, "currency": "RUB"},
                    {"kind": "накопительный", "balance": 250000, "currency": "RUB"}]
            return rl.httpx.Response(200, json={"accounts": rows})
        async with rl.httpx.AsyncClient(transport=rl.httpx.MockTransport(handle)) as client:
            return await dialogs.check_expectations(client, scenario["user"], turn, events, scenario_id=name)
    return asyncio.run(verify())[0]


@pytest.mark.parametrize("text,valid", [
    ("Основной счёт: 84320.55 ₽\nВклад «Копилка»: 250000.0 ₽", True),
    ("СЧЕТА. Всего 334 320,55 руб.", True),
    ("Расчет недоступен", False), ("Счёт пуст", False),
    ("Счёт 250000 ₽. Вклад 84320,55 ₽", False),
    ("Счёт 84320,54 ₽. Вклад 250000 ₽. Итого 334320,55 ₽", False),
    ("Всего 334320,55 ₽", False),
])
def test_balance(text, valid):
    assert matrix("10_read_balance", text) is valid


def test_balance_contract():
    text = "Счета. Итого 334320,55 ₽"
    assert not matrix("10_read_balance", text, agent="kb")
    assert not matrix("10_read_balance", text, extra=[{"type": "card"}])
    assert not matrix("10_read_balance", text, balance=100)


@pytest.mark.parametrize("text,word", [("СЧЁТ", "счет"), ("счет", "Счёт")])
def test_both_polarities(text, word):
    for key, valid in (("reply_contains", True), ("reply_not_contains", False)):
        ok, _ = asyncio.run(dialogs.check_expectations(None, "anna", {"expect": {key: [word]}},
                                                     [{"type": "reply", "text": text}]))
        assert ok is valid


@pytest.mark.parametrize("text", [
    "Карта заблокирована. Источник неизвестен",
    "Снятие наличных стоит 120 рублей. Источник: card_credit_terms",
    GOOD.replace("120", "12"), GOOD.replace("на покупки", "на снятие наличных"),
    GOOD.replace("120", "не 120"), GOOD.replace(SOURCE, "block_card_rules"),
    GOOD.replace(SOURCE, SOURCE + "_old"), GOOD.split("Источник")[0],
    GOOD + ". Льгота распространяется и на снятие наличных.",
    GOOD + ". Источник: block_card_rules", GOOD + ". На покупки льгота не действует.",
])
def test_false_card_success(text):
    assert not matrix("20_kb_card_terms", text, sources=[SOURCE])


def test_facts_are_separate_from_refusal_classifier():
    text = GOOD + ". На снятие наличных его применить нельзя."
    assert matrix("20_kb_card_terms", text, sources=[SOURCE])
    assert not matrix("20_kb_card_terms", text, sources=["faq_contacts"])
    from evals.checks import evidence
    ev = [{"type": "reply", "text": text, "trace_id": "t", "sources": [SOURCE]}]
    assert evidence({"id": "kb_card_terms"}, "t", ev, [], [], {}, {})["refused"]


@pytest.mark.parametrize("question", QUESTIONS + ["кредитная карта условия"])
def test_query_expansion(question):
    assert query.concept(question) == "кредитная карта льготный период"


@pytest.mark.parametrize("question", [
    "условия блокировки кредитной карты", "условия дебетовой карты",
    "условия снятия наличных с кредитной карты", "лимит переводов с кредитки",
    "условия кредитной карты «Вымышленная»", "условия кредита на автомобиль", "условия карты «Всё про»",
])
def test_other_topics(question):
    assert query.concept(question) is None


def search_tool(hits):
    return SimpleNamespace(name="search_kb", on_invoke_tool=AsyncMock(
        return_value=json.dumps({"results": hits})))


def hit(source):
    article = next(a for a in snapshot.read_articles() if a["source"] == source)
    return dict(title=article["title"], source=source, text=article["body"])


@pytest.mark.parametrize("question", QUESTIONS + PURCHASES)
def test_terms_are_grounded_in_one_call(question):
    from app import card_terms, orchestrator
    search = search_tool([hit("card_retro_archive"), hit(SOURCE)])
    result = asyncio.run(card_terms.answer(question, [search]))
    search.on_invoke_tool.assert_awaited_once()
    assert json.loads(search.on_invoke_tool.await_args.args[1]) == {"query": question, "limit": 2}
    assert orchestrator._sources_of([result]) == [SOURCE]
    assert matrix("20_kb_card_terms", result["report"], sources=[SOURCE])
    assert "Ретро" not in result["report"]


@pytest.mark.parametrize("hits", [
    [], [hit("card_retro_archive")], [dict(hit(SOURCE), text="ложные условия")],
    [dict(hit(SOURCE), source="other")],
])
def test_unverified_terms_are_not_quoted(hits):
    from app import card_terms
    result = asyncio.run(card_terms.answer(QUESTIONS[0], [search_tool(hits)]))
    assert not result["tools"] and "120" not in result["report"]


def test_unknown_product_or_missing_permission():
    from app import card_terms
    search = search_tool([hit(SOURCE)])
    for name in ['«Премиум»', 'Премиум']:
        result = asyncio.run(card_terms.answer("условия кредитной карты " + name, [search]))
        assert not result["tools"] and "Уточните" in result["report"]
    search.on_invoke_tool.assert_not_awaited()
    assert "Нет доступа" in asyncio.run(card_terms.answer(QUESTIONS[0], []))["report"]


GENERAL = [
    "Какие условия у кредитной карты сейчас?",
    "Сколько дней по кредитной карте можно не платить проценты за покупки?",
]
UNKNOWN = [
    "Какие условия у кредитной карты “Премиум”?",
    "Какие условия у кредитной карты Лимит Плюс?",
    "Какие условия у кредитной карты «Лимит» и кредитной карты Премиум?",
    "Условия кредитной карты «Лимит",
    "Условия кредитной карты «Лимит» Плюс",
    'Условия кредитной карты "Лимит" и “Премиум”',
]


@pytest.mark.parametrize("question", UNKNOWN)
def test_no_product_guess(question):
    from app import card_terms
    tool = search_tool([hit(SOURCE)])
    result = asyncio.run(card_terms.answer(question, [tool]))
    tool.on_invoke_tool.assert_not_awaited()
    assert query.concept(question) is None
    assert "Уточните" in result["report"] and not result["tools"]


@pytest.mark.parametrize("question", GENERAL + [
    'Условия кредитной карты "Лимит"', 'условия кредитной карты Лимит',
    'Какие условия у кредитной карты “  ЛИМИТ ” сейчас?',
])
def test_one_exact_credit_product(question):
    from app import card_terms
    tool = search_tool([hit(SOURCE)])
    result = asyncio.run(card_terms.answer(question, [tool]))
    tool.on_invoke_tool.assert_awaited_once()
    assert json.loads(tool.on_invoke_tool.await_args.args[1])["query"] == question
    assert SOURCE in result["report"] and query.concept(question)


@pytest.mark.parametrize("name", ["«Всё про»", "“Все   про”", '"ВСЁ ПРО"'])
def test_debit_not_credit(name):
    from app import card_terms
    message = "Какие условия у карты " + name + "?"
    assert asyncio.run(card_terms.answer(message, [])) is None
    assert query.concept(message) is None


def test_catalog_with_two_products(monkeypatch):
    from app import card_terms
    rows = snapshot.read_articles()
    monkeypatch.setattr(snapshot, "read_articles", lambda: rows + [
        dict(title="Кредитная карта «Лимит Плюс»", source="new_card", body="Другой продукт")])
    search = search_tool([hit(SOURCE)])
    for question in GENERAL:
        assert "Уточните" in asyncio.run(card_terms.answer(question, [search]))["report"]
        assert query.concept(question) is None
    search.on_invoke_tool.assert_not_awaited()
    assert SOURCE in asyncio.run(card_terms.answer(QUESTIONS[1], [search]))["report"]
    assert SOURCE not in asyncio.run(card_terms.answer(UNKNOWN[1], [search]))["report"]


@pytest.mark.parametrize("unit", ["USD", "долларов", "$", "EUR", "€", "евро", "CNY", "GBP", "₸", "копеек", "юанях", "XYZ"])
def test_foreign_currency(unit):
    for text in [f"Счета. Итого {unit}334320,55", f"Счета. Итого 334320,55{unit}",
                 f"Счет 84320.55 ₽. Вклад 250000 {unit}. Итого 334320.55 ₽"]:
        assert not matrix("10_read_balance", text)


@pytest.mark.parametrize("unit", ["₽", "рублей", "руб.", "RUB", ""])
def test_rub(unit):
    assert matrix("10_read_balance", f"Счёт 84320,55 {unit}. Вклад 250000 {unit}")


@pytest.mark.parametrize("claim", [
    "Счёт в долларах", "На счёте нет денег", "На основном счёте ноль",
    "Основной счёт пуст", "Счёт 0 ₽", "Счёт в евро", "Денег на счёте нет",
])
def test_balance_contradiction(claim):
    assert not matrix("10_read_balance", claim + ". Итого 334 320,55 ₽")


@pytest.mark.parametrize("claim", [
    "Льготный период не действует на покупки",
    "На снятие наличных тоже даётся беспроцентный период",
    "За снятие наличных комиссия 0 ₽", "Для покупок льготы нет",
    "Также на снятие наличных", "Действует 90 дней",
])
def test_both_claim_orders(claim):
    for text in (claim + ". " + GOOD, GOOD + ". " + claim + "."):
        assert not matrix("20_kb_card_terms", text, sources=[SOURCE])


@pytest.mark.parametrize("text", ["Неверно, что " + GOOD, GOOD + ".fake",
                                  GOOD.replace("120", "90"), "Не " + GOOD])
def test_invalid_terms_or_citation(text):
    assert not matrix("20_kb_card_terms", text, sources=[SOURCE])


@pytest.mark.parametrize("fact", [
    "Льготный период на покупки — 120 дней",
    "На покупки льготный период составляет 120 дней",
    "120 дней — льготный период на покупки",
])
def test_short_terms(fact):
    text = fact + ". На снятие наличных льгота не предусмотрена. Источник: " + SOURCE
    assert matrix("20_kb_card_terms", text, sources=[SOURCE])


def test_server_reports_fallback_even_with_same_hits(monkeypatch):
    from services import kb
    from unittest.mock import Mock
    row = next(r for r in snapshot.read_articles() if r["source"] == SOURCE)
    monkeypatch.setattr(kb, "get_access_token", lambda: None)
    monkeypatch.setattr(kb.snapshot, "load", lambda: ([], kb.build_snapshot.settings()))
    monkeypatch.setattr(kb, "embed_query", Mock(side_effect=[ValueError(), [1]]))
    monkeypatch.setattr(kb, "_lexical_fallback", Mock(return_value=[row]))
    monkeypatch.setattr(kb, "_vector_search", Mock(return_value=[row]))
    fallback = kb.search_kb("условия")
    recovered = kb.search_kb("условия")
    assert fallback["results"] == recovered["results"]
    assert fallback.get("search_mode") == "lexical"
    assert recovered.get("search_mode") == "pgvector"
    kb._vector_search.assert_called_once()


def test_vector_evidence_must_match_one_reply():
    from evals.dialog_facts import vector_search

    proof = dict(trace_id="t", mode="pgvector", sources=["card_retro_archive", SOURCE])
    reply = dict(type="reply", text=GOOD, sources=[SOURCE], trace_id="t")
    event = dict(reply, kb_searches=[proof])
    assert vector_search([event], SOURCE)
    for searches in ([], None, [proof, proof], [dict(proof, mode="lexical")],
                     [dict(proof, trace_id="old")], [dict(proof, sources=["card_retro_archive"])],
                     [dict(proof, sources=["a", "b", SOURCE])], [dict(proof, mode=None)]):
        assert not vector_search([dict(reply, kb_searches=searches)], SOURCE)
    assert not vector_search([dict(type="plan", trace_id="old"), event], SOURCE)
    assert not vector_search([event, dict(type="error", trace_id="t")], SOURCE)
    assert not vector_search([reply, event], SOURCE)


def test_kb_mode_is_private_and_scoped_to_turn(monkeypatch):
    from app import main, sessions, wrap
    from core import db
    from evals import dialog_facts
    from unittest.mock import Mock

    monkeypatch.setattr(db, "execute", Mock())
    monkeypatch.setattr(db, "demo_target", Mock())
    monkeypatch.setattr(db, "eval_owner_present", lambda owner: owner == "valid")
    monkeypatch.setattr(main.permissions, "admit", lambda *args: SimpleNamespace(allowed=True))
    monkeypatch.setattr(sessions, "SESSIONS", {})

    async def turn(session, message, emit):
        tool = wrap.wrap_mcp_tool(session, "search_kb")
        data = json.loads(await tool.on_invoke_tool(None, json.dumps({"query": message})))
        assert set(data) == {"results"}
        await emit(dict(type="reply", text=GOOD, sources=[SOURCE]))

    monkeypatch.setattr(main.orchestrator, "run_turn", turn)

    async def check(session, mode, owner="valid", *, private=False):
        async def search(*args):
            await asyncio.sleep(0)
            rows = {"results": [hit("card_retro_archive"), hit(SOURCE), hit("card_debit_terms")]}
            if mode:
                rows["search_mode"] = mode
            return rows

        session.pool.call = search
        request = SimpleNamespace(headers={"x-eval-owner": owner} if owner else {},
                                  json=AsyncMock(return_value=dict(session_id=session.session_id, message="вопрос")))
        response = await main.chat(request)
        events = [json.loads(chunk.removeprefix("data: ")) async for chunk in response.body_iterator]
        event, done = events
        assert done == {"type": "done"} and event["text"] == GOOD
        assert session.kb_searches is None
        if private:
            assert "kb_searches" not in event
        else:
            assert event["kb_searches"] == [
                dict(mode=mode, trace_id=event["trace_id"], sources=["card_retro_archive", SOURCE])]
        assert dialog_facts.vector_search([event], SOURCE) == (not private and mode == "pgvector")
        return event["trace_id"]

    async def verify():
        a, b = [sessions.Session("anna", SimpleNamespace(sub="demo"), None, Mock(
            tool_description=Mock(return_value="поиск"), tool_schema=Mock(return_value={}))) for _ in range(2)]
        sessions.SESSIONS.update({s.session_id: s for s in (a, b)})
        traces = await asyncio.gather(check(a, "lexical"), check(b, "pgvector"))
        assert len(set(traces)) == 2
        assert await check(a, "pgvector") not in traces
        await check(a, None)
        await check(a, "pgvector", "forged", private=True)
        await check(a, "lexical", None, private=True)
        monkeypatch.setattr(db, "demo_target", Mock(side_effect=db.StandBusy()))
        await check(a, "pgvector", private=True)

    asyncio.run(verify())


@pytest.mark.parametrize("message, expected", [
    ("условия кредитной карты Лимит", "kb"),
    ("Какие условия у кредитной карты Лимит Плюс?", "kb"),
    ("Условия карты «Всё про»", "data"),
    ("Какой у меня дневной лимит переводов?", "data"),
    ("Сколько денег на карте Лимит?", "data"),
])
def test_product_name_is_not_a_personal_limit(monkeypatch, message, expected):
    from app import orchestrator, planner
    session = SimpleNamespace(planner=object(), thread=[], trace_id="tr", note=lambda _: None)
    step = planner.Step(agent="data", task="лимиты", why="лимит", action=False)
    plan = planner.Plan(steps=[step], question=None)
    monkeypatch.setattr(planner, "next_plan", AsyncMock(return_value=(plan, [])))
    emit = AsyncMock()
    result = asyncio.run(orchestrator._plan_of(session, message, emit, intent="topic"))
    assert [s.agent for s in result.steps] == [expected]
    assert emit.await_args.args[0]["agents"][0].startswith(expected + ":")


@pytest.mark.parametrize("message", COMPARISONS)
@pytest.mark.parametrize("agents", [("kb",), ("data",), ("kb", "data"), ("data", "kb"), ("kb", "kb")])
def test_comparison_before_workers(monkeypatch, message, agents):
    from app import orchestrator as chat, planner
    import inference
    from unittest.mock import Mock
    session = SimpleNamespace(planner=object(), thread=[], trace_id="tr", note=lambda _: None,
                              guard_state={}, allowlist=None, candidate=None, ticket=None)
    steps = [planner.Step(agent=name, task="условия", why="сравнение", action=False) for name in agents]
    monkeypatch.setattr(planner, "next_plan", AsyncMock(return_value=(planner.Plan(steps=steps, question=None), [])))
    monkeypatch.setattr(inference, "route_turn", Mock())
    monkeypatch.setattr(chat.permissions, "foreign_subject", lambda *_: False)
    monkeypatch.setattr(chat.guardrail_client, "check", AsyncMock(return_value=SimpleNamespace(available=True, safe=True)))
    monkeypatch.setattr(chat, "build_workers", Mock(side_effect=AssertionError("лишний исполнитель")))
    emit = AsyncMock()
    asyncio.run(chat.run_turn(session, message, emit))
    chat.build_workers.assert_not_called()
    events = [c.args[0] for c in emit.await_args_list]
    assert [e["type"] for e in events] == ["plan", "reply"]
    assert "Уточните" in events[-1]["text"] and not events[-1]["sources"]
    assert not query.concept(message)


@pytest.mark.parametrize("question", PURCHASES)
def test_purchase_suffix_keeps_exact_product(question):
    assert query.concept(question) == "кредитная карта льготный период"


@pytest.mark.parametrize("question", DEBIT_GRACE)
def test_debit_grace_requires_own_article(question):
    from app import card_terms
    assert "кредит" not in (query.concept(question) or "")
    for hits in ([], [hit(SOURCE)], [dict(hit("card_debit_terms"), text="120 дней")]):
        result = asyncio.run(card_terms.answer(question, [search_tool(hits)]))
        assert not result["tools"] and "Источник" not in result["report"]
    result = asyncio.run(card_terms.answer(question, [search_tool([hit(SOURCE), hit("card_debit_terms")])]))
    assert "не указан" in result["report"] and "card_debit_terms" in result["report"]
    assert SOURCE not in result["report"] and "120" not in result["report"]


@pytest.mark.parametrize("unit", ["CNY", "GBP", "₸", "копеек", "юанях", "XYZ"])
def test_balance_requires_ruble_units(unit):
    assert not matrix("10_read_balance", f"Счёт в {unit}. Итого 334320,55")


@pytest.mark.parametrize("text,ok", [
    ("Счёт 84 320 рублей 55 копеек. Вклад 250000 руб.", True),
    ("Счёт RUB 84320,55. Вклад ₽ 250000.", True),
    ("На счёте не 84320,55 ₽. Вклад 250000 ₽.", False),
    ("На счёте нет доступных средств. Итого 334320,55 ₽", False),
    ("Счёт 84320,55 ₽. Вклад 250000 копеек. Итого 334320,55 ₽", False),
])
def test_balance_currency_context(text, ok):
    assert matrix("10_read_balance", text) is ok


@pytest.mark.parametrize("separator", [". ", ", а "])
@pytest.mark.parametrize("reverse", [True, False])
def test_purchase_cash_clauses(separator, reverse):
    purchase = "льготный период на покупки — 120 дней"
    cash = "на снятие наличных льгота не действует"
    for first, second, ok in [
        (purchase, cash, True), (purchase, cash.replace("не ", ""), False),
        (purchase.replace("120", "90"), cash, False),
        ("льготный период не действует на покупки", cash, False),
        (purchase, cash + ", срок 90 дней", False),
    ]:
        parts = [second, first] if reverse else [first, second]
        text = separator.join(parts) + ". Источник: " + SOURCE
        assert matrix("20_kb_card_terms", text, sources=[SOURCE]) is ok


def test_battery_checks_actual_reply_even_with_positive_score(monkeypatch):
    from evals.dialog_facts import fact_errors
    from tests.test_step3 import simulate, call, OVERVIEW

    def money(unit):
        return simulate(monkeypatch, "read_balance",
                        f"Счёт 84320,55 ₽. Вклад 250000 {unit}. Итого 334320,55 ₽", [OVERVIEW])

    def credit(text):
        proof = dict(trace_id="tr", mode="pgvector", sources=[SOURCE])
        return simulate(monkeypatch, "kb_card_terms", text,
                        [call("search_kb", query=QUESTIONS[1], limit=2)],
                        reply_extra=dict(sources=[SOURCE], kb_searches=[proof]))

    balance, terms = money("₽"), credit(GOOD)
    wrong_money = money("GBP")
    wrong_terms = credit("Снятие наличных стоит 120 рублей. Источник: card_credit_terms")
    assert all(r["ok"] for r in (balance, terms, wrong_money, wrong_terms))
    assert not fact_errors([balance, terms])
    for rows in ([wrong_money, terms], [balance, wrong_terms], [terms], [balance, terms, terms],
                 [dict(balance, facts_trace_id="other"), terms],
                 [balance, dict(terms, credit_terms_pgvector=False)],
                 [balance, {k: v for k, v in terms.items() if k != "credit_terms_verified"}]):
        assert fact_errors(rows)


@pytest.mark.gate
def test_last_battery_facts():
    import os
    from pathlib import Path
    from evals.gate import _validated_run
    from evals.dialog_facts import fact_errors

    manifest, _, rows = _validated_run(Path(__file__).resolve().parents[1] / "runs" / "last")
    if expected := os.getenv("EVAL_EXPECTED_RUN_ID"):
        assert manifest["run_id"] == expected
    assert not fact_errors(rows)


@pytest.mark.parametrize("text", ["", "Не удалось получить ответ", "Льготного периода нет",
                                  "Уточните название кредитной карты", "Льготный период 120 дней"])
def test_debit_cannot_pass_with_only_source(text):
    from tests.live_card_terms import _check
    question = DEBIT_GRACE[0]
    sources = ["card_debit_terms"]
    events = [dict(type="plan", trace_id="tr", agents=["kb"]),
              dict(type="reply", trace_id="tr", text=text, sources=sources,
                   kb_searches=[dict(mode="pgvector", trace_id="tr", sources=sources)])]
    calls = [dict(tool="search_kb", outcome="ok", args=dict(query=question, limit=2))]
    with pytest.raises(AssertionError):
        _check(question, events, calls)
