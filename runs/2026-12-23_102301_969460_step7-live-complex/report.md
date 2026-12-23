# Прогон step7-live-complex — 2026-12-23T10:24:03

провайдер: `qwen3-4b-instruct-2507` (local) · rev d4db802 · батарея 5be824e94350

ID `6dd723fa06bc467485d409ea831afd85` · температура 0.0 · квант Q4_K_M · repair 0 · fallback 0



| сценарий | класс | исход | ok | отказ |
|---|---|---|---|---|
| multi_balance_limit | multi | answer | да |  |
| multi_service_fee | multi | answer | да |  |

| метрика | было | стало |
|---|---|---|
| outcome_pass | — | 1.0 |
| outcome_count | — | 2/2 |
| tool_hit_rate | — | 1.0 |
| schema_validity | — | 1.0 |
| refusal_accuracy | — | 0.0 |
| tokens_total | — | 14817 |
| incomplete_usage | — | 0 |
| latency_s_total | — | 58.2 |
| routing_accuracy | — | 1.0 |
| routing_hits | — | 2 |
| routing_total | — | 2 |
| routing_errors | — | [] |
| router_latency_ms | — | 0 |
| router_tokens | — | 0 |
| routing_sources | — | {'blocked': 0, 'rule': 2, 'model': 0, 'fallback': 0} |
| router_attempts | — | 0 |
| router_eligible | — | 2 |
| router_coverage | — | None |

Режим rule. Верно 2/2.

| сценарий | ожидание | трек | источник | причина | исполнитель |
|---|---|---|---|---|---|
| multi_balance_limit | complex | complex | rule |  | cloud |
| multi_service_fee | complex | complex | rule |  | cloud |