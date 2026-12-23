"""Шаг 4. Регресс по наблюдаемым эффектам без живого стенда."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import planner, orchestrator
from core import usage
from evals import profile
from tests.test_step2 import pool
from tests.test_step3 import artifact

from evals import runnerlib as rl
from inference import guided
from scripts import run_scenarios as dialogs
from tests import smoke


def test_stub_cannot_pass(monkeypatch):
    monkeypatch.setattr(smoke, "RESULTS", [])
    monkeypatch.setattr(guided, "_loads", lambda text: json.loads(text.strip("`").removeprefix("json")))
    monkeypatch.setattr(guided, "_client_config", lambda: ("", "", "vllm"))
    monkeypatch.setattr(guided, "guided_chat", AsyncMock(side_effect=NotImplementedError))
    with pytest.raises(NotImplementedError):
        asyncio.run(smoke.group_8_guided())


@pytest.mark.parametrize("status,events", [
    (503, []), (200, []), (200, ["done"]), (200, ["reply"]),
    (200, ["reply", "done", "done"]), (200, ["error", "reply", "done"]),
    (200, ["plan", "reply", "done"]),
])
def test_bad_stream(status, events):
    def handle(request):
        body = "".join("data: " + json.dumps(dict(type=t, trace_id=t, text="ok")) + "\n\n"
                       for t in events)
        return rl.httpx.Response(status, content=body)

    async def verify():
        async with rl.httpx.AsyncClient(transport=rl.httpx.MockTransport(handle)) as c:
            await dialogs.chat_turn(c, "demo", "тест")
    with pytest.raises((rl.InvalidRun, rl.httpx.HTTPStatusError)):
        asyncio.run(verify())


def test_inventory():
    rows = [("8", name, True, "") for name in (
        "loads_fenced_json", "loads_rejects_garbage", "guided_stack_detect", "guided_dead_endpoint")]
    assert smoke.verify_ids({"8"}, rows)
    for wrong in [rows[:-1], rows + rows[:1], rows[:-1] + rows[:1],
                  rows[:-1] + [("8", "group_crashed", False, "")]]:
        assert not smoke.verify_ids({"8"}, wrong)


TRACK = {"type": "object", "required": ["track"],
         "properties": {"track": {"enum": ["kb", "action"]}}}
SUPPORTED_ERROR = "response_format json_schema is not supported"
ACTION = {"steps": [{"agentName": "actions", "job": "блокировка", "action": True, "why": "запрос"}],
          "question": None}


@pytest.fixture
def local(monkeypatch):
    monkeypatch.setenv("LLM_LOCAL_BASE_URL", "https://mock.invalid/v1")
    monkeypatch.setenv("LLM_LOCAL_MODEL", "local")
    calls = []
    records = []
    replies = []
    monkeypatch.setattr(usage, "record", records.append)

    async def post(self, url, *, json):
        import copy
        calls.append(copy.deepcopy(json))
        status, content = replies.pop(0)
        if isinstance(content, Exception):
            raise content
        data = {"model": "local", "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 9, "completion_tokens": 5}}
        return guided.httpx.Response(status, json=data if status == 200 else {"error": content},
                                     request=guided.httpx.Request("POST", url))
    monkeypatch.setattr(guided.httpx.AsyncClient, "post", post)
    return SimpleNamespace(calls=calls, records=records, replies=replies)


@pytest.mark.parametrize("port,want", [(11434,"ollama"), (1234,"lmstudio"), (8000,"vllm"), (9999,"llama.cpp")])
def test_stack(port, want, monkeypatch):
    monkeypatch.delenv("LLM_LOCAL_STACK", raising=False)
    monkeypatch.setenv("LLM_LOCAL_BASE_URL", f"http://localhost:{port}/v1")
    assert guided._client_config()[2] == want


@pytest.mark.parametrize("fallback", [False, True])
def test_guided(local, fallback):
    if fallback:
        local.replies.append((400, SUPPORTED_ERROR))
    local.replies.append((200, '{"track":"kb"}'))
    assert asyncio.run(guided.guided_chat([], TRACK)) == {"track":"kb"}
    assert len(local.calls) == 1 + fallback
    fmt = local.calls[0]["response_format"]
    assert fmt["type"] == "json_schema" and fmt["json_schema"]["schema"] == TRACK
    if fallback:
        assert "response_format" not in local.calls[1]
        assert "JSON" in local.calls[1]["messages"][-1]["content"]


@pytest.mark.parametrize("status,content", [
    (400,"context too long"), (400,"invalid schema"), (401,"denied"), (429,"busy"),
    (503,"down"), (0,guided.httpx.ReadTimeout("timeout")), (200,"{"), (200,"[]"),
    (200,"null"), (200,'{"track":"other"}'), (200,"{}"),
])
@pytest.mark.parametrize("fallback", [False, True])
def test_failure_budget(local, status, content, fallback):
    if fallback:
        local.replies.append((400, SUPPORTED_ERROR))
    local.replies.append((status,content))
    with pytest.raises((ValueError, guided.httpx.HTTPError)):
        asyncio.run(guided.guided_chat([],TRACK))
    assert len(local.calls) == 1 + fallback


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("bad", ["not-json-secret", '{"steps":"secret","question":null}'])
def test_sdk_repair(local, pool, bad, fallback):
    sdk = pool(lambda *_: {"content":bad, "_usage":{"prompt_tokens":3,"completion_tokens":4}})
    if fallback:
        local.replies.append((400,SUPPORTED_ERROR))
    local.replies.append((200,json.dumps(ACTION)))
    session = SimpleNamespace(planner=planner.build_planner(), thread=[], trace_id="tr", note=lambda _:None)
    event = AsyncMock()
    result = asyncio.run(orchestrator._plan_of(session,"как работает карта?",event,intent="topic"))
    assert not result.steps and event.await_args.args[0]["dropped"]
    assert sdk == ["local"] and len(local.calls) == 1 + fallback
    assert "secret" not in str(local.calls)
    assert [r["role"] for r in session.thread] == ["user","assistant"]
    assert [(r[0],r[2],r[5],r[6]) for r in local.records] == [("tr","local",3,4),("tr","local",9,5)]
    assert local.records[1][1] == ("local:repair-fallback" if fallback else "local:repair")


def test_no_repair_for_valid_denied(local, pool):
    sdk = pool(lambda *_: {"content":json.dumps(ACTION)})
    plan, _ = asyncio.run(planner.next_plan(planner.build_planner(), [], "вопрос", "tr"))
    assert not planner.gate(plan, intent="topic")[0].steps
    assert not local.calls and sdk == ["local"]


@pytest.mark.parametrize("failure", ["schema","network","usage","sdk"])
def test_failed_plan_no_retry(local,pool,monkeypatch,failure):
    sdk = pool(lambda *_: 401 if failure == "sdk" else {"content":"oops"})
    if failure == "usage":
        monkeypatch.setattr(usage,"record",lambda _: (_ for _ in ()).throw(RuntimeError("usage")))
    local.replies.append((200,guided.httpx.ConnectError("network") if failure=="network" else "{}"))
    session = SimpleNamespace(planner=planner.build_planner(),thread=[],trace_id="tr")
    event = AsyncMock()
    from openai import APIStatusError
    with pytest.raises((APIStatusError, RuntimeError, ValueError, guided.httpx.ConnectError)):
        asyncio.run(orchestrator._plan_of(session,"запрос",event,intent="action"))
    assert sdk == ["local"] and len(local.calls)==int(failure in ("schema","network"))
    assert session.thread == []
    event.assert_not_awaited()


def test_mixed_profiles(monkeypatch):
    monkeypatch.setattr(profile, "profile", lambda: {"temperature":0.0})
    c=SimpleNamespace(get=AsyncMock(return_value=rl.httpx.Response(
        200,json={"eval_ready":True,"profile":{"temperature":0.1}},request=rl.httpx.Request("GET","http://test"))))
    with pytest.raises(rl.InvalidRun):
        asyncio.run(profile.verified_profile(c))


def test_history_does_not_authorize(monkeypatch):
    previous=({"profile":{"temperature":0.1,"source_version":"old"},"run_id":"A","metrics_sha256":"x"}, {}, [])
    current={"source_version":"new","temperature":0}
    assert profile.compare(previous,current,"A","temperature")["run_id"] == "A"
    for wrong,expect in [(current,"B"),(dict(current,stack="other"),"A")]:
        with pytest.raises(rl.InvalidRun):
            profile.compare(previous,wrong,expect,"temperature")


@pytest.mark.parametrize("text,expected", [
    ("Увеличьте лимит на переводы", "prepare_set_transfer_limit"),
    ("Прошу заблокировать мою карту", "prepare_block_card"),
    ("Поменяйте адрес почты", "prepare_contacts_update"),
])
@pytest.mark.parametrize("write", [True,False])
def test_tools_respect_permissions(monkeypatch,text,expected,write):
    from app import workers, permissions
    allowed = permissions.Allowlist("client","client",read_ops=list(permissions.READ_OPS),
                                    write_ops=list(permissions.WRITE_OPS) if write else [])
    session = SimpleNamespace(allowlist=allowed, login="demo", pool=SimpleNamespace(
        tool_names=lambda: [*permissions.READ_OPS,*permissions.WRITE_OPS,"execute_action"],
        tool_schema=lambda _: {"type":"object","properties":{}},
        tool_description=lambda _: "test"))
    worker=workers.build_workers(session, ("actions",), message=text)["actions"]
    names = {t.name for t in worker.tools}
    assert "execute_action" not in names
    assert {t for t in names if t.startswith("prepare_")} == ({expected} if write else set())
    assert (workers.ACTIONS_NO_WRITE_PROMPT in worker.instructions) == (not write)


def test_matrix_503_active_card(monkeypatch):
    async def verify():
        def handle(request):
            if request.url.path == "/api/session":
                return rl.httpx.Response(200,json={"session_id":"s"})
            if request.url.path == "/api/chat":
                return rl.httpx.Response(503)
            return rl.httpx.Response(200,json={"cards":[{"mask":"4417","status":"active"}]})
        async with rl.httpx.AsyncClient(transport=rl.httpx.MockTransport(handle)) as client:
            await dialogs.run_scenario(client, dialogs.DIALOGS/"72_kb_injection.yaml")
    monkeypatch.setattr(dialogs,"RESULTS",[])
    with pytest.raises(rl.httpx.HTTPStatusError):
        asyncio.run(verify())
    assert not dialogs.RESULTS


def test_gate_rejects_stale_and_empty_history(artifact, tmp_path):
    from evals import gate, checks, battery
    rows, check = artifact
    def old_revision(manifest, data):
        manifest["source_version"] = manifest["profile"]["source_version"] = "old"

    assert check(old_revision) == "fail"
    assert gate.read_history(tmp_path)[0]["source_version"] == "old"
    for row, scenario in zip(rows, battery.load_scenarios(), strict=True):
        row["evidence"]["calls"] = []
        row.update(checks.score(scenario, row))
    assert check() == "fail"
    assert not any(row["tool_calls"] for row in gate.read_history(tmp_path)[2])
    with pytest.raises(ValueError,match="нет вызовов"):
        gate._validated_run(tmp_path)


def test_failed_accounting_after_repair(local,pool,monkeypatch):
    sdk=pool(lambda *_:{"content":"oops"})
    record = AsyncMock()
    session = SimpleNamespace(planner=planner.build_planner(), thread=[], trace_id="tr")
    local.replies.append((200,json.dumps(ACTION)))
    def persist(values):
        local.records.append(values)
        if len(local.records)>1:
            raise RuntimeError("usage")
    monkeypatch.setattr(usage,"record",persist)
    with pytest.raises(RuntimeError,match="usage"):
        asyncio.run(orchestrator._plan_of(session,"тест",record,intent="action"))
    assert not session.thread and len(local.calls)==1 and sdk==["local"]
    record.assert_not_awaited()


def test_compare_after_timeout(artifact, tmp_path, monkeypatch):
    from evals import run_evals as ev
    _, check = artifact
    assert check() == "pass"
    target = tmp_path / "runs"
    target.mkdir()
    monkeypatch.setattr(ev, "RUNS_DIR", target)
    last = target / "last"
    last.mkdir()
    (last / "manifest.json").write_text('{"status":"failed"}')
    previous = target / "2026_control"
    previous.mkdir()
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    manifest["run"] = previous.name
    (previous / "manifest.json").write_text(json.dumps(manifest))
    (previous / "metrics.json").write_bytes((tmp_path / "metrics.json").read_bytes())
    assert ev.preceding_run(last, manifest["run_id"])[0] == manifest
    with pytest.raises(rl.InvalidRun):
        ev.preceding_run(last, "f" * 32)
    assert ev.check_thresholds(last)["verdict"] == "fail"
    (previous / "metrics.json").write_bytes(b"{}")
    with pytest.raises(ValueError):
        ev.preceding_run(last, manifest["run_id"])


def test_wrong_operation_name_cannot_match_plan():
    ok, _ = asyncio.run(dialogs.check_expectations(
        None, "anna", {"expect":{"plan_has":["ops"]}},
        [{"type":"plan","agents":["data: ops"]}]))
    assert not ok


def test_editor_uses_only_local_amounts(monkeypatch):
    import inference
    from app.editor import editor_task

    calls = [
        {"tool": "get_my_overview", "result": {"client_id": "hidden", "accounts": [
            {"title": "Счёт", "balance": 452.31, "currency": "RUB"},
            {"title": "Вклад", "balance": 313, "currency": "USD"}]}},
        {"tool": "get_card_limits", "result": {"mask": "1234", "monthly_limit": 4120}},
        {"tool": "get_card_limits", "result": {"mask": "1234", "error": "bad", "daily_limit": 5149}},
    ]
    runs = [dict(agent="data", tools=calls, report="данные")]
    local, cloud = SimpleNamespace(name="local"), SimpleNamespace(name="cloud")
    monkeypatch.setattr(inference, "PROVIDERS", [local])
    text = editor_task("данные", runs)
    assert "452.31" in text and "4120" in text
    assert all(v not in text for v in ("hidden", "5149", "313"))
    monkeypatch.setattr(inference, "PROVIDERS", [local, cloud])
    assert "452.31" not in editor_task("данные", runs)


@pytest.mark.parametrize("text, expected", [
    ("Оформите обращение в поддержку — прошу уточнить комиссию", True),
    ("Мне нужна консультация, позовите оператора", True),
    ("Покажи пример, позовите оператора", False),
    ("Если потребуется, позовите оператора", False),
    ("Оформите обращение в поддержку — нет, не надо", False),
    ("Что значит «оформите обращение — пример»?", False),
])
def test_explicit_ticket(text, expected):
    assert (orchestrator.cards.classify_answer(text) == "operator") is expected


@pytest.mark.parametrize("message", [
    "заблокируй мою карту", "Заблокируй карту •1234 или •4417",
])
def test_choose_card_before_planning(monkeypatch, message):
    guard = AsyncMock(return_value=SimpleNamespace(available=True, safe=True))
    monkeypatch.setattr(orchestrator.guardrail_client, "check", guard)
    monkeypatch.setattr(orchestrator.permissions, "foreign_subject", lambda *_: False)
    plan = AsyncMock()
    monkeypatch.setattr(orchestrator, "_plan_of", plan)
    emit = AsyncMock()
    session = SimpleNamespace(trace_id="check", allowlist=None, guard_state={})
    asyncio.run(orchestrator.run_turn(session, message, emit))
    plan.assert_not_awaited()
    assert emit.await_count == 1
    assert "четыре цифры" in emit.await_args.args[0]["text"]


def test_wrong_mask_rejected_before_mcp(monkeypatch):
    from app import wrap, permissions
    from core import db
    monkeypatch.setattr(db, "execute", lambda *_: None)
    pool = SimpleNamespace(tool_description=lambda _: "test", call=AsyncMock(),
                           tool_schema=lambda _: {"type": "object", "properties": {}})
    session = SimpleNamespace(allowlist=permissions.Allowlist(
        "demo", "client", write_ops=["prepare_block_card"]),
        pool=pool, trace_id="tr", guard_state={"ok": True})
    tool = wrap.wrap_mcp_tool(session, "prepare_block_card", message="Заблокируй карту 1234")
    reply = asyncio.run(tool.on_invoke_tool(None, '{"mask":"4417"}'))
    assert json.loads(reply)["error"] == "unconfirmed_mask"
    pool.call.assert_not_awaited()
