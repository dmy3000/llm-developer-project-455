"""Postgres контура: соединение и миграции.

    python -m core.db migrate     # применить db/*.sql по порядку

Для учебного стенда — короткоживущие соединения на операцию: просто и
достаточно; в проде здесь был бы пул.
"""
from __future__ import annotations

import os
import re
import sys
from urllib.parse import urlsplit
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from uuid import uuid4
from pathlib import Path

import psycopg

from core import config

DB_DIR = config.ROOT / "db"


def connect() -> psycopg.Connection:
    return psycopg.connect(config.PG_DSN)


def migrate() -> list[str]:
    """Применить db/*.sql по порядку; идемпотентно (create if not exists)."""
    applied = []
    with connect() as conn, conn.cursor() as cur:
        for sql_file in sorted(DB_DIR.glob("*.sql")):
            cur.execute(sql_file.read_text(encoding="utf-8"))
            applied.append(sql_file.name)
        conn.commit()
    return applied


def _plain(row: tuple) -> tuple:
    """numeric → float: значения уходят в JSON-ответы и tool-результаты."""
    from decimal import Decimal

    return tuple(float(x) if isinstance(x, Decimal) else x for x in row)


def fetchall(sql: str, params: tuple = (), *, conn=None) -> list[dict]:
    with (connect() if conn is None else nullcontext(conn)) as session, session.cursor() as cur:
        cur.execute(sql, params)
        cols = [d.name for d in cur.description or []]
        return [dict(zip(cols, _plain(row))) for row in cur.fetchall()]


def fetchone(sql: str, params: tuple = (), *, conn=None) -> dict | None:
    rows = fetchall(sql, params, conn=conn)
    return rows[0] if rows else None


def execute(sql: str, params: tuple = ()) -> None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        conn.commit()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "migrate":
        for name in migrate():
            print(f"ok: {name}")
    else:
        print("usage: python -m core.db migrate")


def eval_owner_present(owner: str, *, conn=None) -> bool:
    """Стенд и API сверяют метку с блокировкой раннера именно в своей БД."""
    return bool(owner and len(owner) == 32 and fetchone(
        "select 1 from pg_locks l join pg_stat_activity a on a.pid=l.pid"
        " where l.locktype='advisory' and l.granted and l.classid=0 and l.objid=455"
        " and l.objsubid=1 and l.database=a.datid and a.datname=current_database()"
        " and a.application_name=%s", ("eval-" + owner,), conn=conn))


class StandBusy(RuntimeError):
    """Стенд занят или право на запись утрачено."""


run_owner = ContextVar("run_owner", default=None)


def demo_target(*, smoke=False):
    """Цель задаётся независимо от строки подключения. Не включаем DSN в ошибки."""
    try:
        uri = urlsplit(config.PG_DSN)
        port = uri.port
    except ValueError:
        raise StandBusy("Некорректный адрес учебной БД") from None
    allowed = {"127.0.0.1:55455/bank455"}
    if smoke:
        allowed.add(f"127.0.0.1:{os.getenv('PG_PORT', '5434')}/bank")
    if "EVAL_DEMO_TARGET" in os.environ:
        allowed = {os.environ["EVAL_DEMO_TARGET"]}
    if (uri.scheme not in ("postgresql", "postgres") or uri.hostname != "127.0.0.1"
            or not port or uri.query or uri.fragment or not re.fullmatch(r"/[A-Za-z0-9_-]+", uri.path)
            or f"{uri.hostname}:{port}{uri.path}" not in allowed
            or os.getenv("PGHOSTADDR", "127.0.0.1") != "127.0.0.1" or os.getenv("PGSERVICE")):
        raise StandBusy("Не подтверждена выделенная учебная база")
    return uri.hostname, port, uri.path[1:]


def _verify_connection(conn, target):
    # Клиент видит опубликованный порт Docker, сервер — внутренний порт контейнера.
    if ((conn.info.hostaddr, conn.info.port, conn.info.dbname) != target
            or conn.execute("select current_database()").fetchone()[0] != target[2]):
        raise StandBusy("Фактическое соединение не соответствует учебной БД")


def _enter_write(conn):
    # 456 исключает смену владельца во время записи, даже при обрыве сессии 455.
    if not conn.execute("select pg_try_advisory_xact_lock(456::bigint)").fetchone()[0]:
        raise StandBusy("Стенд занят записью")


@contextmanager
def own_stand():
    """Сессионная блокировка на весь запуск, включая восстановление стенда."""
    target = demo_target(smoke=True)
    owner = uuid4().hex
    with connect() as conn:
        _verify_connection(conn, target)
        _enter_write(conn)
        conn.execute("select set_config('application_name', %s, false)", ("eval-" + owner,))
        if not conn.execute("select pg_try_advisory_lock(455::bigint)").fetchone()[0]:
            raise StandBusy("Стенд уже занят")
        conn.commit()
        token = run_owner.set(owner)
        try:
            yield owner
        finally:
            run_owner.reset(token)


@contextmanager
def admin_write(owner):
    """Проверка владельца и запись защищены до завершения транзакции."""
    with connect() as conn:
        _enter_write(conn)
        if owner is None:
            allowed = conn.execute("select pg_try_advisory_xact_lock(455::bigint)").fetchone()[0]
        else:
            allowed = eval_owner_present(owner, conn=conn)
        if not allowed:
            raise StandBusy("Нет права на запись в этот стенд")
        yield conn
