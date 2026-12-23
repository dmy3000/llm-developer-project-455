"""Общий контракт записи выпуска для запуска, проверки и отката."""
import os
from pathlib import Path


def model_path(model):
    """Существующий файл из реестра проверяем даже при наличии пути в окружении."""
    recorded = model.get("path")
    if recorded and Path(recorded).exists():
        return recorded
    return os.environ.get("LLM_LOCAL_MODEL_PATH") or recorded or ""


def is_cloud(record, manifest):
    provider = record["provider"]
    alias = provider["model"]
    if (provider != manifest["provider"] or not isinstance(alias, str) or not alias.strip()
            or record["run_id"] != manifest["run_id"] or record["git_rev"] != manifest["git_rev"]
            or record["inference"] != manifest["inference"]):
        raise ValueError("release_identity: запись выпуска расходится с манифестом")
    if provider["name"] == "cloud" and record["model"] == "cloud-baseline":
        return True
    if (provider["name"] == "local" and record["model"] == alias and alias != "cloud-baseline"
            and record["launch"]["stack"] == manifest["profile"]["stack"]
            and record["launch"]["num_ctx"] == manifest["profile"]["num_ctx"]):
        return False
    raise ValueError("release_identity: несовместимые провайдер и модель")
