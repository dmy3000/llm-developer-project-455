"""Выпуск модели на проверенном прогоне текущей ревизии."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from core import config  # noqa: E402,F401 — загрузка .env
from evals.gate import check_thresholds  # noqa: E402
from scripts.release_identity import is_cloud  # noqa: E402

VERSIONS_FILE = ROOT / "versions.json"
RUNS_LAST = ROOT / "runs" / "last"


def git(*args: str, index=None) -> str:
    env = dict(os.environ, GIT_INDEX_FILE=str(index)) if index else None
    result = subprocess.run(["git", *args], cwd=ROOT, env=env, capture_output=True, text=True,
                            timeout=60, check=True)
    return result.stdout.strip()


def git_rev() -> str:
    return git("rev-parse", "--short", "HEAD")


def git_dirty() -> bool:
    return bool(git("status", "--porcelain", "--", ".", ":(exclude)runs")
                or git("diff", "--cached", "--name-only"))


def require_hybrid_quality(metrics):
    """Более строгий допуск выпуска без изменения исторических порогов гейта."""
    if (metrics.get("outcome_count") != "10/10" or metrics.get("outcome_pass") != 1
            or metrics.get("routing_total") != 10 or metrics.get("routing_hits") != 10
            or metrics.get("routing_accuracy") != 1 or metrics.get("routing_errors") != []
            or metrics.get("incomplete_usage") != 0):
        raise ValueError("Для выпуска гибрида нужны 10/10 исходов, 10/10 маршрутов и полный учёт токенов")


def run_is_green_and_current() -> tuple[bool, str]:
    """Допуск только по полному прогону. Ошибка чтения тоже запрещает выпуск."""
    try:
        folder = RUNS_LAST.resolve(strict=True)
        manifest = json.loads((folder / "manifest.json").read_bytes())
        rev = git_rev()
        if not rev or rev == "nogit" or manifest.get("git_rev") != rev:
            return False, "Прогон с другой ревизии — выполните make eval"
        result = check_thresholds(folder, expected_run_id=manifest.get("run_id"))
        if result["verdict"] != "pass":
            return False, "Гейт отклонил прогон — проверьте make gate\n" + "\n".join(result["lines"])
        if manifest["profile"]["routing_mode"] != "off":
            try:
                require_hybrid_quality(result["metrics"])
            except ValueError as exc:
                return False, str(exc)
        if RUNS_LAST.resolve(strict=True) != folder:
            return False, "Сменился runs/last — проверьте новый прогон"
        return True, f"Гейт пройден, outcome_pass={result['metrics']['outcome_pass']}"
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, TypeError,
            KeyError, AttributeError) as exc:
        return False, f"Проверьте Git и повторите make eval ({type(exc).__name__})"


def sha256_of(path: Path) -> str:
    """Чтение блоками без загрузки весов целиком в память."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def checked_run():
    folder = RUNS_LAST.resolve(strict=True)
    if (folder.parent != ROOT / "runs" or folder.name == "last"
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", folder.name)):
        raise ValueError("Ожидался каталог полного прогона внутри runs/")
    files = [folder / name for name in ("manifest.json", "metrics.json", "report.md")]
    if any(p.is_symlink() or not p.is_file() for p in files):
        raise ValueError("Отсутствует обычный файл прогона")
    hashes = [sha256_of(p) for p in files]
    ok, reason = run_is_green_and_current()
    if not ok:
        raise ValueError(reason)
    manifest = json.loads(files[0].read_bytes())
    if (folder != RUNS_LAST.resolve(strict=True) or manifest["run"] != folder.name
            or hashes != [sha256_of(p) for p in files]):
        raise ValueError("Прогон изменился при проверке")
    return manifest, {str(p.relative_to(ROOT)): digest for p, digest in zip(files, hashes)}


def release_record(args, data, manifest):
    name = "local" if args.local else "cloud"
    key = os.getenv(f"LLM_{name.upper()}_MODEL", "").strip()
    provider = {"name": name, "model": key}
    if not key or provider != manifest["provider"]:
        raise ValueError("Провайдер или модель не совпадают с прогоном")
    from inference import setup_pool
    from evals.profile import profile

    setup_pool()
    actual = profile()
    if any(manifest["profile"].get(k) != v for k, v in actual.items()):
        raise ValueError("Настройки изменились после прогона")
    mode = actual["routing_mode"]
    if mode != "off" and ("ROUTING_MODE=" + mode) not in args.notes.split():
        raise ValueError("Укажите фактический ROUTING_MODE в --notes")
    from evals.pii_check import verified, notes
    pii = verified(live=True)
    required = [*notes(pii).split(), "ANONYMIZE_CLOUD=1"]
    keys = {x.partition("=")[0] for x in required}
    supplied = [x for x in args.notes.split() if x.partition("=")[0] in keys]
    if (actual["anonymize_cloud"] is not True or manifest["inference"]["pii"] != pii
            or sorted(supplied) != sorted(required)):
        raise ValueError("Укажите подтверждённые режим и метрики PII")
    record = dict(date=datetime.now().isoformat(timespec="seconds"), git_rev=manifest["git_rev"],
                  run="runs/" + manifest["run"], run_id=manifest["run_id"],
                  status=args.status, notes=args.notes, provider=provider,
                  model=key if args.local else "cloud-baseline", inference=manifest["inference"])
    if args.local:
        path = Path(os.environ["LLM_LOCAL_MODEL_PATH"]).resolve(strict=True)
        if not path.is_file() or path.suffix.lower() != ".gguf" or not path.stat().st_size:
            raise ValueError("Укажите непустой GGUF в LLM_LOCAL_MODEL_PATH")
        digest = sha256_of(path)
        if manifest["profile"].get("num_ctx") != int(os.getenv("LLM_LOCAL_CTX", "16384")):
            raise ValueError("Контекст не совпадает с прогоном")
        if manifest["profile"].get("gguf_sha256") != digest:
            raise ValueError("Файл GGUF не соответствует прогону")
        model = dict(file=path.name, path=str(path), sha256=digest, bytes=path.stat().st_size)
        previous = data["models"].get(key)
        if previous is not None:
            if any(previous[k] != model[k] for k in ("sha256", "bytes", "file")):
                raise ValueError("Модель с таким alias уже выпущена с другим файлом")
            # Сохраняем идентичную запись для отката по старому тегу.
            from scripts.release_identity import model_path
            if Path(model_path(previous)).resolve(strict=True) != path:
                raise ValueError("Сервер и реестр используют разные пути GGUF")
        else:
            data["models"][key] = model
        stack = actual["stack"]
        record["launch"] = dict(cmd="llama-server" if stack == "llama.cpp" else stack,
                                stack=stack, args=shlex.split(args.launch_args),
                                num_ctx=manifest["profile"]["num_ctx"])
    is_cloud(record, manifest)
    return record


@contextmanager
def locked_index():
    """Обычный индекс сохраняет в том числе чужие staged-файлы при откате."""
    if os.environ.get("GIT_INDEX_FILE"):
        raise ValueError("Для выпуска нужен штатный индекс Git")
    index = ROOT / git("rev-parse", "--git-path", "index")
    lock = index.with_name(index.name + ".lock")
    stream = lock.open("xb")
    try:
        with stream:
            stream.write(index.read_bytes())
        yield lock
        lock.replace(index)
    except BaseException:
        lock.unlink(missing_ok=True)
        raise


def commit_registry(data, head, message, *, evidence=None, tag=None):
    """Проверяем снимок отдельно. Активируем реестр только после подтверждения Git."""
    payload = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode()
    hashes = {**(evidence or {}), "versions.json": hashlib.sha256(payload).hexdigest()}
    before = VERSIONS_FILE.read_bytes()

    def unchanged():
        if VERSIONS_FILE.is_symlink() or VERSIONS_FILE.read_bytes() != before:
            raise ValueError("Реестр изменился во время операции")
        if evidence and RUNS_LAST.resolve() != ROOT / data["releases"][tag]["run"]:
            raise ValueError("Изменился runs/last")

    with tempfile.TemporaryDirectory(dir=ROOT, prefix=".release-") as work:
        candidate = Path(work) / "versions.json"
        candidate.write_bytes(payload)
        draft = Path(work) / "index"
        with locked_index() as pending:
            if (git("rev-parse", "HEAD") != head or git("status", "--porcelain", "--", "versions.json")
                    or (tag and git("diff", "--cached", "--name-only"))):
                raise ValueError("Изменились HEAD, индекс или реестр")
            git("read-tree", head, index=draft)
            if evidence:
                git("add", "--", *evidence, index=draft)
            blob = git("hash-object", "-w", str(candidate))
            git("update-index", "--add", "--cacheinfo", f"100644,{blob},versions.json", index=draft)
            tree = git("write-tree", index=draft)
            if git("diff", "--name-only", head, tree).splitlines() != sorted(hashes):
                raise ValueError("Неожиданный состав снимка")
            for path, digest in hashes.items():
                content = subprocess.check_output(["git", "show", f"{tree}:{path}"], cwd=ROOT, timeout=10)
                if hashlib.sha256(content).hexdigest() != digest:
                    raise ValueError("Содержимое снимка не совпадает с проверенным прогоном")
            # Обновляем в копии обычного индекса только файлы операции.
            entries = subprocess.check_output(["git", "ls-tree", "-z", tree, "--", *hashes],
                                              cwd=ROOT, timeout=10)
            subprocess.run(["git", "update-index", "-z", "--index-info"], input=entries,
                           cwd=ROOT, env=dict(os.environ, GIT_INDEX_FILE=str(pending)),
                           timeout=10, check=True)
            unchanged()
            if git("rev-parse", "HEAD") != head or git("write-tree", index=draft) != tree:
                raise ValueError("Изменились HEAD или индекс перед коммитом")
            git("commit", "-m", message, index=draft)
            commit = git("rev-parse", "HEAD")
            if git("rev-parse", commit + "^") != head or git("rev-parse", commit + "^{tree}") != tree:
                raise ValueError(f"Проверьте состав коммита {commit}")
            unchanged()
            if tag:
                git("tag", tag, commit)
                if git("rev-parse", "refs/tags/" + tag) != commit:
                    raise ValueError("Не подтверждён тег выпуска")
            unchanged()
            if git("rev-parse", "HEAD") != commit or candidate.read_bytes() != payload:
                raise ValueError("Изменились HEAD или подготовленный реестр")
        unchanged()
        candidate.replace(VERSIONS_FILE)
    return commit


def git_state(version):
    try:
        head = git("rev-parse", "HEAD")
        staged = bool(git("diff", "--cached", "--name-only"))
        tag = git("tag", "--list", "--", version) or "—"
        active = json.loads(VERSIONS_FILE.read_bytes()).get("current")
        return f"HEAD={head}, staged={staged}, tag={tag}, current={active!r}"
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return "Не удалось сверить Git и реестр. Проверьте git status, HEAD, тег и versions.json."


def publish(args):
    version = args.version
    if not re.fullmatch(r"v\d+\.\d+(?:\.\d+)?", version):
        raise ValueError("Ожидалась версия vX.Y или vX.Y.Z")
    if git_dirty():
        raise ValueError("Нужны чистые исходники и пустой индекс Git")
    head = git("rev-parse", "HEAD")
    if VERSIONS_FILE.is_symlink() or not VERSIONS_FILE.is_file():
        raise ValueError("Нужен обычный файл versions.json")
    data = json.loads(VERSIONS_FILE.read_bytes())
    if version in data["releases"] or git("tag", "--list", version):
        raise ValueError("Версия или тег уже существует")
    manifest, evidence = checked_run()
    data["releases"][version] = release_record(args, data, manifest)
    data["current"] = version
    if git_dirty() or git("rev-parse", "HEAD") != head or checked_run() != (manifest, evidence):
        raise ValueError("Изменились исходники, индекс или прогон")
    commit = commit_registry(data, head, f"Release {version} ({args.status})",
                             evidence=evidence, tag=version)
    print(f"Выпущено {version}, тег {commit}, прогон {manifest['run']}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("version")
    parser.add_argument("--local", action="store_true")
    parser.add_argument("--status", choices=("baseline", "candidate", "stable"), default="candidate")
    parser.add_argument("--notes", default="")
    parser.add_argument("--launch-args", default="")
    args = parser.parse_args()
    try:
        publish(args)
    except (ValueError, KeyError, TypeError, AttributeError, OSError, RuntimeError,
            subprocess.SubprocessError) as exc:
        reason = str(exc) if type(exc) is ValueError else type(exc).__name__
        if isinstance(exc, subprocess.CalledProcessError):
            reason += " git " + exc.cmd[1]
        sys.exit(f"Выпуск остановлен ({reason}). {git_state(args.version)}")


if __name__ == "__main__":
    main()
