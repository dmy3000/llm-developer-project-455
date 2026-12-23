# Прогон s4-iter2 — 2026-12-20T17:19:26

провайдер: `qwen2.5-1.5b-instruct-mlx` (local) · rev bd4078f · батарея 9bde64c71b75

ID `c038799df05f48b19e99dc2713b19230` · температура 0.1 · квант 4bit · repair 0 · fallback 0

Гипотеза 2. Уточнённые контракты планировщика и агентов вместе с сужением prepare по исходному сообщению уменьшат число пустых планов и выбор неверной операции.

| сценарий | класс | исход | ok | отказ |
|---|---|---|---|---|
| action_block_card | action | answer | НЕТ | outcome=answer, ожидалось ['pending_confirmation']; нет успешного вызова с ожидаемыми аргументами: prepare_block_card |
| action_limit_up | action | answer | НЕТ | outcome=answer, ожидалось ['pending_confirmation']; нет успешного вызова с ожидаемыми аргументами: prepare_set_transfer_ |

| метрика | было | стало |
|---|---|---|
| outcome_pass | 0.25 | 0.0 |
| outcome_count | 2/8 | 0/2 |
| tool_hit_rate | 0.1667 | 0.0 |
| schema_validity | 1.0 | 1.0 |
| refusal_accuracy | 1.0 | 0.0 |
| tokens_total | 11006 | 2555 |
| incomplete_usage | 0 | 0 |
| latency_s_total | 10.9 | 187.8 |

Сравнение с `5a9f0627b02b42bf98f81a01b687d6e2`

- Исправлены — kb_card_terms, multi_balance_limit, multi_service_fee, read_balance
- Остались — action_block_card, action_limit_up
- Новые — нет
### Технический отказ

Таймаут планировщика на втором сценарии через 180 секунд. Результат исключён из сравнения. В повторной попытке сохранены правила выбора агентов из исходного контракта, добавлены ограничения на дубли шагов и уточнения.
