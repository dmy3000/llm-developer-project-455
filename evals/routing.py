"""Проверки маршрута по свидетельствам хода. Классификатор здесь не вызывается."""
from inference.router import TARGET


def attach(row, events, calls, mode, expected):
    decisions = [e for e in events if e.get("type") == "routing"]
    if mode == "off":
        if decisions:
            raise ValueError("Лишнее решение при выключенной маршрутизации")
        return
    if len(decisions) != 1 or decisions[0].get("trace_id") != row["trace_id"]:
        raise ValueError("Требуется одно решение на ход")
    decision = decisions[0]["decision"]
    if decision["trace_id"] != row["trace_id"] or decision["mode"] != mode:
        raise ValueError("Чужое решение")
    row.update(route=decision, track_ok=decision["track"] == expected, generations=calls)


def metrics(rows, scenarios, mode):
    if mode == "off":
        if any("route" in r or "track_ok" in r for r in rows):
            raise ValueError("Лишняя метрика маршрутизации")
        return {}
    expected = {s["id"]: s["expect"]["track"] for s in scenarios}
    if (mode not in ("rule", "prompt") or not rows or len(rows) != len(scenarios)
            or len(expected) != len(rows) or set(expected) != {r["id"] for r in rows}
            or len({r["trace_id"] for r in rows}) != len(rows)):
        raise ValueError("Неполное покрытие маршрутов или повтор ID")
    errors = []
    counts = dict(blocked=0, rule=0, model=0, fallback=0)
    for row in rows:
        route = row["route"]
        actual = route["track"]
        wanted = expected[row["id"]]
        allowed = {"rule", "blocked"} if mode == "rule" else {"model", "fallback", "blocked"}
        if (not row["trace_id"] or route["trace_id"] != row["trace_id"] or route["mode"] != mode
                or actual not in TARGET or wanted not in TARGET or route["target"] != TARGET[actual]
                or route["source"] not in allowed or not isinstance(route["reason"], str)
                or bool(route["reason"]) != (route["source"] == "fallback")
                or row["track_ok"] is not (actual == wanted)):
            raise ValueError("Несогласованное решение маршрутизатора")
        counts[route["source"]] += 1
        if actual != wanted:
            errors.append(row["id"])
    classifiers = [c for r in rows for c in r.get("generations", []) if c["agent"] == "local:router"]
    hits = len(rows) - len(errors)
    allowed_count = len(rows) - counts["blocked"]
    return dict(routing_accuracy=round(hits / len(rows), 4), routing_hits=hits,
                routing_total=len(rows), routing_errors=sorted(errors),
                router_latency_ms=sum(c["latency_ms"] for c in classifiers),
                router_tokens=sum((c[k] or 0) for c in classifiers for k in ("input_tokens", "output_tokens")),
                routing_sources=counts, router_attempts=counts["model"] + counts["fallback"],
                router_eligible=allowed_count,
                router_coverage=round(counts["model"] / allowed_count, 4)
                if allowed_count and mode == "prompt" else None)


def verify_calls(row, profile, versions):
    """Проверяем назначение по решению, эталон нужен только для оценки точности."""
    route = row["route"]
    pool = {p["name"]: p["model"] for p in profile["providers"]}
    if (route["failures"] != [] or route["target"] != TARGET[route["track"]]
            or route["mode"] != profile["routing_mode"] or route["trace_id"] != row["trace_id"]):
        raise ValueError("Маршрут изменился или не соответствует профилю")
    calls = row["generations"]
    blocked = row["evidence"]["policy"] in ("guardrail_unsafe", "identity_denied")
    if (blocked != (route["source"] == "blocked") or (blocked and calls)
            or len(calls) != row["llm_calls"]):
        raise ValueError("Неверное число генераций")
    totals, classifiers, workers, tokens = {}, 0, 0, 0
    for call in calls:
        name = call["provider"]
        agent = call["agent"]
        if type(call["latency_ms"]) is not int or call["latency_ms"] < 0:
            raise ValueError("Неверное время вызова")
        if agent == "local:router":
            classifiers += 1
            role = "router"
            expected = profile["router_model"]
            if name != "local" or route["source"] not in ("model", "fallback"):
                raise ValueError("Неожиданный вызов классификатора")
        else:
            role = route["target"]
            expected = pool[role]
            if name != role or not agent.startswith(name + ":"):
                raise ValueError("Исполнитель не соответствует решению")
            if not agent.endswith((":repair", ":repair-fallback")):
                workers += 1
        if (call["trace_id"] != row["trace_id"] or call["model"] != expected
                or call["model_version"] != versions[role]):
            raise ValueError("Подмена вызова или версии модели")
        usage = totals.setdefault(name, dict(input_tokens=0, output_tokens=0, incomplete=0))
        incomplete = False
        for key in ("input_tokens", "output_tokens"):
            n = call[key]
            if n is None:
                incomplete = True
            elif type(n) is not int or not 0 <= n <= 2147483647:
                raise ValueError("Некорректный счётчик токенов")
            else:
                tokens += n
                usage[key] += n
        usage["incomplete"] += int(incomplete)
    if (classifiers > 1 or (route["source"] == "model" and classifiers != 1)
            or (not blocked and not workers) or totals != row["usage_by_provider"]
            or tokens != row["tokens"] or sorted({c["model"] for c in calls}) != row["models"]
            or sorted({c["model_version"] for c in calls}) != row["model_versions"]):
        raise ValueError("Неполный учёт или отсутствует исполнитель")
