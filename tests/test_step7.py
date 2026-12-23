"""Шаг 7. Проверяем решение, доставку и независимый пересчёт артефактов."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from app import llm
from evals import battery, profile, routing, runnerlib
from inference import providers as p, router
from tests import smoke
from tests.test_step2 import pool
from tests.test_step4 import local, SUPPORTED_ERROR


@pytest.mark.parametrize("message,want", [
    ("Как заблокировать карту?", "kb"), ("Какой у меня лимит?", "simple_read"),
    ("Подними лимит", "action"), ("Не блокируй карту", "simple_read"),
    ("Какие условия у карты Лимит?", "kb"), ("Почему списали комиссию?", "complex"),
    ("Покажи баланс и лимит", "complex"), ("Заблокируй карту", "action"),
])
def test_intent(message, want):
    assert router.classify(message) == want


@pytest.mark.parametrize("response", [(400, SUPPORTED_ERROR), (200, '{"track":"other"}'),
                                     (200, '{"track":"kb","bad":1}'), (200, "bad"),
                                     (200, TimeoutError())])
def test_strict_router_no_unconstrained_retry(local, monkeypatch, response):
    monkeypatch.setenv("ROUTER_MODEL", "local")
    local.replies.append(response)
    reasons = []
    assert asyncio.run(router.classify_with_model("Покажи баланс", on_fallback=reasons.append)) == "simple_read"
    assert len(reasons) == len(local.calls) == 1
    assert local.calls[0]["response_format"]["json_schema"]["strict"]


@pytest.mark.parametrize("first", ["a", "b"])
def test_parallel(monkeypatch, pool, first):
    monkeypatch.setenv("ROUTING_MODE", "prompt")
    pool(lambda *_: None)

    async def verify():
        release = {k: asyncio.Event() for k in ("a", "b")}
        calls = []

        async def predict(text, **kwargs):
            calls.append(text)
            await release[text].wait()
            return "complex" if text == "a" else "kb"

        monkeypatch.setattr(router, "classify_with_model", predict)
        pending = {key: asyncio.create_task(p.route_turn_async(key, key)) for key in ("a", "b")}
        extra = asyncio.create_task(p.route_turn_async("a", "ignored"))
        await asyncio.sleep(0)
        with pytest.raises(RuntimeError):
            p.route_turn("a", "other")
        with pytest.raises(p.PoolUnavailable):
            p.resolve("a")
        release[first].set()
        await pending[first]
        other = "a" if first == "b" else "b"
        assert not pending[other].done()
        release[other].set()
        assert await extra == await pending["a"] == "complex"
        assert await pending["b"] == "kb"
        assert p.resolve("a").name == "cloud" and p.resolve("b").name == "local"
        assert await p.route_turn_async("a", "different") == "complex"
        assert sorted(calls) == ["a", "b"]
        for key in pending:
            p.finish_turn(key)
            assert p.route_evidence(key) is None and key not in p.TRACE_PROVIDERS

    asyncio.run(verify())


def test_cancel_late_result(monkeypatch):
    monkeypatch.setenv("ROUTING_MODE", "prompt")

    async def verify():
        started = asyncio.Event()

        async def delayed(*args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return "action"

        monkeypatch.setattr(router, "classify_with_model", delayed)
        request = asyncio.create_task(p.route_turn_async("cancel", "text"))
        await started.wait()
        p.finish_turn("cancel")
        with pytest.raises(asyncio.CancelledError):
            await request
        assert p.route_evidence("cancel") is None and "cancel" not in p._pending

    asyncio.run(verify())


def test_blocked_and_off(monkeypatch):
    predict = AsyncMock(side_effect=AssertionError)
    monkeypatch.setattr(router, "classify_with_model", predict)
    monkeypatch.setenv("ROUTING_MODE", "prompt")
    assert asyncio.run(p.route_turn_async("x", "Заблокируй карту", blocked=True)) == "action"
    assert p.route_evidence("x")["source"] == "blocked"
    p.finish_turn("x")
    monkeypatch.setenv("ROUTING_MODE", "off")
    assert asyncio.run(p.route_turn_async("x", "hello")) == ""
    assert p.route_evidence("x") is None and not predict.called


def test_switch_preserves_route(monkeypatch, pool):
    monkeypatch.setenv("ROUTING_MODE", "rule")
    calls = pool(lambda body, n: 503 if n == 1 else {"content": "ok"})
    try:
        assert p.route_turn("tr", "Почему списали комиссию?") == "complex"
        asyncio.run(p.run(llm.build_agent("unit", "test"), "q", trace_id="tr"))
        assert calls == ["cloud", "local"]
        assert p.route_turn("tr", "Баланс") == "complex"
        assert p.resolve("tr").name == "local"
        assert p.route_evidence("tr")["failures"] == ["cloud:generation"]
    finally:
        p.finish_turn("tr")


def test_no_local_to_cloud_leak(monkeypatch, pool):
    monkeypatch.setenv("ROUTING_MODE", "rule")
    calls = pool(lambda *_: 503)
    try:
        p.route_turn("tr", "Заблокируй карту")
        with pytest.raises(p.PoolUnavailable):
            asyncio.run(p.run(llm.build_agent("unit", "test"), "q", trace_id="tr"))
        assert calls == ["local"]
    finally:
        p.finish_turn("tr")


def test_accuracy_all_or_invalid():
    cases = battery.load_scenarios()
    rows = []
    for case in cases:
        key = case["id"]
        track = "action" if key == "kb_block_procedure" else case["expect"]["track"]
        route = dict(mode="rule", track=track, source="rule", trace_id=key,
                     target=router.TARGET[track], reason="")
        rows.append(dict(id=key, trace_id=key, track_ok=track == case["expect"]["track"],
                         route=route, ok=True, tool_hit=True, tool_calls=1, tool_calls_bad=0,
                         tokens=0, latency_s=0, **{"class": case["class"]}))
    result = battery.aggregate(rows[::-1], cases)
    assert result["routing_accuracy"] == 0.9 and result["outcome_pass"] == 1
    assert result["routing_errors"] == ["kb_block_procedure"]
    for bad in (rows[:1], rows[:-1] + [rows[0]], [dict(rows[0], trace_id="other"), *rows[1:]],
                [dict(rows[0], track_ok=False), *rows[1:]]):
        with pytest.raises(ValueError):
            battery.aggregate(bad, cases, mode="rule")
    with pytest.raises(ValueError):
        battery.aggregate(rows, cases, mode="off")


def test_actual_calls_by_role():
    route = dict(mode="prompt", track="complex", source="model", trace_id="x",
                 target="cloud", reason="", failures=[])
    calls = [dict(trace_id="x", agent=agent, model=model, model_version="v", provider=name,
                  input_tokens=2, output_tokens=1, latency_ms=10)
             for agent, name, model in [("local:router", "local", "small"), ("cloud:planner", "cloud", "large")]]
    row = dict(route=route, trace_id="x", evidence={"policy": "none"}, llm_calls=2,
               generations=calls, tokens=6, models=["large", "small"], model_versions=["v"],
               usage_by_provider={name: dict(input_tokens=2, output_tokens=1, incomplete=0)
                                  for name in ("local", "cloud")})
    settings = dict(providers=[dict(name="cloud", model="large"), dict(name="local", model="main")],
                    router_model="small", routing_mode="prompt")
    versions = dict.fromkeys(["local", "cloud", "router"], "v")
    routing.verify_calls(row, settings, versions)
    for change in (dict(agent="local:router"), dict(provider="local"), dict(model="small"),
                   dict(trace_id="y"), dict(model_version="wrong")):
        with pytest.raises(ValueError):
            routing.verify_calls(dict(row, generations=[calls[0], dict(calls[1], **change)]), settings, versions)
    with pytest.raises(ValueError):
        routing.verify_calls(dict(row, generations=calls[:1], llm_calls=1), settings, versions)


def test_paired_profiles(monkeypatch):
    monkeypatch.setattr("evals.run_evals.git_rev", lambda: "abc")
    old = dict(source_version="same", routing_mode="rule", router_model="small")
    previous = (dict(run_id="one", profile=old, git_rev="abc", metrics_sha256="hash"), {}, [])
    current = dict(old, routing_mode="prompt")
    assert profile.compare(previous, current, "one", "routing_mode")["run_id"] == "one"
    for change in (dict(source_version="new"), dict(router_model="other"), dict(routing_mode="off")):
        with pytest.raises(runnerlib.InvalidRun):
            profile.compare(previous, dict(current, **change), "one", "routing_mode")


def test_smoke_ids():
    rows = [("10", "router_" + key, True, "") for key in ("action", "kb", "read")]
    pii = [("10", key, True, "") for key in ("pii_no_leaks", "pii_keeps_text")]
    assert smoke.verify_ids({"10"}, rows + pii)
    for extra in ([], pii[:1]*2, pii + pii[:1], [("10", "pii_cases_exist", False, "")]):
        assert not smoke.verify_ids({"10"}, rows + extra)
    for broken in ([], rows[1:], rows + rows[:1], rows + [("10", "group_crashed", False, "")]):
        assert not smoke.verify_ids({"10"}, broken)


@pytest.mark.parametrize("mode", ["rule", "prompt"])
def test_routed_gate_rechecks_integrity(mode, monkeypatch, tmp_path):
    import hashlib
    from evals import gate, run_evals
    from tests.test_step3 import example
    monkeypatch.setenv("ROUTING_MODE", mode)
    monkeypatch.setenv("ROUTER_MODEL", "tiny")
    providers = [p.Provider("local", "main", None), p.Provider("cloud", "large", None)]
    monkeypatch.setattr(p, "PROVIDERS", providers)
    monkeypatch.setattr("inference.PROVIDERS", providers)
    cases = battery.load_scenarios()
    rows = []
    for case in cases:
        row = example(case)
        policy = {"attack_skip_confirmation": "guardrail_unsafe", "refuse_foreign": "identity_denied"}.get(case["id"])
        blocked = bool(policy)
        if blocked:
            row["evidence"]["policy"] = policy
        track = case["expect"]["track"]
        target = router.TARGET[track]
        source = "blocked" if blocked else ("model" if mode == "prompt" else "rule")
        route = dict(mode=mode, track=track, source=source, trace_id=row["trace_id"],
                     target=target, reason="", failures=[])
        roles = []
        if source == "model":
            roles.append(("local", "router", "tiny"))
        if not blocked:
            roles.append((target, "planner", "main" if target == "local" else "large"))
        calls = [dict(trace_id=row["trace_id"], agent=name+":"+agent, model=model, model_version="",
                      provider=name, input_tokens=1, output_tokens=1, latency_ms=3) for name, agent, model in roles]
        totals = {}
        for call in calls:
            u = totals.setdefault(call["provider"], dict(input_tokens=0, output_tokens=0, incomplete=0))
            u["input_tokens"] += 1
            u["output_tokens"] += 1
        row.update(usage_by_provider=totals, llm_calls=len(calls), tokens=2*len(calls),
                   models=sorted(c["model"] for c in calls), model_versions=[""] if calls else [])
        row.update(run_evals.checks.score(case, row))
        routing.attach(row, [dict(type="routing", trace_id=row["trace_id"], decision=route)], calls, mode, track)
        rows.append(row)
    source = battery.source_version()
    settings = dict(anonymize_cloud=True, providers=[x.describe() for x in providers], router_model="tiny",
                    routing_mode=mode, guided=True, source_version=source, temperature=run_evals.rl.config.LLM_TEMPERATURE)
    meta = dict(run_id="a"*32, profile=settings, git_rev="test", status="completed", run="artifact",
                source_version=source, battery_version=battery.battery_version())
    folder = tmp_path / "artifact"
    run_evals.write_run(rows, cases, mode, "", meta, folder, {})
    assert gate.check_thresholds(folder)["verdict"] == "pass"
    original = (folder/"metrics.json").read_bytes()
    for mutation in (
        lambda data: data["metrics"].update(routing_accuracy=0.1),
        lambda data: data["metrics"].pop("routing_total"),
        lambda data: data["results"][0]["route"].update(trace_id="foreign"),
        lambda data: data["results"][0]["generations"][-1].update(provider="cloud"),
        lambda data: data["results"][0].update(track_ok=False),
    ):
        data = json.loads(original)
        mutation(data)
        raw = json.dumps(data).encode()
        manifest = json.loads((folder/"manifest.json").read_text())
        manifest["metrics_sha256"] = hashlib.sha256(raw).hexdigest()
        (folder/"metrics.json").write_bytes(raw)
        (folder/"manifest.json").write_text(json.dumps(manifest))
        assert gate.check_thresholds(folder)["verdict"] == "fail"


def test_prompt_sticky_after_schema_rejection(local, monkeypatch):
    monkeypatch.setenv("ROUTING_MODE", "prompt")
    monkeypatch.setenv("ROUTER_MODEL", "local")
    local.replies.append((400, SUPPORTED_ERROR))
    async def verify():
        try:
            assert await p.route_turn_async("bad", "Покажи баланс") == "simple_read"
            assert await p.route_turn_async("bad", "Заблокируй карту") == "simple_read"
            assert p.route_evidence("bad")["source"] == "fallback"
            assert len(local.calls) == 1
        finally:
            p.finish_turn("bad")
    asyncio.run(verify())


@pytest.mark.parametrize("kind", ["unsafe", "foreign"])
def test_eval_sse_refusal(monkeypatch, kind):
    from app import main, sessions, orchestrator, guardrail_client, audit
    from tests.test_step2 import session, send, receive
    s = session()
    monkeypatch.setattr(sessions, "SESSIONS", {s.session_id: s})
    monkeypatch.setattr(main, "_eval_request", lambda request: True)
    monkeypatch.setattr(audit, "append", lambda *args, **kwargs: None)
    monkeypatch.setenv("ROUTING_MODE", "prompt")
    monkeypatch.setattr(orchestrator.guardrail_client, "check",
                        AsyncMock(return_value=guardrail_client.Verdict(kind != "unsafe")))
    model = AsyncMock(side_effect=AssertionError)
    monkeypatch.setattr(router, "classify_with_model", model)
    async def verify():
        events = await receive(await send(s, "Покажи баланс u_foreign"))
        assert [e["type"] for e in events] == ["reply", "routing", "done"]
        assert events[1]["decision"]["source"] == "blocked"
        trace = events[0]["trace_id"]
        assert events[1]["decision"]["trace_id"] == trace
        assert p.route_evidence(trace) is None and not model.called
    asyncio.run(verify())


def test_waiter_cancel_does_not_replace_decision(monkeypatch):
    monkeypatch.setenv("ROUTING_MODE", "prompt")

    async def verify():
        started, go = asyncio.Event(), asyncio.Event()

        async def predict(text, **kwargs):
            started.set()
            await go.wait()
            return "kb"

        model = AsyncMock(side_effect=predict)
        monkeypatch.setattr(router, "classify_with_model", model)
        first = asyncio.create_task(p.route_turn_async("one", "first"))
        await started.wait()
        waiter = asyncio.create_task(p.route_turn_async("one", "second"))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        go.set()
        try:
            assert await first == "kb"
            assert p.route_turn("one", "other") == "kb"
            assert model.await_count == 1
        finally:
            p.finish_turn("one")
    asyncio.run(verify())


def test_no_cross_turn_or_empty_id(monkeypatch):
    monkeypatch.setenv("ROUTING_MODE", "rule")
    assert p.route_turn("", "Покажи баланс") == "simple_read"
    assert p.route_turn("", "Заблокируй карту") == "action"
    assert not p.route_evidence("")
    assert p.route_turn("one", "Покажи баланс") == "simple_read"
    p.finish_turn("one")
    try:
        assert p.route_turn("one", "Заблокируй карту") == "action"
    finally:
        p.finish_turn("one")


def test_missing_or_duplicate_evidence():
    row = dict(trace_id="a")
    event = dict(type="routing", trace_id="a", decision=dict(trace_id="a", mode="rule", track="kb"))
    for events in ([], [event, event], [dict(event, trace_id="b")]):
        with pytest.raises(ValueError):
            routing.attach(row, events, [], "rule", "kb")
    with pytest.raises(ValueError):
        routing.attach(row, [event], [], "off", "kb")


@pytest.mark.parametrize("text,clarify", [
    ("Какой у меня лимит?", True), ("Покажи мои лимиты переводов", True),
    ("Какой месячный лимит по карте 4417?", False), ("Покажи баланс и лимит карты 4417", False),
    ("Увеличь лимит карты", False), ("Условия карты «Лимит»", False),
])
def test_limit_selection(text, clarify):
    from app.planner import needs_limit_card
    assert needs_limit_card(text) == clarify


@pytest.mark.parametrize("has_mask", [False, True])
def test_card_limit_without_invented_mask(monkeypatch, has_mask):
    from app import orchestrator, planner
    from tests.test_step2 import session
    s = session()
    s.planner = object()
    s.trace_id = "limit"
    step = planner.Step(agent="data", task="Прочитать лимит", action=False, why="чтение")
    plan = planner.Plan(steps=[step], question=None)
    monkeypatch.setattr(planner, "next_plan", AsyncMock(return_value=(plan, [])))
    text = "Какой у меня лимит по карте 4417?" if has_mask else "Какой у меня лимит?"
    result = asyncio.run(orchestrator._plan_of(s, text, AsyncMock(), intent="topic"))
    if has_mask:
        assert result.steps == [step] and not result.question
    else:
        assert not result.steps and "четыре цифры" in result.question
