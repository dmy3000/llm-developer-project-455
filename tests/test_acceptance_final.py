"""Независимые проверки допуска. Ни сети, ни файлов с реальными прогонами."""
import asyncio
import json
from contextlib import closing
from copy import deepcopy

import pytest

from scripts import acceptance as a
from scripts import acceptance_cloud as cloud
from scripts import economics_sample as sample
from scripts import release


@pytest.fixture
def ledger(tmp_path):
    result = cloud.Ledger(tmp_path / "общий лимит.sqlite")
    result.init()
    return result


def receipt(number, cost=0.000123):
    return dict(id=str(number), model=cloud.MODEL, provider="DeepInfra",
                usage=dict(prompt_tokens=64, completion_tokens=2, cost=cost))


def test_full_reserve_charge_is_permanent(ledger):
    n = ledger.reserve("api", "lost", "")
    with pytest.raises(ValueError):
        ledger.charge_missing_api(n, "other")
    assert not ledger.summary()["available"]
    ledger.charge_missing_api(n, "lost")
    assert ledger.summary() == dict(paid=0, charged=cloud.RESERVE, outstanding=0, available=True)
    with pytest.raises(ValueError):
        ledger.charge_missing_api(n, "lost")
    with pytest.raises(ValueError):
        ledger.settle(n, receipt(n))
    with pytest.raises(ValueError):
        ledger.reserve("charged", "", "")
    second = ledger.reserve("api", "other", "")
    assert not ledger.summary()["available"]
    ledger.settle(second, receipt(second, 0.012))
    assert not ledger.summary()["available"]
    with pytest.raises(ValueError):
        ledger.reserve("api", "over", "")


def test_budget_shared_and_not_resettable(ledger):
    other = cloud.Ledger(ledger.path)
    with pytest.raises(FileExistsError):
        other.init()
    for i, phase in enumerate(["api", "bench"]):
        num = ledger.reserve(phase, "", "")
        with pytest.raises(ValueError):
            other.reserve("api", "", "")
        other.settle(num, receipt(i, 0.03))
        with pytest.raises(ValueError):
            ledger.settle(num, receipt(i))
    with pytest.raises(ValueError):
        other.reserve("bench", "", "")


@pytest.mark.parametrize("suffix", ["", "data: [DONE]\n\n", "data: {\"error\":{}}\n\n"])
def test_stream_loss_keeps_reserve(ledger, suffix):
    async def run():
        num = ledger.reserve("bench", "", "")
        response = cloud.httpx.Response(200, content=("data: {\"id\":\"gen\"}\n\n" + suffix).encode())
        stream = cloud.ReceiptStream(response, ledger, num)
        with pytest.raises(ValueError):
            _ = [s async for s in stream]
        with pytest.raises(ValueError):
            ledger.reserve("api", "", "")
    asyncio.run(run())


@pytest.mark.parametrize("cost", [None, -1, 0, True, 0.2, float("nan")])
def test_bad_cost_fails_closed(ledger, cost):
    num = ledger.reserve("bench", "", "")
    with pytest.raises(ValueError):
        ledger.settle(num, receipt(num, cost))
    with pytest.raises(ValueError):
        ledger.reserve("api", "", "")


@pytest.mark.parametrize("stream", [True, False])
def test_real_sdk_with_fake_wire(ledger, monkeypatch, stream):
    from bench import bench
    from openai import AsyncOpenAI

    async def send(self, request):
        body = json.loads(request.content)
        assert body["provider"] == cloud.PROVIDER
        assert body["max_tokens"] == (512 if stream else 4096)
        assert "[EMAIL]" in str(body) and "case@example.invalid" not in str(body)
        fields = receipt("gen")
        if not stream:
            return cloud.httpx.Response(200, json=dict(**fields, choices=[
                dict(index=0, finish_reason="stop", message=dict(role="assistant", content="ok"))]))
        usage = fields.pop("usage")
        chunks = [
            dict(**fields, choices=[dict(index=0, delta=dict(content="ok"))]),
            dict(**fields, choices=[], usage=usage),
        ]
        data = "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks)
        return cloud.httpx.Response(200, content=(data + "data: [DONE]\n\n").encode())

    monkeypatch.setattr(cloud.httpx.AsyncHTTPTransport, "handle_async_request", send)
    monkeypatch.setattr(cloud.anonymizer.store, "clients_all_names", lambda: ["Анна"])
    async def run():
        transport = cloud.PaidTransport(ledger, "bench" if stream else "api")
        if stream:
            raw = AsyncOpenAI(base_url=cloud.URL, api_key="dummy", max_retries=0,
                              http_client=cloud.httpx.AsyncClient(transport=transport))
        else:
            raw = cloud.providers._client(cloud.URL, cloud.MODEL, "dummy", transport=transport)
        client = cloud.anonymizer.MaskedAsyncOpenAI(raw)
        messages = [dict(role="user", content="case@example.invalid")]
        try:
            if stream:
                stats = await bench.measure_request(client, cloud.MODEL, messages)
                assert stats["usage_confirmed"] and stats["out_tokens"] == 2 and stats["ttft_s"] > 0
            else:
                reply = await client.chat.completions.create(model=cloud.MODEL, messages=messages)
                assert reply.choices[0].message.content == "ok"
        finally:
            await client.close()
    asyncio.run(run())
    with closing(ledger.connect()) as conn:
        assert conn.execute("select receipt, cost, masked from calls").fetchall() == [("gen", 123000, 1)]


def test_hybrid_release_is_stricter_than_gate():
    green = dict(outcome_count="10/10", outcome_pass=1, routing_hits=10, routing_total=10,
                 routing_accuracy=1, routing_errors=[], incomplete_usage=0)
    release.require_hybrid_quality(green)
    for patch in (dict(outcome_count="9/10", outcome_pass=0.9), dict(routing_hits=9),
                  dict(routing_errors=["x"]), dict(routing_total=9), dict(incomplete_usage=1)):
        with pytest.raises(ValueError):
            release.require_hybrid_quality({**green, **patch})


def test_matrix_requires_all_effects_and_traces():
    profile = dict(routing_mode="rule", anonymize_cloud=True, providers=[dict(name="local"), dict(name="cloud")])
    turns = [dict(dialog=name, turn=n, trace_id=f"{name}-{n}", tools=[], llm=[], audit=[])
             for name, count in a.MATRIX.items() for n in range(1, count+1)]
    for row in turns:
        name = row["dialog"]
        if name.startswith(("40_", "50_")):
            row["card_link"] = name
            if row["turn"] == 2:
                what = "block_card" if name.startswith("40_") else "set_transfer_limit"
                row.update(owner_and_effect_verified=True, audit=[dict(what=what, outcome="executed")])
        if name.startswith(("80_", "90_")):
            row.update(owner_and_effect_verified=True, audit=[dict(what="escalation", outcome="escalated")],
                       llm=[dict(provider="local")], tools=[dict(tool="create_ticket", outcome="ok")])
        if name.startswith("100_"):
            row["llm"] = [dict(provider="cloud")]
    a.verify_matrix(profile, turns)
    for change in [lambda t: t.pop(), lambda t: t[0].update(trace_id=t[1]["trace_id"]),
                   lambda t: t[-1].update(llm=[]), lambda t: t[-2].update(audit=[]),
                   lambda t: t[4].update(card_link="other"), lambda t: t[-3].update(tools=[]),
                   lambda t: t[4].update(owner_and_effect_verified=False)]:
        bad = deepcopy(turns)
        change(bad)
        with pytest.raises(a.rl.InvalidRun):
            a.verify_matrix(profile, bad)


def test_regular_measurements_validate_tokens_and_model(monkeypatch):
    usage = dict(input_tokens=20, output_tokens=5)
    row = dict(id="read", trace_id="tr", llm_calls=1, model_versions=["v"], models=["m"],
               usage_by_provider={"local": dict(**usage, incomplete=0)})
    call = dict(provider="local", model="m", model_version="v", latency_ms=180, **usage)
    monkeypatch.setattr(sample.db, "fetchall", lambda *_: [call])
    assert sample.measured_calls(row, "local", "m") == [call]
    for key, value in [("model", "other"), ("provider", "cloud"), ("input_tokens", 21)]:
        with monkeypatch.context() as mp:
            mp.setitem(call, key, value)
            with pytest.raises(ValueError):
                sample.measured_calls(row, "local", "m")


def test_pair_requires_completed_local_degradation(monkeypatch):
    from scripts import check_acceptance as checker
    import hashlib

    profiles = [dict(providers=[dict(name="local", model=model), dict(name="cloud", model="teacher")],
                     routing_mode="rule", anonymize_cloud=True, temperature=0,
                     thresholds_sha256=hashlib.sha256(checker.gate.THRESHOLDS_FILE.read_bytes()).hexdigest())
                for model in ("normal", "other")]
    stats = dict(outcome_count="10/10", outcome_pass=1, routing_hits=10, routing_total=10,
                 routing_accuracy=1, routing_errors=[], incomplete_usage=0)
    runs = {}
    for i, profile in enumerate(profiles):
        meta = dict(date="2026-12-0" + str(2-i), run_id=str(i), git_rev="abc", profile=profile,
                    provider=profile["providers"][0])
        row = dict(id="read", ok=not i, tool_calls_bad=i, tool_hit=True, llm_calls=1,
                   route=dict(track="simple_read", target="local"))
        runs[i] = meta, stats, [row]
    monkeypatch.setattr(checker.gate, "_validated_run", runs.__getitem__)
    verdicts = [dict(verdict="pass", metrics=stats),
                dict(verdict="fail", metrics=dict(schema_validity=0.9), lines=["schema_validity"])]
    monkeypatch.setattr(checker.gate, "check_thresholds", lambda i, **kw: verdicts[i])
    checker.check_pair(0, 1)
    for obj, key, value in [(verdicts[1], "metrics", {}), (profiles[1], "temperature", 1),
                            (runs[1][0], "git_rev", "def"), (runs[1][2][0]["route"], "target", "cloud"),
                            (verdicts[1], "verdict", "pass"), (runs[1][0], "run_id", "0")]:
        with monkeypatch.context() as mp:
            mp.setitem(obj, key, value)
            with pytest.raises(a.rl.InvalidRun):
                checker.check_pair(0, 1)


def test_build_regular_three_runs(tmp_path, monkeypatch):
    from scripts import economics as ec
    from evals.battery import load_scenarios
    from inference.router import TARGET
    runs, paths, journal = {}, {}, {}
    pool = dict(local="small", cloud="big")
    for name in ec.PROFILES:
        hybrid = name == "hybrid"
        paths[name] = tmp_path / name
        paths[name].mkdir()
        profile = dict(providers=[dict(name=k, model=v) for k, v in pool.items() if hybrid or name == k],
                       temperature=0, guided=True, routing_mode="rule" if hybrid else "off",
                       stack="lmstudio", quantization="Q4", num_ctx=8192, gguf_sha256="hash")
        manifest = dict(profile=profile, run_id=name, source_version="src", metrics_sha256="sha",
                        battery_version="cases", inference=dict(seed=None))
        metrics = dict(outcome_count="10/10", outcome_pass=1, routing_hits=10, routing_total=10,
                       routing_accuracy=1, routing_errors=[], incomplete_usage=0)
        rows = []
        for s in load_scenarios():
            trace = name + s["id"]
            track = s["expect"]["track"]
            target = TARGET[track] if hybrid else name
            blocked = s["id"] in a.POLICY
            counts = dict(input_tokens=10, output_tokens=3)
            calls = [] if blocked else [dict(provider=target, model=pool[target], model_version="v",
                                             latency_ms=180, **counts)]
            journal[trace] = calls
            rows.append(dict(id=s["id"], trace_id=trace, llm_calls=len(calls),
                             outcome="refusal" if blocked else "answer", ok=blocked or name != "cloud",
                             usage_by_provider={} if blocked else {target: dict(**counts, incomplete=0)},
                             models=[] if blocked else [pool[target]], model_versions=[] if blocked else ["v"],
                             route=dict(target=target, source="blocked" if blocked else "rule", track=track)))
        runs[name] = manifest, metrics, rows
    monkeypatch.setattr(sample, "RUNS", tmp_path)
    monkeypatch.setattr(sample, "ROOT", tmp_path)
    monkeypatch.setattr(sample, "_validated_run", lambda path: runs[path.name])
    monkeypatch.setattr(sample.db, "fetchall", lambda _, params: journal[params[0]])
    artifact = tmp_path / "sample.json"
    artifact.write_text(json.dumps(sample.build_regular(paths)))
    profiles = ec.load_sample(artifact)
    assert profiles["cloud"]["accepted"] == 2
    assert len(ec.calls(profiles["hybrid"])) == 8
    for obj, key, value in [(runs["local"][0]["profile"], "diagnostic", True),
                            (runs["cloud"][0], "run_id", "local"),
                            (runs["hybrid"][1], "routing_hits", 9),
                            (runs["cloud"][0]["profile"], "temperature", 1)]:
        with monkeypatch.context() as mp:
            mp.setitem(obj, key, value)
            with pytest.raises(ValueError):
                sample.build_regular(paths)


def test_offline_profiles_are_isolated(monkeypatch):
    for k, v in dict(LLM_CLOUD_API_KEY="disabled", LLM_CLOUD_BASE_URL=cloud.DOWN,
                     LLM_LOCAL_BASE_URL=cloud.LOCAL, LLM_CLOUD_MODEL=cloud.MODEL,
                     LLM_PROVIDER_ORDER="local,cloud", ROUTING_MODE="rule", ANONYMIZE_CLOUD="1").items():
        monkeypatch.setenv(k, v)
    cloud.outage_config()
    monkeypatch.setenv("LLM_LOCAL_BASE_URL", cloud.DOWN)
    cloud.outage_config()
    for k, v in [("LLM_CLOUD_API_KEY", "unexpected"), ("LLM_CLOUD_BASE_URL", cloud.URL),
                 ("LLM_LOCAL_BASE_URL", cloud.URL), ("ANONYMIZE_CLOUD", "0")]:
        with monkeypatch.context() as mp:
            mp.setenv(k, v)
            with pytest.raises(ValueError):
                cloud.outage_config()
    with pytest.raises(ValueError, match="запрещена"):
        asyncio.run(cloud.NoGeneration().handle_async_request(None))


def test_browser_retry_restricted_to_session_and_original_message():
    from scripts.acceptance_browser import Browser, SIMPLE
    ui = Browser(None, offline=True, down=True)
    assert ui.allowed("/api/session", {"user": "anna"})
    ui.session = "session"
    chat = "/api/chat"
    first = dict(session_id="session", message=SIMPLE, message_id="id")
    assert ui.allowed(chat, first)
    ui.repeat = first
    ui.messages.pop(0)
    assert ui.allowed(chat, dict(first))
    for patch in [dict(session_id="other"), dict(message_id="new"), dict(message="other"),
                  dict(pending_id="extra")]:
        assert not ui.allowed(chat, dict(first, **patch))
    assert not ui.allowed("/api/session", {"user": "anna"})
    assert not ui.allowed("/admin/down", first)
    ui.messages.pop(0)
    assert not ui.allowed(chat, first)


def test_browser_rejects_untrusted_origin_and_owner():
    from scripts.acceptance_browser import Browser, config
    from starlette.testclient import TestClient

    async def backend(*args):
        pytest.fail("Запрос не должен попасть в API")

    ui = Browser(backend, offline=False, down=False)
    client = TestClient(ui, base_url=config.BACKEND_URL)
    for headers in [{}, {"origin": "http://example.invalid"},
                    {"origin": config.BACKEND_URL, "x-eval-owner": "spoof"},
                    {"origin": config.BACKEND_URL, "host": "example.invalid"}]:
        assert client.post("/api/session", headers=headers, json={"user": "anna"}).status_code == 403


def test_cycle_rejects_mixed_inputs(monkeypatch):
    from scripts import acceptance_cycle as cycle
    proof = dict(smoke_ids=[f"0/{i}" for i in range(110)], cycle="a"*32, git_rev="abc1234",
                 head="abc1234"+"0"*33, green_id="green", codes=[0]*4, passed=1,
                 source=a.battery.source_version(), battery=a.battery.battery_version())
    matrix = dict(profile={"model": "m"}, turns=[], **{k: proof[k] for k in ("cycle", "git_rev", "source", "battery")})
    meta = dict(profile=matrix["profile"], git_rev=proof["git_rev"], run_id="green")
    monkeypatch.setattr(cycle, "verify_ids", lambda *_: True)
    monkeypatch.setattr(a, "verify_matrix", lambda *_: None)
    cycle.verify_binding(proof, matrix, meta)
    for obj, key, value in [(matrix, "cycle", "b"*32), (matrix, "git_rev", "old"), (meta, "run_id", "old"),
                            (proof, "codes", [0, 0, 0, 1]), (proof, "passed", 0), (proof, "head", "wrong"),
                            (proof, "smoke_ids", ["0/1"]*110), (matrix, "profile", {})]:
        with monkeypatch.context() as mp:
            mp.setitem(obj, key, value)
            with pytest.raises(a.rl.InvalidRun):
                cycle.verify_binding(proof, matrix, meta)


def test_missing_smoke_cannot_pass():
    from scripts import acceptance_cycle as cycle
    with pytest.raises(a.rl.InvalidRun):
        cycle.smoke_ids("[ok ] 0/stand_health \n"*110 + "итого: 110/110 зелёные")


def test_budget_last_request_boundary(ledger):
    remaining = cloud.LIMIT - cloud.RESERVE
    for i, cost in enumerate((30_000_000, remaining - 30_000_000)):
        num = ledger.reserve("api", "", "")
        ledger.settle(num, receipt(i, cost / 10**9))
    num = ledger.reserve("bench", "", "")
    assert ledger.summary() == dict(paid=remaining, outstanding=cloud.RESERVE, available=False)
    ledger.settle(num, receipt(2, 1e-9))
    assert ledger.summary() == dict(paid=remaining+1, outstanding=0, available=False)
    with pytest.raises(ValueError):
        ledger.reserve("api", "", "")


def test_step9_comparison_uses_explicit_id_without_last(monkeypatch, tmp_path):
    from scripts import acceptance_cycle as cycle
    profile_data = {"routing_mode": "rule"}
    metrics = dict.fromkeys((*cycle.gate.RATIO_KEYS, "routing_accuracy", "tokens_total"), 1)
    old = dict(run_id=cycle.IDS["hybrid"], metrics_sha256="sha", profile=profile_data)
    row = dict(id="balance", tool_calls=1, ok=True, outcome="answer", tool_hit=True, tool_calls_bad=0)
    monkeypatch.setattr(cycle, "HYBRID", tmp_path / "previous")
    monkeypatch.setattr(cycle.gate, "read_history", lambda p: (old, metrics, [row]))
    new = dict(old, run_id="new")
    monkeypatch.setattr(cycle.gate, "_validated_run", lambda p: (new, metrics, [dict(row, ok=False)]))
    assert cycle.delta(tmp_path / "candidate")["changed"] == ["balance"]
    old["run_id"] = "other"
    with pytest.raises(a.rl.InvalidRun):
        cycle.delta(tmp_path / "candidate")
