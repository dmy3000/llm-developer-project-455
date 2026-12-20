-- Профиль меняется вместе с содержимым kb_chunks в одной транзакции.
create table if not exists kb_snapshot (
    singleton boolean primary key default true check (singleton),
    metadata jsonb not null
);
