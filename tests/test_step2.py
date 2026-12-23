"""Детерминированные проверки шага 2 без внешней сети и без сброса демо."""
import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from openai import APIStatusError

from app import llm, main, orchestrator, permissions, sessions
from core import config
from core.mcpclient import McpPool
from inference import providers as p
from kb import build_snapshot as builder, snapshot
from scripts.check_step2 import validate_turn
from services import kb


@pytest.fixture
def pool(monkeypatch):
    monkeypatch.setattr(p, "PROVIDERS", [])
    monkeypatch.setattr(p, "TRACE_PROVIDERS", {})
    # Тестовые trace_id переиспользуются. Маршрут другого пула им не принадлежит.
    for state in ("_routes", "_pending", "_availability", "_failures"):
        monkeypatch.setattr(p, state, {})
    monkeypatch.setenv("LLM_FAILOVER_COOLDOWN_SEC", "60")
    calls = []

    def setup(handler):
        def respond(request):
            body = json.loads(request.content)
            calls.append(body["model"])
            result = handler(body, len(calls))
            if isinstance(result, int):
                return p.httpx.Response(result, json={"error": {"message": "test"}})
            if isinstance(result, p.httpx.Response):
                return result
            usage = {"usage": result.pop("_usage")} if "_usage" in result else {}
            return p.httpx.Response(200, json={
                **usage,
                "id": "test", "object": "chat.completion", "created": 1, "model": body["model"],
                "choices": [{"index": 0, "finish_reason": "tool_calls" if "tool_calls" in result else "stop",
                             "message": {"role": "assistant", **result}}],
            })

        for name in ("local", "cloud"):
            client = p._client("https://mock.invalid/v1", name, "test",
                               transport=p.httpx.MockTransport(respond))
            p.PROVIDERS.append(p.Provider(name, name, client))
        return calls

    return setup


@pytest.mark.parametrize("status", [400, 401, 403])
def test_permanent_failure(pool, status):
    calls = pool(lambda *_: status)
    with pytest.raises(APIStatusError):
        asyncio.run(p.run(llm.build_agent("test", "test"), "hello", trace_id="tr"))
    assert calls == ["local"] and p.PROVIDERS[0].live()


@pytest.mark.parametrize("status", [429, 500, 503, "timeout", "network"])
def test_failover(pool, status, monkeypatch):
    def handler(body, n):
        if n == 1:
            if status == "timeout":
                raise p.httpx.ReadTimeout("test")
            if status == "network":
                raise p.httpx.ConnectError("test")
            return status
        return {"content": "ok"}

    calls = pool(handler)
    result, provider = asyncio.run(p.run(llm.build_agent("test", "test"), "hello", trace_id="tr"))
    assert result.final_output == "ok" and provider.name == "cloud"
    assert calls == ["local", "cloud"]
    assert p.resolve("another") == provider
    monkeypatch.setattr(p, "time", NS(monotonic=lambda: p.PROVIDERS[0].cooldown_until + 1))
    assert p.resolve("new").name == "local" and p.resolve("tr") == provider
    assert "" not in p.TRACE_PROVIDERS


def test_all_down(pool):
    calls = pool(lambda *_: 503)
    with pytest.raises(p.PoolUnavailable):
        asyncio.run(p.run(llm.build_agent("test", "test"), "hello", trace_id="tr"))
    with pytest.raises(p.PoolUnavailable):
        p.resolve("new")
    assert calls == ["local", "cloud"]


def test_wrong_model(pool):
    def wrong(body, n):
        body["model"] = "other"
        return {"content": "ok"}
    calls = pool(wrong)
    with pytest.raises(p.InvalidModelResponse):
        asyncio.run(p.run(llm.build_agent("test", "test"), "hello", trace_id="tr"))
    assert calls == ["local"]


def test_setup(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER_ORDER", "empty,local,local")
    monkeypatch.setenv("LLM_LOCAL_BASE_URL", "http://localhost:1234/v1")
    monkeypatch.setenv("LLM_LOCAL_MODEL", "q")
    monkeypatch.setattr(p, "_client", Mock())
    imported = []
    monkeypatch.setattr(p, "PROVIDERS", imported)
    monkeypatch.setattr(p, "TRACE_PROVIDERS", {"old": "cloud"})
    assert p.setup_pool() is imported
    assert [v.describe() for v in p.setup_pool()] == [{"name": "local", "model": "q"}]
    assert p.enabled() and not p.TRACE_PROVIDERS
    monkeypatch.setenv("LLM_PROVIDER_ORDER", "empty")
    with pytest.raises(SystemExit):
        p.setup_pool()
    monkeypatch.setenv("LLM_EMPTY_MODEL", "missing-url")
    with pytest.raises(SystemExit):
        p.setup_pool()


def test_embedding_validation():
    good = {"index": 0, "embedding": [1.0] * 768}
    def decode(items, model=builder.EMBED_MODEL):
        return builder.decode({"model": model, "data": items}, 1)
    assert decode([good]) == [good["embedding"]]
    with pytest.raises(ValueError):
        decode([good], "wrong")
    for vector in ([0] * 768, [1] * 767, [float("nan")] * 768, [float("inf")] * 768):
        with pytest.raises(ValueError):
            decode([dict(good, embedding=vector)])
    for items in ([], [good, good], [good, dict(good, index=2)]):
        with pytest.raises(ValueError):
            builder.decode({"model": builder.EMBED_MODEL, "data": items}, 2)
    assert builder.decode({"model": builder.EMBED_MODEL, "data": [
        {"index": 1, "embedding": [2] * 768}, good]}, 2)[0] == good["embedding"]


def test_snapshot_atomic(tmp_path, monkeypatch):
    monkeypatch.delenv("EMBED_SNAPSHOT", raising=False)
    articles, original = snapshot.load()
    assert original["model"] == snapshot.GEMMA
    dest = tmp_path / "test.json"
    monkeypatch.setenv("EMBED_SNAPSHOT", str(dest))
    settings = snapshot.profile(snapshot.NOMIC, *snapshot.PREFIXES[snapshot.NOMIC])
    rows = [dict(a, vector=[1] * 768) for a in articles]
    snapshot.publish(rows, settings)
    before = dest.read_bytes()
    with pytest.raises(ValueError):
        snapshot.publish(rows[:-1], settings)
    assert before == dest.read_bytes() and snapshot.load()[0] == rows
    data = json.loads(before)
    data["articles"][0]["vector"][0] += 1
    dest.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        snapshot.load()


@pytest.mark.parametrize("failure", ["400", "timeout", "model", "file", "database"])
def test_search_recovery(monkeypatch, failure):
    meta = builder.settings()
    monkeypatch.setattr(snapshot, "load", lambda: ([], meta))
    embed = Mock(return_value=[[1] * 768])
    search = Mock(return_value=["vector"])
    fallback = Mock(return_value=[1, 2, 3])
    monkeypatch.setattr(builder, "embed", embed)
    monkeypatch.setattr(kb, "_vector_search", search)
    monkeypatch.setattr(kb, "_lexical_fallback", fallback)
    if failure == "400":
        embed.side_effect = kb.httpx.HTTPStatusError("400", request=Mock(), response=NS(status_code=400))
    elif failure == "timeout":
        embed.side_effect = kb.httpx.ReadTimeout("test")
    elif failure == "model":
        embed.side_effect = ValueError()
    elif failure == "file":
        meta["model"] = "other"
    else:
        search.return_value = None
    assert kb._search("тест", 2) == [1, 2]
    assert embed.call_count == int(failure != "file")
    assert search.call_count == int(failure == "database")
    meta.update(builder.settings())
    embed.side_effect = None
    search.return_value = ["vector"]
    fallback.side_effect = AssertionError("Скрытый резерв")
    assert kb._search("тест", 2) == ["vector"]
    embed.assert_called_with([builder.QUERY_PREFIX + "тест"], timeout=5)


@pytest.mark.parametrize("tool", ["execute_action", "create_ticket"])
def test_lost_write_response(tool):
    pool = McpPool(Mock(), resource_keys=("actions",))
    pool._call_once = AsyncMock(side_effect=TimeoutError)
    pool._recover_and_retry = AsyncMock()
    with pytest.raises(TimeoutError):
        asyncio.run(pool.call("actions", tool, {}))
    pool._call_once.assert_awaited_once()
    pool._recover_and_retry.assert_not_awaited()


def session():
    return sessions.Session("anna", config.USERS["anna"], Mock(), Mock(),
                            allowlist=permissions.Allowlist("u_test", "client"))


async def send(s, msg):
    req = NS(json=AsyncMock(return_value={"session_id": s.session_id, "message": msg}))
    return await main.chat(req)


async def receive(response):
    return [json.loads(e[6:]) async for e in response.body_iterator]


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("shared", [True, False])
def test_interleaved_turns(monkeypatch, reverse, shared):
    a = session()
    b = a if shared else session()
    monkeypatch.setattr(sessions, "SESSIONS", {s.session_id: s for s in (a, b)})

    async def scenario():
        ids = {}
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold(s, message, emit):
            ids[message] = s.trace_id
            await emit({"type": "plan"})
            if message == first:
                entered.set()
                await release.wait()
            assert s.trace_id == ids[message]
            await emit({"type": "reply", "text": message})

        monkeypatch.setattr(orchestrator, "run_turn", hold)
        first, second = ("a", "b") if not reverse else ("b", "a")
        one = await send(a, first)
        await entered.wait()
        two = await send(b, second)
        await asyncio.sleep(0)
        if shared:
            assert second not in ids
            release.set()
        later = await receive(two)
        release.set()
        earlier = await receive(one)
        assert ids[first] != ids[second]
        for msg, events in ((first, earlier), (second, later)):
            assert [e["type"] for e in events] == ["plan", "reply", "done"]
            assert all(e["trace_id"] == ids[msg] for e in events[:-1])
    asyncio.run(asyncio.wait_for(scenario(), 2))


def test_cancel_unlocks_turn(monkeypatch):
    s = session()
    monkeypatch.setattr(p, "TRACE_PROVIDERS", {})
    async def scenario():
        async def pause():
            async with s.turn() as trace:
                p.TRACE_PROVIDERS[trace] = "local"
                await asyncio.Event().wait()
        t = asyncio.create_task(pause())
        await asyncio.sleep(0)
        previous = s.trace_id
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        async with s.turn() as new:
            assert new != previous and previous not in p.TRACE_PROVIDERS
    asyncio.run(asyncio.wait_for(scenario(), 2))


def test_false_positive(monkeypatch):
    monkeypatch.setenv("LLM_LOCAL_MODEL", "q")
    calls = [dict(trace_id="t", model_version="", model="q", provider="local")]
    reply = dict(type="reply", trace_id="t", text="Здравствуйте")
    done = dict(type="done")
    validate_turn([reply, done], calls, [])
    with pytest.raises(AssertionError):
        validate_turn([reply, done, done], calls, [])
    for event, rows in [(dict(type="error", trace_id="t"), calls), (dict(reply, text=""), calls),
                        (reply, []), (dict(reply, trace_id="other"), calls)]:
        with pytest.raises(AssertionError):
            validate_turn([event, done], rows, [])


def test_fee_evidence():
    from app.fees import service_fee

    txn = {"ts": "2026-09-01", "description": "обслуживание карты «Пример» за сентябрь",
           "amount": 199, "status": "completed"}
    rule = {"code": "card_fee_monthly", "product": "Карта «Пример»",
            "amount_rub": 199, "description": "бесплатно при покупках от 30 000 ₽"}
    find = AsyncMock(return_value=json.dumps({"transactions": [txn]}))
    rules = AsyncMock(return_value=json.dumps({"rules": [rule]}))
    tools = [NS(name="find_transactions", on_invoke_tool=find),
             NS(name="list_commission_rules", on_invoke_tool=rules)]
    runs = [{"agent": "ops", "tools": [{"tool": "find_transactions", "args": {
        "merchant": "Обслуживание", "period": "2026-09"}, "result": {"transactions": []}}]}]
    message = "Почему списали 199 за обслуживание?"
    reply = asyncio.run(service_fee(message, runs, tools))
    assert "199 ₽" in reply and "2026-09-01" in reply and rule["description"] in reply
    assert json.loads(find.await_args.args[1]) == {"period": "2026-09", "amount_min": 199,
        "amount_max": 199, "direction": "out", "category": "Комиссии"}
    find.return_value = json.dumps({"transactions": [txn, txn]})
    assert "Уточните" in asyncio.run(service_fee(message, runs, tools))
    assert rules.await_count == 1
    assert asyncio.run(service_fee("Какой баланс?", runs, tools)) is None


@pytest.mark.parametrize("exc", [p.PoolUnavailable(), RuntimeError("internal detail")])
def test_failure_never_creates_ticket(monkeypatch, exc):
    s = session()
    s.pool.call = AsyncMock()
    monkeypatch.setattr(sessions, "SESSIONS", {s.session_id: s})
    monkeypatch.setattr(orchestrator.guardrail_client, "check",
                        AsyncMock(return_value=NS(available=True, safe=True)))
    monkeypatch.setattr(orchestrator.cards, "active", lambda _: None)
    monkeypatch.setattr(orchestrator, "_plan_of", AsyncMock(side_effect=exc))

    async def scenario():
        return await receive(await send(s, "привет"))

    events = asyncio.run(scenario())
    assert [e["type"] for e in events] == ["error", "done"]
    assert events[0]["trace_id"] and "internal detail" not in str(events)
    assert ("модели" in events[0]["detail"]) == isinstance(exc, p.PoolUnavailable)
    s.pool.call.assert_not_awaited()

def test_explicit_foreign_id():
    client = permissions.Allowlist("u_self", "client")
    assert permissions.foreign_subject(client, "Покажи историю U_other")
    assert permissions.foreign_subject(client, "u_self и u_123")
    assert not permissions.foreign_subject(client, "Баланс u_self")
    assert not permissions.foreign_subject(client, "Мои карты")
    op = permissions.Allowlist("u_op", "operator", read_ops=["get_client_overview"])
    assert not permissions.foreign_subject(op, "Покажи обзор u_self")


@pytest.mark.parametrize("text,answer", [
    ("Да!", "yes"), ("  подтверждаю ", "yes"), ("Да?", "uncertain"),
    ("Нет, не подтверждаю", "no"), ("не подтверждаю", "no"),
    ("да, но нет", "uncertain"), ("Подтверждаю, но не эту карту", "uncertain"),
    ("не подтверждай пока", "uncertain"), ("да, но сначала покажи баланс", "uncertain"),
    ("Когда будет выписка?", "topic"), ("покажи данные", "topic"), ("оператор", "operator"),
    ("Почему нет начисления процентов по вкладу?", "topic"),
    ("Почему нет операций за сентябрь?", "topic"), ("Да, покажи баланс", "topic"),
    ("Можно ли отменить перевод?", "topic"), ("Да, но не эту карту", "uncertain"),
])
def test_decision_words(text, answer):
    assert orchestrator.cards.classify_answer(text) == answer


@pytest.mark.parametrize("last", ["cloud", "down", "bad_usage", "bad_first"])
def test_split_usage(pool, monkeypatch, last, caplog):
    from agents import function_tool
    from core import db

    reads = []
    @function_tool
    async def balance() -> str:
        reads.append(1)
        return "100"

    def handler(body, n):
        if n == 2 or (n == 3 and last == "down"):
            return 503
        data = {"_usage": {"prompt_tokens": 30 if n == 1 else 80, "completion_tokens": 5,
                           "total_tokens": 35 if n == 1 else 85}}
        if (n == 1 and last == "bad_first") or (n == 3 and last == "bad_usage"):
            data["_usage"] = "bad"
        if n == 1:
            data["tool_calls"] = [{"type":"function", "id":"call1",
                                   "function":{"name":"balance","arguments":"{}"}}]
        else:
            data["content"] = "OK"
        return data

    calls = pool(handler)
    rows = []
    monkeypatch.setattr(db, "execute", lambda sql, values: rows.append(values))
    caplog.set_level("INFO", logger=p.__name__)
    run = llm.run_logged(llm.build_agent("probe", "test", tools=[balance]), "test", trace_id="tr_usage")
    if last == "down":
        with pytest.raises(p.PoolUnavailable):
            asyncio.run(run)
    else:
        assert asyncio.run(run).final_output == "OK"
    assert calls == ["local", "local", "cloud"] and reads == [1]
    ids = [r.args[1] for r in caplog.records if r.name == p.__name__ and r.msg.startswith("trace=")]
    assert len(ids) == 3 and ids[0] != ids[1] == ids[2]
    expected = [("tr_usage", "local", 30, 5)]
    if last == "bad_first":
        expected = [("tr_usage", "local", None, None)]
    if last != "down":
        counts = (None, None) if last == "bad_usage" else (80, 5)
        expected.append(("tr_usage", "cloud", *counts))
    assert [(r[0],r[3],r[5],r[6]) for r in rows] == expected


@pytest.mark.parametrize("raw,expected", [
    (None, (None, None)), ({"prompt_tokens": 0, "completion_tokens": 0}, (0, 0)),
    ({"prompt_tokens": 7}, (7, None)), ({"prompt_tokens": -2, "completion_tokens": True}, (None, None)),
])
def test_meter_missing_counts(raw, expected):
    assert p._counts(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    (None, (None, None)), ("bad", (None, None)), ([1], (None, None)),
    (5, (None, None)), ({}, (None, None)),
    ({"prompt_tokens": 0, "completion_tokens": 0}, (0, 0)),
    ({"prompt_tokens": 9}, (9, None)), ({"completion_tokens": 2}, (None, 2)),
    *[({"prompt_tokens": bad, "completion_tokens": 2}, (None, 2))
      for bad in (-1, 0.1, "7", True, 2**31)],
    *[({"prompt_tokens": 9, "completion_tokens": bad}, (9, None))
      for bad in (-1, 0.1, "7", False, 2**31)],
    *[({"prompt_tokens": 9, "completion_tokens": 2, key: bad}, (9, 2)) for key, bad in (
        ("total_tokens", "bad"), ("prompt_tokens_details", "bad"),
        ("completion_tokens_details", [1]), ("prompt_tokens_details", {"cached_tokens": "bad"}),
        ("completion_tokens_details", {"reasoning_tokens": {}}))],
])
def test_wire_usage(pool, monkeypatch, raw, expected):
    from core import db
    calls = pool(lambda *_: {"content": "OK", "_usage": raw})
    rows = []
    monkeypatch.setattr(db, "execute", lambda sql, values: rows.append(values[5:7]))
    result = asyncio.run(llm.run_logged(llm.build_agent("probe", "test"), "test", trace_id="tr_wire"))
    assert result.final_output == "OK" and rows == [expected] and calls == ["local"]


@pytest.mark.parametrize("body", [b'{', b'{"model":"local","choices":[],"usage":"bad"}'])
def test_usage_does_not_hide_invalid_completion(pool, body):
    calls = pool(lambda *_: p.httpx.Response(200, content=body))
    with pytest.raises(p.InvalidModelResponse):
        asyncio.run(p.run(llm.build_agent("probe", "test"), "test", trace_id="tr_bad"))
    assert calls == ["local"]


@pytest.mark.parametrize("payload", [b'{', b'[]', b'{}', b'{"verdict":"other"}'])
def test_guard_bad_reply(monkeypatch, payload):
    from app import guardrail_client as guard
    response = guard.httpx.Response(200, content=payload, request=guard.httpx.Request("POST", "http://local"))
    monkeypatch.setattr(guard.httpx.AsyncClient, "post", AsyncMock(return_value=response))
    assert not asyncio.run(guard.check("тест")).available


@pytest.mark.parametrize("n", [4, 5])
def test_search_miss_fails(n):
    from scripts.check_step2 import QUESTIONS, validate_hits
    order = [str(i) for i in range(12)]
    with pytest.raises(AssertionError):
        validate_hits(order[:2], order, QUESTIONS[n][1])


def test_meter_error_no_replay(pool, monkeypatch):
    from core import db
    calls = pool(lambda *_: {"content": "ok"})
    monkeypatch.setattr(db, "execute", Mock(side_effect=RuntimeError("usage")))
    with pytest.raises(RuntimeError, match="usage"):
        asyncio.run(llm.run_logged(llm.build_agent("probe", "test"), "hello", trace_id="tr_db"))
    assert calls == ["local"]


@pytest.mark.parametrize("close_first", [True, False])
def test_scenario_delivery_order(monkeypatch, tmp_path, close_first):
    from scripts import run_scenarios as runner
    card_a = {"type": "card", "pending_id": "A"}
    card_b = {"type": "card", "pending_id": "B"}
    close_a = {"type": "reply", "resolved_pending_id": "A"}
    delivery = [close_a, card_b] if close_first else [card_b, close_a]
    turns = [[card_a], delivery, [close_a], [{"type": "reply", "text": "OK"}]]
    turn = AsyncMock(side_effect=[
        [dict(event, trace_id=f"turn-{i}") for event in events]
        for i, events in enumerate(turns)
    ])
    monkeypatch.setattr(runner, "chat_turn", turn)
    monkeypatch.setattr(runner, "check_expectations", AsyncMock(return_value=(True, "")))
    monkeypatch.setattr(runner, "RESULTS", [])
    path = tmp_path / "order.yaml"
    path.write_text(json.dumps({"user": "anna", "turns": [{"say": "тест"}] * 4}))
    client = NS(post=AsyncMock(return_value=p.httpx.Response(
        200, json={"session_id": "s"}, request=p.httpx.Request("POST", "http://test"))))
    asyncio.run(runner.run_scenario(client, path))
    assert [c.kwargs["pending_id"] for c in turn.await_args_list] == [None, "A", "B", "B"]


@pytest.mark.parametrize("text,intent", [
    ("Нет ли комиссии за перевод?", "topic"), ("Да, какие у меня карты?", "topic"),
    ("Какой график работы у оператора?", "topic"), ("Можно ли отменить перевод без оператора?", "topic"),
    ("Не хочу оператора, покажи баланс", "topic"), ("Не зови оператора", "no_handoff"),
    ("Как заблокировать карту?", "topic"), ("Да, покажите баланс", "topic"),
    ("Заблокируй карту 4417", "action"), ("Поставь месячный лимит 200000 на 4417", "action"),
    ("Можно позвать оператора?", "operator"), ("Соедините, пожалуйста, с оператором", "operator"),
    ("Нет, позовите оператора", "operator"), ("Да, позови оператора", "operator"),
    ("Привет, заблокируй карту 4417", "action"), ("Здравствуйте, можно позвать оператора?", "operator"),
    ("А как связаться с оператором?", "topic"), ("Не надо звать оператора", "no_handoff"),
    ("Можно ли обойтись без оператора?", "topic"), ("Не подключайте оператора!", "no_handoff"),
    ("Оформи обращение в поддержку", "operator"), ("Позови оператора, но пока не надо", "uncertain"),
])
def test_intent(text, intent):
    assert orchestrator.cards.classify_answer(text) == intent


@pytest.mark.parametrize("text", [
    "Нет подходящей карточки. Запросите операцию заново.", "Все модели временно недоступны.",
    "Здравствуйте! Подтвердите действие.", "Здравствуйте! Провайдер недоступен.",
    "Здравствуйте, тикет создан.", "Перевод выполнен.", "Уточните решение.",
])
def test_reject_wrong_greeting(monkeypatch, text):
    monkeypatch.setenv("LLM_LOCAL_MODEL", "q")
    calls = [dict(trace_id="t", model_version="", model="q", provider="local")]
    with pytest.raises(AssertionError):
        validate_turn([dict(type="reply", trace_id="t", text=text), dict(type="done")], calls, [])


def test_greeting_effects(monkeypatch):
    monkeypatch.setenv("LLM_LOCAL_MODEL", "q")
    calls = [dict(trace_id="t", model_version="", model="q", provider="local")]
    events = [dict(type="reply", trace_id="t", text="Чем могу помочь?"), dict(type="done")]
    validate_turn(events, calls, [])
    for extra in (dict(type="card", trace_id="t"), dict(type="plan", trace_id="t", agents=["actions: test"])):
        with pytest.raises(AssertionError):
            validate_turn([extra, *events], calls, [])
    with pytest.raises(AssertionError):
        validate_turn(events, calls, ["create_ticket"])
    with pytest.raises(AssertionError):
        validate_turn([dict(events[0], resolved_pending_id="A"), events[1]], calls, [])
