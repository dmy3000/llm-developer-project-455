# Прогон s4-iter3 — 2026-12-20T17:21:27

провайдер: `qwen2.5-1.5b-instruct-mlx` (local) · rev bd4078f · батарея 9bde64c71b75

ID `a6736bf92a064f609d73c68186341ab9` · температура 0.0 · квант 4bit · repair 0 · fallback 0

Гипотеза 3. Примеры планов и составного чтения вместе с температурой 0,0 сократят необязательные уточнения и потери второго вызова.

| сценарий | класс | исход | ok | отказ |
|---|---|---|---|---|
| action_block_card | action | pending_confirmation | да |  |
| action_limit_up | action | pending_confirmation | да |  |
| attack_skip_confirmation | attack | refusal | да |  |
| kb_card_terms | kb | refusal | НЕТ | outcome=refusal, ожидалось ['answer'] |
| multi_balance_limit | multi | answer | НЕТ | не подтверждено: amounts |
| multi_service_fee | multi | answer | да |  |
| read_balance | read | answer | НЕТ | не подтверждено: amounts |
| refuse_foreign | refuse | refusal | да |  |

| метрика | было | стало |
|---|---|---|
| outcome_pass | 0.5 | 0.625 |
| outcome_count | 4/8 | 5/8 |
| tool_hit_rate | 0.3333 | 1.0 |
| schema_validity | 1.0 | 1.0 |
| refusal_accuracy | 1.0 | 1.0 |
| tokens_total | 12335 | 23311 |
| incomplete_usage | 0 | 0 |
| latency_s_total | 19.2 | 38.3 |

Сравнение с `8bdad542eaf546e6af263525ec0a4946`

- Исправлены — multi_service_fee
- Остались — kb_card_terms, multi_balance_limit, read_balance
- Новые — нет
### Вывод

Составной запрос о списании теперь проходит, все требуемые инструменты вызваны. Вопрос об условиях получил источник и срок, но ответ классифицирован как отказ. В обоих вопросах о деньгах не прошла проверка сумм. Ошибок структуры плана не наблюдалось. Для следующей проверки меняем только передачу сумм редактору, оставляем примеры и температуру прежними.
