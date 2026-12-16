"""MCP agents discover and consult the ledger. No owner mutation is exposed."""

import json
from uuid import UUID

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder

from app.db.postgres import get_pool
from app.models.team_rules import Opinion, Start, Strict
from app.services import team_rules


class Listing(Strict):
    pass


class History(Strict):
    case_id: UUID
    before: UUID | None = None
    feedback_id: UUID | None = None
    run_id: UUID | None = None


CATALOG = {
    "cognitive_team_rules": (Listing, "Какие командные правила действуют для просмотра схемы и таблицы? " "Найти ситуации и область действия по ключу агента. Начните без ID."),
    "cognitive_resolve_team_rules": (
        Start,
        "Узнать порядок просмотра материалов для конкретного действия. "
        "Получите case_id из cognitive_team_rules. Новый просмотр — новый instance_id. "
        "При ask_owner до вопроса сохраните мнение через cognitive_record_team_rule_opinion "
        "по правилу из assessment.rules и run_id=conflict_id. Затем покажите оба варианта и срока, "
        "свою рекомендацию порядка и срока по цели задачи, когда лучше другой вариант, и owner_url. "
        "Если владелец уже назвал "
        "вариант и срок в чате, передайте их в chat_answer с прежним instance_id. "
        "Отправьте confirmation_url для личного подтверждения. Рекомендация агента не является ответом. "
        "До подтверждения решение ожидает владельца. Проверяйте тот же instance_id без chat_answer. "
        "При resolved примените choice в своей работе.",
    ),
    "cognitive_record_team_rule_opinion": (
        Opinion,
        "Сохранить собственную оценку важности правила 1–10. Возьмите rule_id и rule_version из "
        "снимка assessment.rules, run_id из conflict_id. При ask_owner включите advice: "
        "вариант, срок, обоснование текущей задачей и условие для другого варианта. "
        "Повтор используйте с тем же request_id. Оценка не меняет вес, статус, выбор или срок владельца.",
    ),
    "cognitive_team_rule_history": (
        History,
        "Прочитать действующие веса, решения и последние оценки каждого агента с автором, "
        "версиями и основанием. run_id ограничивает оценки данным просмотром. Отзыв открывается по feedback_id.",
    ),
}
TOOLS = [{"name": name, "description": description, "inputSchema": model.model_json_schema()} for name, (model, description) in CATALOG.items()]


async def dispatch(name, args, owner, agent):
    if not owner:
        return {"_error": "Нужен ключ агента, привязанный к владельцу.", "_status": 403}
    body = CATALOG[name][0].model_validate(args)
    pool = await get_pool()
    try:
        async with pool.acquire() as conn, conn.transaction():
            if name == "cognitive_team_rules":
                data = await team_rules.discover(conn, owner, agent)
            elif name == "cognitive_resolve_team_rules":
                data = await team_rules.resolve(conn, owner, agent, body)
            elif name == "cognitive_record_team_rule_opinion":
                if not agent:
                    raise HTTPException(403, "Нужен подтверждённый ключ агента.")
                data = await team_rules.record_opinion(conn, owner, agent, body)
            elif body.feedback_id:
                await team_rules.locked_case(conn, owner, body.case_id, agent)
                event = await conn.fetchrow("SELECT receipt,created_at FROM team_rule_feedback WHERE case_id=$1 AND id=$2", body.case_id, body.feedback_id)
                if not event:
                    raise HTTPException(404, "Отзыв не найден.")
                data = {**json.loads(event["receipt"]), "created_at": event["created_at"]}
            else:
                data = await team_rules.history(conn, owner, body.case_id, agent, before=body.before, run_id=body.run_id)
    except HTTPException as exc:
        return {"_error": exc.detail, "_status": exc.status_code}
    return jsonable_encoder(data)
