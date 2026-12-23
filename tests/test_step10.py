"""Проверки экономики без доступа к стенду и платным моделям."""
import asyncio
import json
import subprocess
import sys
from decimal import Decimal as D
from types import SimpleNamespace as NS

import pytest

from core import db, usage
from scripts import economics as ec, metrics_report, tco
from tests import smoke


CONTROL = ("--hardware-cost 120000 --amort-years 4 --power-w 400 --kwh-price 5 "
           "--dialogs-per-month 40000").split()
CLI = [*CONTROL, "--tokens-per-call", "1000", "--calls-per-dialog", "4"]
IDS = ["tco_runs", "tco_fixed_monthly", "tco_local_total"]


@pytest.fixture(autouse=True)
def prices(monkeypatch):
    for name, value in (("CLOUD_PRICE_IN", 60), ("CLOUD_PRICE_OUT", 180), ("LOCAL", 2)):
        monkeypatch.setenv(f"LLM_{name}_RUB_PER_1M", str(value))


def run(monkeypatch, capsys, args):
    monkeypatch.setattr(sys, "argv", ["tco", *args])
    tco.main()
    return capsys.readouterr().out


@pytest.mark.parametrize("share, total", [(None, 6096), ("0.75", 6555), ("1", 4260), ("0", 13440)])
def test_control(monkeypatch, capsys, share, total):
    monkeypatch.setattr(db, "fetchall", lambda *_: pytest.fail("Явные входы не требуют БД"))
    text = run(monkeypatch, capsys, CLI + (["--local-share", share] if share else []))
    assert "| Локаль | 3940 | 320 | 4260 |" in text
    assert "| Облако | 0 | 13440 | 13440 |" in text
    assert next(l for l in text.splitlines() if l.startswith("| Гибрид")).split("|")[4].strip() == str(total)
    assert "12012.195122" in text and "с 12013." in text


def test_rent_and_prices(monkeypatch, capsys):
    monkeypatch.setenv("LLM_CLOUD_PRICE_OUT_RUB_PER_1M", "80")
    text = run(monkeypatch, capsys, ["--rent-monthly", "3000", *CLI[2:]])
    assert "| Локаль | 4440 | 320 | 4760 |" in text
    assert "| Облако | 0 | 10240 |" in text


@pytest.mark.parametrize("args", [["--power-w", "-1"], ["--amort-years", "0"],
    ["--rent-monthly", "1"], ["--local-share", "1.01"], ["--local-share", "NaN"],
    ["--dialogs-per-month", "0"], ["--tokens-per-call", "Infinity"], ["--from-llm-calls"]])
def test_bad_inputs(args, monkeypatch, capsys):
    with pytest.raises(SystemExit) as exc:
        run(monkeypatch, capsys, CLI + args)
    assert exc.value.code != 0 and not capsys.readouterr().out


@pytest.mark.parametrize("fixed,delta,first", [
    (3940, "0.328", 12013), (5380, "0.328", 16403),
    (3940, "0.1244364", 31663), (5380, "0.1244364", 43235), (4, "0.2", 21)])
def test_first_cheaper(fixed, delta, first):
    assert f"с {first}." in tco.break_even(D(fixed), D(delta))
    assert (first - 1) * D(delta) <= fixed < first * D(delta)
    for savings in (D(0), D(-1)):
        assert "не становится дешевле" in tco.break_even(D(fixed), savings)


def test_partial_or_empty(monkeypatch, capsys):
    monkeypatch.setattr(db, "fetchall", lambda *_: [])
    metrics_report.report(1)
    assert "нет вызовов" in capsys.readouterr().out
    for args in ([], ["--from-llm-calls"], ["--hours", "0"]):
        with pytest.raises(SystemExit):
            run(monkeypatch, capsys, args)
    for key, value in (("provider", "test"), ("input_tokens", None), ("latency_ms", -1),
                       ("output_tokens", True), ("trace_id", "")):
        row = dict(provider="cloud", model="d", input_tokens=2, output_tokens=1, latency_ms=3, trace_id="a")
        row[key] = value
        monkeypatch.setattr(db, "fetchall", lambda *_: [row])
        with pytest.raises(ValueError):
            metrics_report.report(1)


def test_mixed_turn_and_fractional_usage(monkeypatch, capsys):
    monkeypatch.setattr(usage, "averages", lambda: dict(tok=10, calls=3, dialogs=2, incomplete=0))
    assert tco._avg_from_llm_calls() == (10, 1.5)
    def row(trace, provider, latency):
        return dict(trace_id=trace, model="m", provider=provider, latency_ms=latency,
                    input_tokens=7, output_tokens=3)
    rows = [row("a", "cloud", 10), row("a", "local", 12), row("b", "local", 13)]
    monkeypatch.setattr(db, "fetchall", lambda *_: rows)
    metrics_report.report(2)
    assert "0.00050000" in capsys.readouterr().out
    assert "15.0000 токенов" in run(monkeypatch, capsys, ["--from-llm-calls"])
    assert metrics_report._percentile(list(range(1, 21)), 95) == 19


def test_snapshot_offline(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(db, "fetchall", lambda *_: pytest.fail("Автономный режим запросил БД"))
    profiles = ec.load_sample()
    for name, total in zip(ec.PROFILES, ["1.281780", "0.037416", "0.397758"], strict=True):
        rows = ec.calls(profiles[name])
        assert ec.Prices.load().cost(rows) == D(total)
        assert sum(bool(t["calls"]) for t in profiles[name]["turns"]) == 8
    assert ec.local_share(ec.calls(profiles["hybrid"])) == D("0.75")
    path = tmp_path / "report.md"
    args = [*CONTROL, "--snapshot", str(ec.SNAPSHOT), "--out", str(path)]
    text = run(monkeypatch, capsys, args)
    assert path.read_text() == text
    assert "4546.032" in text and "4089.664" in text and "5127.120" in text
    assert text.count("с 31663.") == 2 and "с 43235." in text
    path.write_text("до\n<!-- tco:start -->\n<!-- tco:end -->\nпосле")
    tco.write_report(path, text)
    tco.write_report(path, text)
    assert path.read_text() == "до\n<!-- tco:start -->\n" + text + "<!-- tco:end -->\nпосле"
    with pytest.raises(SystemExit):
        run(monkeypatch, capsys, args + ["--local-share", "0.8"])


def test_corrupt_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "bad.json"
    data = json.loads(ec.SNAPSHOT.read_text())
    data["profiles"]["hybrid"]["turns"][0]["calls"].clear()
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="Контрольная сумма"):
        ec.load_sample(path)
    monkeypatch.setattr(db, "fetchall", lambda *_: [])
    with pytest.raises(ValueError, match="llm_calls"):
        ec.load_sample(verify_db=True)


@pytest.mark.parametrize("ids", [[], IDS[:2], IDS + IDS[:1], IDS + ["extra"], IDS])
def test_smoke_complete(ids, monkeypatch):
    async def group():
        for name in ids:
            smoke.check("12", name, True)
    monkeypatch.setitem(smoke.GROUPS, "12", group)
    monkeypatch.setattr(smoke, "RESULTS", [])
    monkeypatch.setattr(sys, "argv", ["smoke", "12"])
    assert asyncio.run(smoke.main()) == (0 if ids == IDS else 1)


@pytest.mark.parametrize("case", ["numbers", "swap", "duplicate", "missing", "exit", "crash", "good"])
def test_smoke_output(case, monkeypatch, capsys):
    text = run(monkeypatch, capsys, CLI)
    row = next(l for l in text.splitlines() if l.startswith("| Локаль"))
    def fake(*args, **kwargs):
        if case == "crash":
            raise RuntimeError()
        output = {"numbers": "break-even 139400 142600",
                  "swap": text.replace("3940 | 320 | 4260", "4260 | 320 | 3940"),
                  "duplicate": text + row, "missing": text.split("break-even")[0]}.get(case, text)
        return NS(stdout=output, returncode=int(case == "exit"))
    monkeypatch.setattr(subprocess, "run", fake)
    monkeypatch.setattr(smoke, "RESULTS", [])
    monkeypatch.setattr(sys, "argv", ["smoke", "12"])
    assert asyncio.run(smoke.main()) == (0 if case == "good" else 1)
