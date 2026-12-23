"""Общий контракт записи выпуска для запуска, проверки и отката."""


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
