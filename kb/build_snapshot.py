"""Сборка локального снимка из data/kb. Эталон стартера остаётся неизменным."""
from __future__ import annotations

import os

try:
    import httpx2 as httpx
except ImportError:
    import httpx

from kb import snapshot
from kb.snapshot import read_articles

EMBED_MODEL = os.environ.get("EMBED_MODEL", snapshot.GEMMA)
EMBED_URL = os.environ.get("EMBED_URL", "http://127.0.0.1:1234/v1/embeddings")
_defaults = snapshot.PREFIXES.get(EMBED_MODEL, ("", ""))
DOC_PREFIX = os.getenv("EMBED_DOC_PREFIX", _defaults[0])
QUERY_PREFIX = os.getenv("EMBED_QUERY_PREFIX", _defaults[1])


def settings() -> dict:
    return snapshot.profile(EMBED_MODEL, DOC_PREFIX, QUERY_PREFIX, os.getenv("EMBED_REVISION", ""))


def decode(payload: dict, count: int) -> list[list[float]]:
    if not isinstance(payload, dict) or payload.get("model") != EMBED_MODEL:
        raise ValueError("Сервер вернул другую модель эмбеддингов")
    items = payload.get("data")
    if not isinstance(items, list) or not count or len(items) != count:
        raise ValueError("Неполный ответ эмбеддингов")
    if any(not isinstance(item, dict) or type(item.get("index")) is not int for item in items):
        raise ValueError("Нет индекса вектора")
    vectors = []
    for i, item in enumerate(sorted(items, key=lambda x: x["index"])):
        if item["index"] != i:
            raise ValueError("Повтор или пропуск индекса")
        snapshot.validate_vector(item.get("embedding"))
        vectors.append(item["embedding"])
    return vectors


def embed(texts: list[str], *, timeout: float = 120) -> list[list[float]]:
    with httpx.Client(trust_env=False, timeout=timeout) as client:
        response = client.post(EMBED_URL, json={"model": EMBED_MODEL, "input": texts})
        response.raise_for_status()
        return decode(response.json(), len(texts))


def main() -> None:
    config = settings()
    articles = read_articles()
    vectors = embed([DOC_PREFIX + a["title"] + "\n" + a["body"] for a in articles])
    snapshot.publish([{**a, "vector": v} for a, v in zip(articles, vectors, strict=True)], config)
    print(f"ok: {len(articles)} статей, {EMBED_MODEL}, dim={snapshot.DIM} → {snapshot.path().name}")


if __name__ == "__main__":
    main()
