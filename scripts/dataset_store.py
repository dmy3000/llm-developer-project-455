"""Локальная сборка и восстановление комплекта после прерванной публикации."""
import fcntl
import hashlib
import json
import shutil
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

RAW = ("_collected.jsonl", "_generated.jsonl")
FINAL = ("dataset.jsonl", "heldout.jsonl", "stats.json")
FILES = RAW + ("_inputs.json", "sharegpt.json") + FINAL


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                   encoding="utf-8")
    tmp.replace(path)


def receipt(folder, names, battery, teacher):
    return dict(build_id=uuid4().hex, battery_version=battery, teacher=teacher,
                files={name: digest(folder / name) for name in names})


def check(folder, receipt, names, battery):
    if (not receipt["build_id"] or receipt["battery_version"] != battery
            or receipt["files"] != {n: digest(folder / n) for n in names}):
        raise ValueError("Смешаны или повреждены файлы датасета")


def _restore(root):
    journal = root / ".work" / "rollback.json"
    if not journal.exists():
        return
    for name in json.loads(journal.read_text()):
        if name not in FILES:
            raise ValueError("Повреждён журнал публикации")
        backup = journal.parent / "previous" / name
        if backup.exists():
            tmp = journal.parent / "restoring"
            shutil.copyfile(backup, tmp)
            tmp.replace(root / name)
        else:
            (root / name).unlink(missing_ok=True)
    journal.unlink()


@contextmanager
def locked(root):
    work = root / ".work"
    work.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (work / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _restore(root)
        with TemporaryDirectory(dir=work) as folder:
            yield Path(folder)


def publish(root, folder, names):
    work = root / ".work"
    previous = work / "previous"
    previous.mkdir(exist_ok=True)
    for name in names:
        if (root / name).exists():
            shutil.copyfile(root / name, previous / name)
        else:
            (previous / name).unlink(missing_ok=True)
    journal = work / "rollback.json"
    write_json(journal, names)
    try:
        # stats.json переносится последним. До снятия журнала чтение запрещено.
        for name in names:
            if (folder / name).exists():
                (folder / name).replace(root / name)
            else:
                (root / name).unlink(missing_ok=True)
        journal.unlink()
    except BaseException:
        _restore(root)
        raise
