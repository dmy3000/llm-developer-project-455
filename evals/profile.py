"""Проверка фактического профиля и сопоставимости двух экспериментов."""
import hashlib
import os
from pathlib import Path

from core import config
from evals import runnerlib as rl
from evals.battery import source_version
from inference import PROVIDERS


def profile():
    from inference.guided import _client_config, ENABLED

    local = next((p for p in PROVIDERS if p.name == "local"), None)
    return {
        "source_version": source_version(),
        "providers": [p.describe() for p in PROVIDERS],
        "stack": _client_config()[2] if local else None,
        "endpoint": hashlib.sha256(str(local.client.base_url).encode()).hexdigest() if local else None,
        "temperature": config.LLM_TEMPERATURE,
        "routing_mode": os.getenv("ROUTING_MODE", "off"),
        "guided": ENABLED,
    }


async def verified_profile(c):
    response = await c.get(config.BACKEND_URL + "/api/health", timeout=5)
    response.raise_for_status()
    health = response.json()
    expected = profile()
    if health.get("eval_ready") is not True or health.get("profile") != expected:
        raise rl.InvalidRun("API и раннер используют разные профили или версии кода")
    if expected["stack"] == "lmstudio" and PROVIDERS[0].name == "local":
        # Никогда не передаём заголовок владельца стенда провайдеру модели.
        local = PROVIDERS[0]
        async with rl.client(timeout=10) as client:
            response = await client.get(str(local.client.base_url).rstrip("/").removesuffix("/v1")
                                        + "/api/v0/models")
            response.raise_for_status()
            matches = [m for m in response.json()["data"] if m["id"] == local.model]
            if len(matches) != 1 or not matches[0].get("quantization"):
                raise rl.InvalidRun("Не подтверждён квант модели LM Studio")
            expected["quantization"] = matches[0]["quantization"]
            if matches[0].get("loaded_context_length"):
                expected["num_ctx"] = matches[0]["loaded_context_length"]
    path = os.getenv("LLM_LOCAL_MODEL_PATH")
    if path and PROVIDERS[0].name == "local":
        with Path(path).open("rb") as stream:
            expected["gguf_sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
        ctx = int(os.getenv("LLM_LOCAL_CTX", "16384"))
        if expected.setdefault("num_ctx", ctx) != ctx:
            raise rl.InvalidRun("Контекст загруженной модели отличается от LLM_LOCAL_CTX")
    return expected


def compare(previous, current, expected_id, vary):
    manifest, metrics, rows = previous
    if manifest["run_id"] != expected_id:
        raise rl.InvalidRun("Предшественник не совпадает с заданным run_id")
    old = manifest["profile"]
    changed = {key for key in old.keys() | current.keys() if old.get(key) != current.get(key)}
    changed.discard("source_version")
    if changed != ({vary} if vary else set()):
        raise rl.InvalidRun("Несопоставимые профили эксперимента")
    return {"run_id": expected_id, "metrics_sha256": manifest["metrics_sha256"],
            "tool_calls": sum(row["tool_calls"] for row in rows),
            "metrics": metrics, "failed": sorted(row["id"] for row in rows if not row["ok"])}
