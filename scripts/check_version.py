"""Проверка «та ли версия отвечает»: чексумма, alias, smoke-батарея.

    python -m scripts.check_version

Четыре вопроса после подъёма:
  1. файл модели тот же?     sha256 GGUF == versions.json
  2. сервер крутит её?       /v1/models содержит ожидаемую модель
  3. поведение то же?        smoke-батарея зелёная
  4. отвечает выпущенная?    llm_calls.model_version вызовов мини-батареи == current
Расхождение llm_calls.model_version с current — инцидент конфигурации.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from core import config  # noqa: E402,F401  — загружает .env, как у бэкенда

try:
    import httpx2 as httpx
except ImportError:  # pragma: no cover
    import httpx

VERSIONS_FILE = ROOT / "versions.json"
FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"[{'ok ' if ok else 'FAIL'}] {name} {detail}")
    if not ok:
        FAILURES.append(name)


def main() -> None:
    FAILURES.clear()
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-battery", action="store_true", help="без smoke-батареи (быстрая проверка)")
    args = parser.parse_args()

    data = json.loads(VERSIONS_FILE.read_text(encoding="utf-8"))
    current = data.get("current", "")
    if not current:
        print("versions.json пуст: выпустите версию (scripts/release.py)")
        raise SystemExit(1)
    release = data["releases"][current]
    print(f"current: {current} ({release.get('model')}, rev {release.get('git_rev')})\n")

    from scripts.release import sha256_of
    from evals.gate import check_thresholds
    from inference import setup_pool

    provider = release["provider"]
    check("active_provider", setup_pool()[0].describe() == provider)
    run = (ROOT / release["run"]).resolve()
    if run.parent != ROOT / "runs" or run.name == "last":
        raise SystemExit("Некорректный каталог выпуска")
    manifest = json.loads((run / "manifest.json").read_bytes())
    check("release_gate", manifest["provider"] == provider
          and manifest["git_rev"] == release["git_rev"]
          and check_thresholds(run, expected_run_id=release["run_id"])["verdict"] == "pass")
    from evals.profile import profile
    check("inference_profile", manifest["inference"] == release["inference"]
          and all(manifest["profile"].get(k) == v for k, v in profile().items()))
    from scripts.release_identity import is_cloud
    try:
        cloud = is_cloud(release, manifest)
    except (ValueError, KeyError, TypeError) as exc:
        raise SystemExit("release_identity: некорректная запись выпуска") from exc
    if cloud:
        print("облачная версия: чексумма файла не применима;")
        print("проверка — гейт на выпущенном прогоне и llm_calls.provider = cloud")
    else:
        # 1. чексумма файла
        model_key = release["model"]
        model = data.get("models", {}).get(model_key, {})
        path_str = model.get("path") or os.environ.get("LLM_LOCAL_MODEL_PATH", "")
        path = Path(path_str)
        if not path.is_file():
            check("model_file_exists", False, str(path))
        else:
            check("sha256_matches", path.suffix.lower() == ".gguf" and path.stat().st_size > 0
                  and sha256_of(path) == model.get("sha256")
                  == manifest["profile"].get("gguf_sha256"), path.name)
        # 2. сервер крутит ожидаемую модель
        base_url = os.environ.get("LLM_LOCAL_BASE_URL", "").rstrip("/")
        try:
            with httpx.Client(trust_env=False, timeout=10) as client:
                r = client.get(f"{base_url}/models")
                r.raise_for_status()
                ids = [m.get("id", "") for m in r.json().get("data", [])]
            check("server_serves_model",
                  model_key == provider["model"] and ids.count(model_key) == 1,
                  model_key)
            if release["launch"]["stack"] == "lmstudio":
                with httpx.Client(trust_env=False, timeout=10) as client:
                    response = client.get(base_url.removesuffix("/v1") + "/api/v0/models")
                    response.raise_for_status()
                    loaded = [m for m in response.json()["data"] if m["id"] == model_key]
                check("loaded_gguf", len(loaded) == 1 and loaded[0].get("state") == "loaded"
                      and loaded[0].get("compatibility_type") == "gguf"
                      and loaded[0].get("quantization") == manifest["profile"].get("quantization")
                      and loaded[0].get("loaded_context_length") == release["launch"]["num_ctx"]
                      == manifest["profile"]["num_ctx"])
        except Exception as e:  # noqa: BLE001 — сервер недоступен тоже результат
            check("server_serves_model", False, type(e).__name__)

    if not FAILURES and not args.skip_battery:
        from evals.smoke_battery import main_async
        from evals.runnerlib import InvalidRun
        try:
            failed = asyncio.run(main_async(expected=(provider, current),
                                            expected_profile=manifest["profile"]))
        except InvalidRun as exc:
            raise SystemExit(f"verify profile / smoke: {exc}") from exc
        check("smoke_battery & llm_calls_model_version", failed == 0, current)
    if FAILURES:
        raise SystemExit("Версия не подтверждена: " + ", ".join(FAILURES))
    if args.skip_battery:
        print("Только предварительная проверка. Запустите make verify для подтверждения.")
    else:
        print(f"check_version: подтверждена версия {current}")


if __name__ == "__main__":
    main()
