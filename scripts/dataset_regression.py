"""Регресс запускается без удержания блокировки учебного банка между командами."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from core import config
from scripts import dataset_store as store

ROOT = Path(config.ROOT)


def version():
    from evals.battery import source_version
    paths = [ROOT / "Makefile"]
    for folder in ("scripts", "tests", "data/dialogs", "data/kb", "evals/scenarios"):
        paths.extend(p for p in (ROOT / folder).rglob("*")
                     if p.is_file() and p.suffix in {".py", ".txt", ".json", ".yaml", ".md"})
    return dict(chat=source_version(), checks={str(p.relative_to(ROOT)): store.digest(p) for p in paths})


def run(*args, expected_id=None):
    env = os.environ.copy()
    env.pop("EVAL_EXPECTED_RUN_ID", None)
    if expected_id:
        env["EVAL_EXPECTED_RUN_ID"] = expected_id
    result = subprocess.run(args, cwd=ROOT, env=env, text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT)
    print(result.stdout, flush=True)
    result.check_returncode()
    return result.stdout


def smoke_result(output, groups, count):
    from tests.smoke import verify_ids
    rows = [(g, name, mark == "ok ", "") for mark, g, name in
            re.findall(r"^\[(ok |FAIL)\] (\d+)/(\S+)", output, re.M)]
    if (len(rows) != count or not all(row[2] for row in rows) or not verify_ids(set(groups), rows)
            or f"итого: {count}/{count} зелёные" not in output):
        raise ValueError("Неполный смок " + str(groups))
    return len(rows)


def smoke(groups, count):
    return smoke_result(run(sys.executable, "tests/smoke.py", *groups), groups, count)


def tests(*args, expected_id=None):
    out = run(sys.executable, "-m", "pytest", "-q", "--tb=short", *args, expected_id=expected_id)
    passed = re.findall(r"\b([1-9]\d*) passed\b", out)
    if len(passed) != 1 or re.search(r"\d+ (?:skipped|xfailed|failed|errors?)\b", out):
        raise ValueError("Неполный прогон pytest")
    return int(passed[0])


def regression():
    unit = tests("-m", "not gate")
    live = tests("tests/live_step2.py", "tests/live_step3.py", "tests/live_card_terms.py")
    groups = smoke(list("012345678"), 83)
    matrix = run("make", "scenarios")
    if "11/11 зелёные" not in matrix or "Проверено реплик 13/13, пропущено 0" not in matrix:
        raise ValueError("Неполная матрица")
    last = ROOT / "runs/last"
    previous = last.joinpath("manifest.json")
    old_id = json.loads(previous.read_text())["run_id"] if previous.exists() else None
    run_id, = re.findall(r"^run_id=(\S+)$", run("make", "gate"), re.M)
    if not run_id or old_id == run_id:
        raise ValueError("Нет нового запуска")
    run(sys.executable, "-m", "evals.gate", "--run", "runs/last", "--expected-run-id", run_id)
    full = tests(expected_id=run_id)
    data = json.loads(previous.read_text())
    metrics = json.loads((last / "metrics.json").read_text())["metrics"]
    if (data["run_id"] != run_id or data["status"] != "completed"
            or metrics["outcome_count"] != "8/8" or full < unit):
        raise ValueError("Нет актуального результата гейта 8/8")
    return dict(unit=unit, live=live, smoke=groups, dialogs=11, turns=13, gate=8,
                run_id=run_id, full=full, profile=data["profile"])
