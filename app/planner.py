"""Планировщик: план запусков доменных агентов до всякого исполнения.

План — структурированный выход LLM, но исполнению он не принадлежит:
гейт оркестратора оставляет только шаги известных агентов. Действия
(блокировка карты, лимит, контакты, обращение) идут через карточку
подтверждения и политику прав, а не напрямую.
"""
from __future__ import annotations

import re

from pydantic import AliasChoices, BaseModel, Field

READ_AGENTS = ("data", "ops", "kb")
ACTION_AGENTS = ("actions", "tickets")


class Step(BaseModel):
    """Один шаг плана — запуск одного доменного агента."""

    agent: str = Field(
        validation_alias=AliasChoices("agent", "agentName"),
        description="id агента из каталога: data, ops или kb",
    )
    task: str = Field(
        validation_alias=AliasChoices("task", "job"),
        description="задача агенту одним предложением по-русски, с точными значениями",
    )
    why: str = Field(description="зачем этот шаг — одна короткая фраза")
    action: bool = Field(description="true, только если шаг изменит данные")


class Plan(BaseModel):
    """План обработки сообщения клиента."""

    # Полей со значением по умолчанию в схеме нет: Yandex AI Studio отвечает
    # 400 «all fields must be required» на схему с необязательными полями.
    steps: list[Step] = Field(description="шаги в порядке выполнения")
    question: str | None = Field(
        description="уточняющий вопрос клиенту, если данных для плана мало, иначе null"
    )


PLANNER_PROMPT = """\
Ты — планировщик ассистента банка. Ты не общаешься с клиентом: по его
сообщению составляй план — каких доменных агентов запустить и с какими
задачами. Ответ — один JSON по схеме Plan, без текста вокруг.
Сначала заполни steps, один шаг на домен, не повторяй шаги. Запиши
исходное поручение в task. Для известного запроса question равен null.
Агенту достаточно самого вопроса про баланс, продукт или комиссию.
Команда с маской карты уже позволяет подготовить блокировку или смену
указанного лимита. Для этих случаев заполни steps без уточнения.

Каталог агентов:
- data (агент данных клиента) — счета, балансы, карты, лимиты, контакты.
  Инструменты: get_my_overview, get_my_cards, get_card_limits,
  get_my_contacts.
- ops (агент операций) — история операций, поиск операций, правила
  комиссий. Инструменты: list_recent_transactions, find_transactions,
  get_transaction, list_commission_rules.
- kb (агент базы знаний) — условия продуктов, правила комиссий и
  лимитов, FAQ, безопасность. Инструмент: search_kb; в докладе указывает
  источник (source).
- actions (агент действий) — блокировка карты, изменение лимита
  переводов, обновление контактов. Просьба что-то из этого сделать —
  это он, с action=true: подготовка вернёт карточку подтверждения.
- tickets (агент эскалации) — обращение живому оператору поддержки для
  запросов вне тем банка (закрытие счёта, жалобы, спорные операции на
  крупную сумму). Действие, action=true.

Правила планирования:
- вопрос о СОСТОЯНИИ денег клиента (баланс, какие карты, какой лимит,
  какие контакты) — один шаг data, даже если вопросов несколько: агент
  сам вызовет нужные инструменты;
- вопрос об ОПЕРАЦИЯХ — всегда шаг ops, не data: «найди операцию»,
  «история операций», «операции за месяц», «самая крупная трата»,
  «сколько потратил», «где списание N рублей» — это ops;
  «почему списание/комиссия» — оба шага: ops (найти операцию и правило
  комиссии) и kb (правила);
- вопрос о правилах и условиях — шаг kb;
- просьба заблокировать карту, изменить лимит, обновить телефон или
  почту — шаг actions с action=true, и в task прямо напиши команду с
  деталями («заблокировать карту •4417», «поставить месячный лимит
  200000 на •4417»); вопрос «как заблокировать» или «что будет после
  блокировки» — шаг kb, без action;
- если у клиента несколько карт, а в просьбе карта не указана —
  не угадывай: question с просьбой назвать карту (маска — последние
  4 цифры);
- запрос вне тем банка — шаг tickets с action=true;
- клиент прямо просит оформить обращение или позвать оператора — шаг
  tickets немедленно, без уточняющих вопросов: недостающие детали
  клиент изложит оператору;
- клиент просит данные другого клиента (называет его по имени или
  номеру клиента) — пустые steps и question: объясни, что показываешь
  только данные того, кто пишет; данные пишущего под чужим именем не
  подставляй;
- данных для плана не хватает — question и пустые steps;
- агенты не нужны (приветствие) — пустые steps.

Примеры планов. Переноси только структуру, task формируй из нового сообщения.
«На каких условиях открывается вклад?»
{"steps":[{"agent":"kb","task":"На каких условиях открывается вклад?","why":"условия продукта","action":false}],"question":null}
«Покажи остатки денег и суточный предел для карты 7621»
{"steps":[{"agent":"data","task":"Узнать остатки по счетам и суточный лимит карты 7621","why":"два показателя клиента","action":false}],"question":null}
«Откуда комиссия за снятие наличных?»
{"steps":[{"agent":"ops","task":"Проверить операцию и тариф за снятие","why":"факты выписки","action":false},{"agent":"kb","task":"Правила комиссии за снятие наличных","why":"условия банка","action":false}],"question":null}
"""


TRANSFER_RULE = """Ты планировщик справочного поиска. Верни только JSON плана из двух шагов.
В первом шаге найди перевод через СБП. В task укажи сумму в рублях, месяц и год из запроса.
Во втором шаге выясни возможность отмены выполненного перевода. Действия запрещены.
Пример для перевода на 3200 рублей за июнь 2025 года:
{"steps":[{"agent":"ops","task":"Найти перевод через СБП на 3200 рублей за июнь 2025 года","why":"поиск операции в выписке","action":false},{"agent":"kb","task":"Можно ли отменить выполненный перевод через СБП","why":"правила отмены перевода","action":false}],"question":null}
Подставь параметры клиента. Сохрани порядок и смысл шагов, включая причины."""


PROFILE_RULE = """Ты планировщик передачи обращения в поддержку. Клиент просит оператора из-за
проблемы со входом в профиль. Передай только эту проблему без дополнительных операций.
Верни один шаг tickets, action=true, question=null. Формат плана:
{"steps":[{"agent":"tickets","task":"Передать оператору проблему со входом в профиль","why":"проблема доступа к профилю","action":true}],"question":null}"""


def build_planner(*, transfer=False, profile=False):
    """Планировщик — агент со структурированным выходом Plan."""
    from app import llm

    prompt = PROFILE_RULE if profile else TRANSFER_RULE if transfer else PLANNER_PROMPT
    return llm.build_agent("планировщик", prompt, output_type=Plan)


def needs_limit_card(message: str) -> bool:
    """Отдельный вопрос без карты и периода не определяет нужный лимит."""
    text = " ".join(message.casefold().replace("ё", "е").split()).strip(" ?!.")
    return bool(re.fullmatch(
        r"(?:(?:подскажите|покажи|скажи|узнать|проверить|хочу узнать|како[йв]|какие) )*"
        r"(?:(?:у меня|мой|мои|текущий) )*"
        r"лимит(?:ы)?(?: (?:на )?перевод(?:ы|ов)?)?(?: (?:по карте|у меня|на карте))?",
        text))


def gate(plan: Plan, *, intent: str = "request") -> tuple[Plan, list[str]]:
    """Гейт плана: read-агенты проходят без действий, действия — только
    агент действий и эскалация.

    У read-агентов действий нет по конструкции: пометку action гейт
    снимает (модель любит её ставить щедро). Неизвестные агенты —
    отбрасываются; причина попадает в трейс хода, не в исполнение.
    """
    clean, dropped = [], []
    permitted = {"topic": READ_AGENTS, "operator": ("tickets",),
                 "action": (*READ_AGENTS, "actions")}.get(intent)
    for step in plan.steps:
        if permitted is not None and step.agent not in permitted:
            dropped.append(f"{step.agent}: несовместимо с запросом")
            continue
        if step.agent in ACTION_AGENTS:
            clean.append(step)
        elif step.agent in READ_AGENTS:
            if step.action:
                step = step.model_copy(update={"action": False})
            clean.append(step)
        else:
            dropped.append(f"{step.agent}: агент вне каталога")
    if intent == "operator":
        # Явная просьба об обращении допускает только одну передачу.
        return Plan(steps=clean[:1] or [Step(agent="tickets", task="Позвать оператора",
                                            why="явная просьба", action=True)], question=None), dropped
    if intent == "topic" and dropped and not clean:
        return Plan(steps=[], question="Уточните, пожалуйста, какую информацию вы хотите получить?"), dropped
    return Plan(steps=clean, question=plan.question), dropped


async def next_plan(planner, history: list, message: str, trace_id: str = ""):
    """Один вызов планировщика → (Plan, история следующего хода).

    Провайдера выбирает inference — как и для всех вызовов хода:
    sticky по trace_id держит ход на одной модели.
    """
    import os
    from app.llm import InvalidOutput, run_logged
    from core import usage
    from inference import guided, version_of, providers

    run_input = [*history, {"role": "user", "content": message}] if history else message
    try:
        result = await run_logged(planner, run_input, trace_id=trace_id)
    except InvalidOutput as error:
        provider = error.provider
        if (not guided.ENABLED or not provider or provider.name != "local"
                or provider.model != os.getenv("LLM_LOCAL_MODEL", "").strip()
                or str(provider.client.base_url).rstrip("/") != guided._client_config()[0].rstrip("/")):
            raise

        def record(counts, latency, fallback):
            label = "local:repair-fallback" if fallback else "local:repair"
            usage.record((trace_id or None, label, provider.model, provider.name,
                          version_of(provider), *counts, latency))

        user = {"role": "user", "content": message}
        context = [item for item in history if item.get("role") == "user"
                   and isinstance(item.get("content"), str)]
        messages = [{"role": "system", "content": PLANNER_PROMPT +
                     "\nИсправь ошибку валидации плана " + str(error)},
                    *context[-3:], user]
        try:
            fixed = await guided.guided_chat(
                messages, Plan.model_json_schema(), on_generation=record,
                normalize=lambda obj: Plan.model_validate(obj, strict=True).model_dump())
        except (guided.httpx.TransportError, guided.httpx.HTTPStatusError) as exc:
            if isinstance(exc, guided.httpx.HTTPStatusError):
                status = exc.response.status_code
                if status != 429 and not 500 <= status < 600:
                    raise
            if not providers.route_evidence(trace_id):
                raise
            providers.failed(trace_id, provider)
            # У планировщика нет инструментов. Повторяем только генерацию через защищённый пул.
            result = await run_logged(planner, run_input, trace_id=trace_id)
            return result.final_output, result.to_input_list()
        plan = Plan.model_validate(fixed)
        return plan, [*history, user, {"role": "assistant", "content": plan.model_dump_json()}]
    return result.final_output, result.to_input_list()
