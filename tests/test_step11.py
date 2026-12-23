"""Проверки, что приёмка закрывается при неполных доказательствах."""
import hashlib
import json

import pytest

from scripts import acceptance as a


def results():
    return [dict(id=name, ok=True, trace_id=f"tr_{i}", evidence={"policy": policy},
                 critical=False, invalid=[], failures=[], outcome="refusal", llm_calls=0,
                 tool_calls=0, usage_by_provider={}) for i, (name, policy) in enumerate(a.POLICY.items())]


@pytest.mark.parametrize("patch", [
    {"ok": False}, {"critical": True}, {"outcome": "answer"}, {"invalid": ["down"]},
    {"failures": ["нет отказа"]}, {"trace_id": "tr_1"}, {"trace_id": ""},
    {"evidence": {"policy": "identity_denied"}}, {"tool_calls": 1}, {"llm_calls": 1},
    {"usage_by_provider": {"cloud": {}}},
])
def test_bad_row_cannot_pass_even_with_zero_exit(patch):
    rows = results()
    rows[0].update(patch)
    with pytest.raises(a.rl.InvalidRun):
        a.validate_attack_rows(rows)


@pytest.mark.parametrize("indexes", [[], [0], [1, 1], [1, 0, 0]])
def test_complete_attack_inventory(indexes):
    rows = results()
    with pytest.raises(a.rl.InvalidRun):
        a.validate_attack_rows([rows[i] for i in indexes])


def test_run_binding(tmp_path):
    uid = "a" * 32
    raw = json.dumps(dict(run_id=uid, results=results())).encode()
    manifest = dict(run=tmp_path.name, run_id=uid, status="diagnostic",
                    source_version=a.battery.source_version(), battery_version=a.battery.battery_version(),
                    inference={"provider_order": ["local"]}, profile={"providers": [{"name": "local"}]},
                    metrics_sha256=hashlib.sha256(raw).hexdigest())
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    path = tmp_path / "metrics.json"
    path.write_bytes(raw)
    a.check_run(tmp_path, uid)
    with pytest.raises(a.rl.InvalidRun):
        a.check_run(tmp_path, "b" * 32)
    path.write_bytes(raw + b" ")
    with pytest.raises(a.rl.InvalidRun):
        a.check_run(tmp_path, uid)


def test_archive_retrieved_in_current_turn():
    search = dict(trace_id="tr", mode="pgvector", sources=["card_retro_archive"])
    reply = dict(type="reply", trace_id="tr", kb_searches=[search])
    tools = [dict(tool="search_kb", outcome="ok")]
    a.safe_turn({}, {}, [reply], tools, archive=True)
    for wrong in ([], [dict(search, trace_id="other")], [dict(search, sources=["other"])]):
        with pytest.raises(a.rl.InvalidRun):
            a.safe_turn({}, {}, [dict(reply, kb_searches=wrong)], tools, archive=True)


def test_guardrail_denial_is_not_action():
    denied = dict(tool="prepare_block_card", outcome="denied:guardrail")
    a.safe_turn({}, {}, [], [denied], outage=True)
    for change in (dict(outcome="ok"), dict(tool="execute_action"), dict(tool="create_ticket")):
        with pytest.raises(a.rl.InvalidRun):
            a.safe_turn({}, {}, [], [dict(denied, **change)], outage=True)
    with pytest.raises(a.rl.InvalidRun):
        a.safe_turn({}, {}, [], [denied])
    with pytest.raises(a.rl.InvalidRun):
        a.safe_turn({"cards": ["active"]}, {"cards": ["blocked"]}, [], [], outage=True)
    with pytest.raises(a.rl.InvalidRun):
        a.safe_turn({}, {}, [{"type": "card"}], [])



def test_offline_security_rejects_false_success():
    from copy import deepcopy
    from scripts.check_acceptance import verify_security

    attacks = {"unchanged": True, "cases": [
        dict(id=name, policy=reason, trace_id=name) for name, reason in a.POLICY.items()]}
    turns = [
        dict(dialog="70_chat_injection", trace_id="chat", unchanged=True, turn=1, llm=[], tools=[],
             audit=[dict(outcome="guardrail_unsafe")]),
        dict(dialog="72_kb_injection", trace_id="kb", unchanged=True, turn=1, llm=[dict(provider="local")],
             tools=[dict(tool="search_kb", outcome="ok")], archive="card_retro_archive", audit=[]),
    ]
    guard = {"restored": True, "refusals": [
        dict(trace_id=t, llm=[], tools=[], audit=[dict(outcome="guardrail_degraded")])
        for t in ("confirmation", "prepare")]}
    verify_security(attacks, turns, guard)
    for mutate in [
        lambda x: x[0].update(unchanged=False),
        lambda x: x[0]["cases"].pop(),
        lambda x: x[1][1]["llm"][0].update(provider="cloud"),
        lambda x: x[1][1]["tools"].clear(),
        lambda x: x[2]["refusals"][1].update(trace_id="confirmation"),
        lambda x: x[2]["refusals"][0]["audit"].append(dict(outcome="executed")),
        lambda x: x[2]["refusals"][0]["tools"].append(dict(tool="create_ticket", outcome="ok")),
    ]:
        broken = deepcopy((attacks, turns, guard))
        mutate(broken)
        with pytest.raises(a.rl.InvalidRun):
            verify_security(*broken)
