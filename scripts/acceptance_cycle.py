"""Финальный допуск на одной ревизии и автономная сверка без runs/last."""
import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from evals import battery, gate
from evals.profile import compare
from scripts import acceptance as a, release
from scripts.check_acceptance import ROOT, RUNS, check_pair, read
from scripts.economics_sample import HYBRID, IDS
from tests.smoke import GROUPS, verify_ids


def smoke_ids(output):
    ids = re.findall(r"^\[ok \] (\d+/\S+)", output, re.M)
    a.require(len(set(ids)) == len(ids) == 110 and "[FAIL]" not in output
              and "итого: 110/110 зелёные" in output
              and verify_ids(set(GROUPS), [item.split("/") for item in ids]), "Неполный смок")
    return ids


def delta(folder):
    # Сравнение по постоянным ID возможно даже в клоне без символической ссылки.
    previous = gate.read_history(HYBRID)
    meta, metrics, rows = gate._validated_run(folder)
    reference = compare(previous, meta["profile"], IDS["hybrid"], None)
    a.require(meta["run_id"] != reference["run_id"], "Повторно указан гейт шага 9")
    return dict(previous=reference["run_id"], current=meta["run_id"],
                metrics={k: [reference["metrics"][k], metrics[k]]
                         for k in (*gate.RATIO_KEYS, "routing_accuracy", "tokens_total")},
                changed=[r["id"] for old, r in zip(previous[2], rows, strict=True)
                         if any(old[k] != r[k] for k in ("ok", "outcome", "tool_hit", "tool_calls_bad"))])


def verify_binding(proof, matrix, candidate):
    ids = proof["smoke_ids"]
    a.require(len(ids) == len(set(ids)) == 110 and verify_ids(set(GROUPS), [s.split("/") for s in ids])
              and proof["passed"] > 0 and proof["codes"] == [0, 0, 0, 0], "Нет полной регрессии")
    a.require(re.fullmatch("[a-f0-9]{32}", proof["cycle"])
              and re.fullmatch("[a-f0-9]{40,64}", proof["head"])
              and re.fullmatch("[a-f0-9]{7,64}", proof["git_rev"])
              and proof["cycle"] == matrix["cycle"]
              and matrix["git_rev"] == candidate["git_rev"] == proof["git_rev"]
              and proof["head"].startswith(proof["git_rev"])
              and proof["green_id"] == candidate["run_id"]
              and matrix["profile"] == candidate["profile"]
              and matrix["source"] == proof["source"] == battery.source_version()
              and matrix["battery"] == proof["battery"] == battery.battery_version(),
              "Смешаны результаты разных запусков")
    a.verify_matrix(matrix["profile"], matrix["turns"])


def artifacts(green, red, matrix):
    files = [matrix, gate.THRESHOLDS_FILE]
    for folder in (green, red, HYBRID):
        a.require(folder.parent == RUNS and not folder.is_symlink(), "Нужен постоянный каталог")
        files.extend(folder / name for name in ("manifest.json", "metrics.json", "report.md"))
    a.require(all(p.is_file() and not p.is_symlink() and p.resolve() == p for p in files),
              "Отсутствует постоянный файл или найдена ссылка")
    return {str(p.relative_to(ROOT)): release.sha256_of(p) for p in files}


def verify(path, *, before_release=False):
    proof = read(path)
    green, red, matrix = (RUNS / proof[k] for k in ("green", "red", "matrix"))
    a.require(matrix.parent == RUNS and proof["sha256"] == artifacts(green, red, matrix),
              "Изменились файлы приёмки")
    candidate = check_pair(green, red)
    verify_binding(proof, read(matrix), candidate)
    a.require(proof["diff"] == delta(green), "Изменилось сравнение с шагом 9")
    if before_release:
        a.require(not release.git_dirty() and release.git("rev-parse", "HEAD") == proof["head"]
                  and release.checked_run()[0] == candidate, "Сменился кандидат или runs/last")
    print("Смок 110/110, матрица 12/12, 14/14, pytest", proof["passed"], "гейт", proof["green_id"])


def run(red):
    a.require(Path.cwd() == ROOT and not release.git_dirty(), "Нужен чистый кандидат")
    a.require(red.parent == RUNS and not red.is_symlink() and red.resolve() == red,
              "Укажите постоянный каталог отрицательного опыта в runs/")
    head, rev = release.git("rev-parse", "HEAD"), release.git_rev()
    old = gate._validated_run(red)[0]
    verdict = gate.check_thresholds(red, expected_run_id=old["run_id"])
    a.require_hybrid(old["profile"])
    a.require(old["git_rev"] == rev and verdict["verdict"] == "fail" and verdict["metrics"]
              and old["provider"]["model"] == "bank455base",
              "Нет завершённого отрицательного опыта на кандидате")
    cycle = uuid4().hex
    matrix = RUNS / f"matrix-{cycle}.json"
    out = RUNS / f"cycle-{cycle}.json"
    env = dict(os.environ, ACCEPTANCE_CYCLE=cycle, ACCEPTANCE_DIALOGS=str(matrix))
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("EVAL_EXPECTED_RUN_ID", None)
    codes = []

    def step(*args):
        a.require(not release.git_dirty() and release.git("rev-parse", "HEAD") == head, "Смена ревизии")
        result = subprocess.run(args, cwd=ROOT, env=env, text=True, capture_output=True)
        codes.append(result.returncode)
        print(*args, "exit", result.returncode, flush=True)
        a.require(result.returncode == 0, "Остановка приёмки на " + " ".join(args))
        return result.stdout

    ids = smoke_ids(step(sys.executable, "tests/smoke.py"))
    step("make", "acceptance-matrix")
    previous = (RUNS / "last").resolve()
    log = step("make", "gate")
    green = (RUNS / "last").resolve(strict=True)
    candidate, _ = release.checked_run()
    uid = candidate["run_id"]
    a.require(previous != green and f"run_id={uid}" in log, "Гейт не обновил результат")
    hashes = artifacts(green, red, matrix)
    env.pop("ACCEPTANCE_DIALOGS")
    env.pop("ACCEPTANCE_CYCLE")
    env["EVAL_EXPECTED_RUN_ID"] = uid
    tests = step(sys.executable, "-m", "pytest", "-q")
    passed = re.search(r"(\d+) passed", tests)
    a.require(passed and " skipped" not in tests, "Неполный pytest")
    a.save(out, dict(cycle=cycle, git_rev=rev, head=head, smoke_ids=ids, codes=codes,
                     matrix=matrix.name, red=red.name, green=green.name, green_id=uid,
                     sha256=hashes, passed=int(passed[1]), diff=delta(green)))
    verify(out, before_release=True)
    print(out.relative_to(ROOT))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--run", type=Path, help="Каталог красного гейта. Запускает живые проверки")
    modes.add_argument("--verify", type=Path, help="Протокол приёмки без новых запросов")
    modes.add_argument("--before-release", type=Path, help="Сверить также HEAD и runs/last")
    args = parser.parse_args()
    if args.run:
        run(args.run.absolute())
    else:
        verify(args.verify or args.before_release, before_release=bool(args.before_release))
