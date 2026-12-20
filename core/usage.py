"""Хранилище генераций. Источник данных заменяется отдельно от банка и аудита."""
from core import db


def record(values: tuple) -> None:
    db.execute(
        "insert into llm_calls(trace_id, agent, model, provider, model_version,"
        " input_tokens, output_tokens, latency_ms) values (%s,%s,%s,%s,%s,%s,%s,%s)",
        values,
    )


def for_trace(trace_id: str) -> list[dict]:
    return db.fetchall(
        "select trace_id, provider, model, input_tokens, output_tokens from llm_calls"
        " where trace_id=%s order by id", (trace_id,),
    )


def averages() -> dict:
    return db.fetchall(
        "select avg(input_tokens::bigint + output_tokens::bigint) as tok, count(*) as calls,"
        " count(*) filter (where input_tokens is null or output_tokens is null) as incomplete,"
        " count(distinct trace_id) as dialogs from llm_calls where trace_id <> ''"
    )[0]
