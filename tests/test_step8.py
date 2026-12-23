"""Негативные проверки PII на синтетических данных. Реальная сеть не используется."""
import asyncio
import json
import logging

import pytest

from app import llm
from evals import pii_check as pii
from inference import anonymizer as a, providers as p
from services import store
from scripts import release
from tests import smoke
from tests.test_step6 import repo


@pytest.fixture(autouse=True)
def demo(monkeypatch):
    monkeypatch.setattr(store, "clients_all_names", lambda: ["Борис", "Анна"])
    monkeypatch.delenv("ANONYMIZE_CLOUD", raising=False)
    monkeypatch.delenv("ANONYMIZE_LOG", raising=False)
    monkeypatch.setenv("ROUTING_MODE", "rule")


def test_battery():
    result = pii.verified(live=True)
    assert result["total"] == result["recall"] == result["precision"] == 15
    for case in json.loads(pii.CASES_FILE.read_bytes())["cases"]:
        masked = a.mask_text(case["text"])
        assert masked == pii.EXPECTED[case["id"]] == a.mask_text(masked)


def reject(monkeypatch, capsys):
    monkeypatch.setattr(smoke, "RESULTS", [])
    assert pii.main() == 1
    asyncio.run(smoke.group_10_small_models())
    assert any(not item[2] for item in smoke.RESULTS)
    out = capsys.readouterr().out
    assert "example.invalid" not in out and "Соколова" not in out and "7000000" not in out


@pytest.mark.parametrize("bad", [
    lambda text: text.replace("[PHONE]", "+70000000003"),
    lambda text: text.replace("[NAME]", "Соколова [NAME] пЕтРоВнА"),
    lambda text: text.replace("не блокируй", "блокируй"),
    lambda text: text.replace("•4417", ""),
    lambda text: text.replace("[ACCOUNT]", "[CARD]0001"),
    lambda text: text.replace("[EMAIL] и снова [EMAIL]", "[EMAIL] и снова a@example.invalid"),
    lambda text: "",
])
def test_broken_masker(bad, monkeypatch, capsys):
    monkeypatch.setattr(pii, "mask_text", lambda *args, **kw: bad(a.mask_text(*args, **kw)))
    reject(monkeypatch, capsys)


@pytest.mark.parametrize("mutate", [
    lambda c: c.clear(), lambda c: c.pop(), lambda c: c[0].update(must_mask=[], must_keep=[]),
    lambda c: c[0].update(must_mask=[""]), lambda c: c[0].update(id=c[1]["id"]),
    lambda c: c[0].update(must_mask=["absent"]), lambda c: c[0].pop("must_mask"),
    lambda c: c[0].update(must_keep=c[0]["must_mask"]), lambda c: c[0].update(text=None),
])
def test_broken_cases(mutate, tmp_path, monkeypatch, capsys):
    data = json.loads(pii.CASES_FILE.read_bytes())
    mutate(data["cases"])
    path = tmp_path / "cases.json"
    path.write_text(json.dumps(data))
    monkeypatch.setattr(pii, "CASES_FILE", path)
    reject(monkeypatch, capsys)


@pytest.fixture
def wire(monkeypatch):
    calls = []
    native = p._client

    def send(request):
        body = json.loads(request.content)
        calls.append(body)
        if body["model"] == "local":
            return p.httpx.Response(503, json={"error": {"message": "offline"}})
        return p.httpx.Response(200, json={
            "id": "test", "object": "chat.completion", "created": 1, "model": "cloud",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 2, "total_tokens": 13},
        })

    def client(*args):
        return native(*args, transport=p.httpx.MockTransport(send))

    monkeypatch.setattr(p, "_client", client)
    for name in ("local", "cloud"):
        for field, value in (("MODEL", name), ("API_KEY", "dummy"), ("BASE_URL", "https://mock.invalid/v1")):
            monkeypatch.setenv(f"LLM_{name.upper()}_{field}", value)
    monkeypatch.setenv("LLM_PROVIDER_ORDER", "local,cloud")
    monkeypatch.setattr(p, "PROVIDERS", [])
    monkeypatch.setattr(p, "TRACE_PROVIDERS", {})
    yield calls
    for provider in p.PROVIDERS:
        asyncio.run(provider.client.close())


@pytest.mark.parametrize("fallback", [False, True])
def test_sdk_route(wire, monkeypatch, caplog, fallback):
    monkeypatch.setenv("ANONYMIZE_LOG", "1")
    caplog.set_level(logging.DEBUG if fallback else logging.WARNING)
    if fallback:
        monkeypatch.setenv("ROUTING_MODE", "off")
    local, cloud = p.setup_pool()
    assert isinstance(cloud.client, a.MaskedAsyncOpenAI)
    assert not isinstance(local.client, a.MaskedAsyncOpenAI)
    trace = "tr_masking"
    p.route_turn(trace, "Баланс" if fallback else "Покажи баланс и лимит")
    observed = []
    try:
        answer, chosen = asyncio.run(p.run(llm.build_agent("demo", "Борис"), "Анна, x@example.invalid •4417",
                                            trace_id=trace, on_generation=lambda *v: observed.append(v)))
        assert chosen is cloud and answer.final_output == "ok"
        assert len(observed) == 1 and observed[0][1] == (11, 2)
        assert [x["model"] for x in wire] == (["local", "cloud"] if fallback else ["cloud"])
        if fallback:
            assert "x@example.invalid" in str(wire[0])
        assert "[EMAIL] •4417" in str(wire[-1]) and "[NAME]" in str(wire[-1])
        assert trace in caplog.text and "[EMAIL]" in caplog.text
        for secret in ("x@example.invalid", "Анна", "Борис", "Bearer dummy"):
            assert secret not in str(wire[-1]) and secret not in caplog.text
    finally:
        p.finish_turn(trace)


def test_tool_roundtrip(wire, caplog):
    caplog.set_level(logging.DEBUG)
    _, cloud = p.setup_pool()
    args = {"name": "Соколова Анна Петровна", "mask": "4417", "amount": 135000}
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "a@example.invalid"}]},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "callA", "type": "function", "function": {"name": "demo", "arguments": json.dumps(args)}}]},
        {"role": "tool", "tool_call_id": "callA", "content": json.dumps(
            {"result": [{"phone": "+7 (000) 000-00-03", "account": "40817000000000000001"}]})},
    ]
    before = json.dumps(messages)
    send = cloud.client.chat.completions.create
    asyncio.run(send(model="cloud", messages=messages[:1]))
    asyncio.run(send(model="cloud", messages=messages))
    assert json.dumps(messages) == before and len(wire) == 2
    assert all(c["messages"][0]["content"][0]["text"] == "[EMAIL]" for c in wire)
    _, assistant, tool = wire[1]["messages"]
    call, = assistant["tool_calls"]
    assert call["id"] == tool["tool_call_id"] == "callA"
    assert json.loads(call["function"]["arguments"]) == dict(args, name="[NAME]")
    assert json.loads(tool["content"]) == {"result": [{"phone": "[PHONE]", "account": "[ACCOUNT]"}]}
    assert "masked=" not in caplog.text and "a@example.invalid" not in caplog.text


@pytest.mark.parametrize("bad", [
    {"messages": [{"role": "user", "content": [{"type": "image_url"}]}]},
    {"messages": [{"role": "tool", "content": '{"phone":70000000001}'}]},
    {"messages": [{"role": "tool", "content": '{"x":'}]},
    {"extra_body": {"messages": [{"role": "user", "content": "Анна"}]}},
    {"extra_query": {"mail": "x@example.invalid"}},
    {"metadata": {"name": "Анна"}}, {"extra_headers": {"X-User": "Анна"}},
])
def test_stop_before_send(wire, bad):
    _, cloud = p.setup_pool()
    kw = dict(model="cloud", messages=[{"role": "user", "content": "safe"}])
    kw.update(bad)
    with pytest.raises(a.MaskingError):
        asyncio.run(cloud.client.chat.completions.create(**kw))
    assert not wire


@pytest.mark.parametrize("names", [[], [" "], None, ["Борис", None]])
def test_fail_closed_after_first_call(wire, monkeypatch, names):
    local, cloud = p.setup_pool()
    async def run():
        kw = dict(model="cloud", messages=[{"role": "user", "content": "Анна"}])
        await cloud.client.chat.completions.create(**kw)
        def unavailable():
            if names is None:
                raise RuntimeError("Анна")
            return names
        monkeypatch.setattr(store, "clients_all_names", unavailable)
        with pytest.raises(a.MaskingError):
            await cloud.client.chat.completions.create(**kw)
        from openai import APIStatusError
        with pytest.raises(APIStatusError):
            await local.client.chat.completions.create(**dict(kw, model="local"))
    asyncio.run(run())
    assert len(wire) == 2 and wire[1]["model"] == "local" and "Анна" in str(wire[1])


def test_explicit_opt_out(wire, monkeypatch):
    monkeypatch.setenv("ANONYMIZE_CLOUD", "0")
    _, cloud = p.setup_pool()
    assert not isinstance(cloud.client, a.MaskedAsyncOpenAI)


@pytest.mark.parametrize("problem", ["notes", "duplicate", "disabled", "removed", "hash", "dictionary", "scores"])
def test_release_denied(repo, problem, monkeypatch):
    args = repo()
    path = release.RUNS_LAST / "manifest.json"
    m = json.loads(path.read_bytes())
    if problem == "notes":
        args.notes = args.notes.replace("15/15", "14/15")
    elif problem == "duplicate":
        args.notes += " pii_precision=15/15"
    elif problem == "disabled":
        monkeypatch.setenv("ANONYMIZE_CLOUD", "0")
    elif problem == "dictionary":
        monkeypatch.setattr(store, "clients_all_names", lambda: ["Анна"])
    else:
        if problem == "removed":
            m["inference"].pop("pii")
        else:
            field = "cases_sha256" if problem == "hash" else "precision"
            m["inference"]["pii"][field] = "changed" if problem == "hash" else 14
            import hashlib
            metrics = path.with_name("metrics.json")
            data = json.loads(metrics.read_bytes())
            data["pii"] = m["inference"]["pii"]
            metrics.write_text(json.dumps(data))
            m["metrics_sha256"] = hashlib.sha256(metrics.read_bytes()).hexdigest()
        path.write_text(json.dumps(m))
    old = release.VERSIONS_FILE.read_bytes()
    with pytest.raises(ValueError):
        release.publish(args)
    assert old == release.VERSIONS_FILE.read_bytes() and not release.git("tag", "--list")


def test_amount_and_mask_are_not_phone():
    for text in ("У меня 135000 4417", "На 10.02.2026 осталось 135 000 ₽", "Карта Лимит •4417"):
        assert a.mask_text(text) == text


def test_nested_json_and_split():
    embedded = json.dumps({"inner": json.dumps({"name": "Анна"})})
    result, = a.mask_messages([{"role": "tool", "content": embedded}])
    assert json.loads(json.loads(result["content"])["inner"]) == {"name": "[NAME]"}
    with pytest.raises(a.MaskingError):
        a.mask_messages([{"role": "user", "content": [{"type": "text", "text": "a@"},
                                                       {"type": "text", "text": "example.invalid"}]}])


def test_wire_rejects_sensitive_tool_schema(wire):
    _, cloud = p.setup_pool()
    bad = [{"type": "function", "function": {"name": "lookup", "description": "a@example.invalid"}}]
    with pytest.raises(a.MaskingError):
        asyncio.run(cloud.client.chat.completions.create(
            model="cloud", messages=[{"role": "user", "content": "safe"}], tools=bad))
    assert wire == []
