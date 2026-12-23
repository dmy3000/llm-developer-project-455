"""Откат версии: current → прежняя, перезапуск, подтверждение прогоном.

    python -m scripts.rollback v0.1

«Откат — тоже прогон»: rollback переключает current в versions.json,
коммитит переключение и запускает предварительную smoke-батарею.
При ошибке переключение уже
закоммичено, разбирайтесь, почему прежняя версия не зелёная. Статус версии
откат не меняет, его задаёт только release --status. После отката
перезапустите api с порядком провайдеров версии и запустите make verify.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from scripts import release  # noqa: E402
from scripts.release_identity import is_cloud  # noqa: E402

VERSIONS_FILE = ROOT / "versions.json"


def switch(version):
    if not re.fullmatch(r"v\d+\.\d+(?:\.\d+)?", version):
        raise ValueError("Некорректная версия")
    head = release.git("rev-parse", "HEAD")
    if (VERSIONS_FILE.is_symlink() or release.git("status", "--porcelain", "--", "versions.json")
            or VERSIONS_FILE.read_text().strip() != release.git("show", head + ":versions.json")):
        raise ValueError("versions.json расходится с HEAD или индексом")
    data = json.loads(release.git("show", head + ":versions.json"))
    target = data["releases"].get(version)
    if not target:
        raise ValueError("Версия не найдена")
    tag = "refs/tags/" + version
    tagged = json.loads(release.git("show", tag + ":versions.json"))
    if tagged["current"] != version or tagged["releases"][version] != target:
        raise ValueError("Целевая запись не соответствует тегу")
    run = (ROOT / target["run"]).resolve()
    if run.parent != ROOT / "runs" or run.name == "last":
        raise ValueError("Некорректный каталог выпуска")
    manifest = json.loads(release.git("show", tag + ":" + target["run"] + "/manifest.json"))
    cloud = is_cloud(target, manifest)
    if not cloud and data["models"][target["model"]] != tagged["models"][target["model"]]:
        raise ValueError("Модель не соответствует тегу")

    previous = data["current"]
    if version != previous:
        data["current"] = version
        data.setdefault("_rollbacks", []).append({
            "date": datetime.now().isoformat(timespec="seconds"),
            "from": previous,
            "to": version,
        })
        release.commit_registry(data, head, f"Roll back {previous} to {version}")
        print(f"current: {previous} → {version}")
    else:
        print(f"{version} уже current, повторяем проверку")
    return cloud


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("version", help="версия, к которой откатываемся")
    args = parser.parse_args()

    try:
        cloud = switch(args.version)
    except (ValueError, KeyError, TypeError, AttributeError, OSError, subprocess.SubprocessError) as exc:
        reason = str(exc) if type(exc) is ValueError else type(exc).__name__
        state = release.git_state(args.version) if re.fullmatch(r"v[0-9.]+", args.version) else ""
        raise SystemExit(f"Откат остановлен ({reason}). {state}") from exc
    if cloud:
        print("перезапустите api с LLM_PROVIDER_ORDER=cloud,local, затем make verify")
    else:
        print("перезапустите локальный сервер: python -m scripts.launch_local --check")
        print("и api с LLM_PROVIDER_ORDER=local,cloud, затем make verify")

    print("Предварительная smoke-батарея до перезапуска API…")
    import asyncio

    from evals.smoke_battery import main_async as battery_main

    try:
        failed = asyncio.run(battery_main())
    except Exception as exc:
        raise SystemExit(f"current={args.version}, предварительная проверка прервана "
                         f"({type(exc).__name__})") from exc
    if failed == 0:
        print(f"В реестре активна версия {args.version}. Подтвердите откат через make verify после перезапуска API")
        raise SystemExit(0)
    print(f"current={args.version}, предварительная smoke-батарея не пройдена")
    raise SystemExit(1)


if __name__ == "__main__":
    main()
