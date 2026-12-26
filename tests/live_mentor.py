"""Явный запуск на изолированном стенде с недоступными моделями."""
import asyncio
import subprocess
import sys

import pytest

from core import config
from evals import runnerlib as rl
from tests.live_step9 import _check


@pytest.mark.parametrize("order,mode", [
    ("local", "off"), ("cloud", "off"), ("local,cloud", "off"),
    ("local,cloud", "rule"), ("local,cloud", "prompt"),
])
def test_unavailable(monkeypatch, order, mode):
    rl.require_demo()
    monkeypatch.setenv("ROUTING_MODE", mode)
    monkeypatch.setenv("LLM_PROVIDER_ORDER", order)
    monkeypatch.setenv("ANONYMIZE_CLOUD", "1")
    for name in ("LOCAL", "CLOUD"):
        monkeypatch.setenv(f"LLM_{name}_BASE_URL", "http://127.0.0.1:1/v1")
        monkeypatch.setenv(f"LLM_{name}_MODEL", "offline")
        monkeypatch.setenv(f"LLM_{name}_API_KEY", "disabled")

    async def run(api):
        async with rl.client() as client:
            for _ in range(100):
                if api.poll() is not None:
                    raise rl.InvalidRun("Тестовый API не запустился")
                try:
                    response = await client.get(config.BACKEND_URL + "/api/health", timeout=1)
                    if response.is_success:
                        break
                except rl.httpx.ConnectError:
                    pass
                await asyncio.sleep(.1)
            else:
                raise rl.InvalidRun("Тестовый API не готов")
        async with rl.exclusive_client() as c:
            profile = (await c.get(config.BACKEND_URL + "/api/health")).json()["profile"]
            assert profile["routing_mode"] == mode and api.poll() is None
            assert profile["providers"] == [dict(name=n, model="offline") for n in order.split(",")]
            await rl.reset(c)
            try:
                if "," in order:
                    await _check(c)
                else:
                    await _check(c, "Сейчас модель недоступна. Обращение передано оператору.")
            finally:
                await rl.reset(c)

    # Сервер в отдельном процессе. Владелец учебной БД остаётся у раннера.
    api = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host",
                            "127.0.0.1", "--port", str(config.BACKEND_PORT), "--log-level", "warning"])
    try:
        asyncio.run(run(api))
    finally:
        if api.poll() is None:
            api.terminate()
        api.wait(timeout=10)
