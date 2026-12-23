"""Доступность каналов генерации и сообщения клиенту."""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

try:
    import httpx2 as httpx
except ImportError:
    import httpx

NONE_NOTICE = "Сейчас обе модели недоступны. Обращение передано оператору."
LIMITED = "Облако недоступно. Возможности ответа на сложный вопрос ограничены."
RESERVE = "Локальная модель недоступна. Используется защищённый облачный канал."
_cache = {}
_lock = Lock()


def invalidate(provider=None):
    with _lock:
        if provider is None:
            _cache.clear()
        else:
            _cache.pop(_key(provider), None)


def _key(p):
    return p.name, str(p.client.base_url).rstrip("/"), getattr(p, "model", "")


def _probe(p):
    if not getattr(p, "live", lambda: True)():
        return "down"
    key = _key(p)
    with _lock:
        expires, result = _cache.get(key, (0, None))
        if expires > time.monotonic():
            return result
    _, url, model = key
    try:
        # Не отправляем токены чата, заголовки стенда и историю на диагностический URL.
        with httpx.Client(timeout=3, trust_env=False, follow_redirects=False) as c:
            response = c.get(url + "/models")
        status = response.status_code
        if status == 429 or 500 <= status < 600:
            result = "down"
        elif status != 200:
            result = "invalid"
        else:
            rows = response.json()["data"]
            result = "up" if isinstance(rows, list) and any(
                isinstance(row, dict) and row.get("id") and (not model or row["id"] == model)
                for row in rows
            ) else "invalid"
    except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
        result = "down"
    except (httpx.HTTPError, KeyError, ValueError, TypeError):
        result = "invalid"
    with _lock:
        _cache[key] = (time.monotonic() + 20, result)
    return result


def mode_for(states):
    local = states.get("local") == "up"
    cloud = states.get("cloud") == "up"
    if local and cloud:
        return "ok"
    return "local_only" if local else "cloud_only" if cloud else "none"


def check(providers):
    pool = [p for p in providers if p.name in ("local", "cloud")]
    with ThreadPoolExecutor(max_workers=2) as executor:
        states = dict(zip((p.name for p in pool), executor.map(_probe, pool)))
    return {"mode": mode_for(states), "states": states}


def notice_for(mode: str, track: str = "") -> str:
    return {"ok": "", "none": NONE_NOTICE, "cloud_only": RESERVE,
            "local_only": LIMITED if track == "complex" else ""}[mode]
