"""Хранилище генераций. Источник данных заменяется отдельно от банка и аудита."""
from core import capture, db


def record(values: tuple) -> None:
    sql = (
        "insert into llm_calls(trace_id, agent, model, provider, model_version,"
        " input_tokens, output_tokens, latency_ms) values (%s,%s,%s,%s,%s,%s,%s,%s)"
    )
    if capture.active():
        row = db.fetchone(sql + " returning id", values)
        capture.save(row["id"], values)
    else:
        db.execute(sql, values)


def for_trace(trace_id: str) -> list[dict]:
    return db.fetchall(
        "select trace_id, agent, provider, model, model_version, input_tokens, output_tokens, latency_ms from llm_calls"
        " where trace_id=%s order by id", (trace_id,),
    )


def averages() -> dict:
    return db.fetchall(
        "select avg(input_tokens::bigint + output_tokens::bigint) as tok, count(*) as calls,"
        " count(*) filter (where input_tokens is null or output_tokens is null) as incomplete,"
        " count(distinct trace_id) as dialogs from llm_calls where trace_id <> ''"
    )[0]
