-- Старым тикетам идентификатор доставки не нужен.
alter table tickets add column if not exists delivery jsonb;
create unique index if not exists tickets_delivery_once
    on tickets(sub, (delivery->>'key')) where delivery is not null;
create unique index if not exists escalation_success_once
    on audit_log(who, idempotency_key)
    where what = 'escalation' and outcome = 'escalated'
          and idempotency_key like 'ticket:%';
