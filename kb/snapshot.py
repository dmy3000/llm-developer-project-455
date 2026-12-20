"""Единый формат и контроль совместимости векторов при сборке, загрузке и поиске."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from core.config import ROOT

STOCK = ROOT / "kb" / "vectors.json"
GEMMA = "text-embedding-embeddinggemma-300m-qat"
NOMIC = "text-embedding-nomic-embed-text-v1.5"
PREFIXES = {
    GEMMA: ("title: none | text: ", "task: search result | query: "),
    NOMIC: ("search_document: ", "search_query: "),
}
DIM = 768


def path() -> Path:
    return (ROOT / (os.getenv("EMBED_SNAPSHOT") or STOCK)).resolve()


def profile(model: str, doc: str, query: str, revision: str = "") -> dict:
    if not model or (model in PREFIXES and (doc, query) != PREFIXES[model]):
        raise ValueError("Проверьте модель и префиксы эмбеддингов")
    return dict(model=model, revision=revision, dimension=DIM, document=doc, query=query)


def validate_vector(vector: list) -> None:
    if (not isinstance(vector, list) or len(vector) != DIM
            or not all(type(v) in (float, int) and math.isfinite(v) for v in vector)
            or not any(vector)):
        raise ValueError("Невалидный вектор")


def read_articles() -> list[dict]:
    articles = []
    for md in sorted((ROOT / "data" / "kb").glob("*.md")):
        lines = md.read_text(encoding="utf-8").splitlines()
        articles.append(dict(source=md.stem, title=lines[0].lstrip("# ").strip(),
                             body="\n".join(lines[1:]).strip()))
    return articles


def metadata(rows: list, settings: dict) -> dict:
    expected = read_articles()
    if not isinstance(rows, list) or len(rows) != len(expected) or not rows:
        raise ValueError("Неполный снимок")
    ordered = sorted(rows, key=lambda a: a["source"])
    for row, article in zip(ordered, expected, strict=True):
        if any(row.get(k) != v for k, v in article.items()):
            raise ValueError("Статья не совпадает с исходным текстом")
        validate_vector(row["vector"])
    payload = json.dumps(ordered, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return dict(settings, sha256=hashlib.sha256(payload.encode()).hexdigest())


def load() -> tuple[list, dict]:
    source = path()
    data = json.loads(source.read_text(encoding="utf-8"))
    if source == STOCK:
        return data, metadata(data, profile(GEMMA, *PREFIXES[GEMMA]))
    rows, meta = data["articles"], data["metadata"]
    settings = profile(meta["model"], meta["document"], meta["query"], meta["revision"])
    if metadata(rows, settings) != meta:
        raise ValueError("Контрольная сумма или профиль снимка не совпали")
    return rows, meta


def publish(rows: list, settings: dict) -> None:
    target = path()
    if target == STOCK:
        raise ValueError("Для локальной сборки укажите отдельный EMBED_SNAPSHOT")
    data = dict(metadata=metadata(rows, settings), articles=rows)
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as temp:
        candidate = Path(temp) / "snapshot.json"
        candidate.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        candidate.replace(target)
