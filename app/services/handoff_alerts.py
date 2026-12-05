"""Server-owned inbox alerts and durable receipts for the handoff checker."""

import json
from typing import Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, StrictBool, field_validator, model_validator

ALERT_AGENT = "codex-desktop"
ALERT_AUTHOR = "Cognitive Core"
ALERT_CHANNEL = "handoff_alert"

_TEXT = {
    "LOST_REPORT": "Не получен отчёт о передаче задачи.",
    "DUPLICATE": "Обнаружена повторная передача задачи.",
    "UNCLOSED": "Передача задачи осталась незакрытой.",
    "RELAY": "Доставка отчёта не подтверждена. Нужна сверка.",
}


class HandoffAlert(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: UUID
    kind: Literal["LOST_REPORT", "DUPLICATE", "UNCLOSED", "RELAY"]
    turn_id: UUID | None
    training: StrictBool

    @field_validator("event_id", "turn_id")
    @classmethod
    def reject_zero_uuid(cls, value: UUID | None) -> UUID | None:
        if value is not None and value.int == 0:
            raise ValueError("UUID must be nonzero")
        return value

    @model_validator(mode="after")
    def require_turn_for_turn_alerts(self):
        if self.turn_id is None and self.kind != "RELAY":
            raise ValueError("turn_id is required for this alert kind")
        return self


class HandoffReceipt(BaseModel):
    ok: Literal[True] = True
    id: UUID
    training: bool


def has_reserved_sender(payload: dict) -> bool:
    context = payload.get("context")
    return payload.get("from") == ALERT_AUTHOR or (
        isinstance(context, dict) and context.get("via") == ALERT_CHANNEL
    )


async def store_alert(conn, owner_id: UUID, alert: HandoffAlert) -> HandoffReceipt:
    """Write from inside the caller's transaction, including the inbox insert."""
    owner = str(owner_id)
    request = alert.model_dump(mode="json")
    # Serialize both event-id replays and different event IDs for the same turn.
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
        f"cognitive-core:handoff-alert:{owner}",
    )
    existing = await conn.fetchrow(
        """
        SELECT details->>'receipt_id' AS receipt_id, details->>'request' AS request
        FROM l5_audit_log
        WHERE agent_id = $1 AND action = 'event_ingest' AND target_table = $2
          AND target_id = $3 AND details->>'owner_user_id' = $4
        """,
        ALERT_AGENT, ALERT_CHANNEL, alert.event_id, owner,
    )
    if existing is not None:
        if json.loads(existing["request"]) != request:
            raise HTTPException(409, "handoff_alert_event_conflict")
        return HandoffReceipt(id=existing["receipt_id"], training=alert.training)

    audit_id = uuid4()
    receipt_id = audit_id
    if not alert.training:
        previous = None
        if alert.turn_id is not None and alert.kind in {"LOST_REPORT", "RELAY"}:
            previous = await conn.fetchval(
                """
                SELECT details->>'receipt_id' FROM l5_audit_log
                WHERE agent_id = $1 AND action = 'event_ingest' AND target_table = $2
                  AND details->>'owner_user_id' = $3
                  AND details #>> '{request,kind}' IN ('LOST_REPORT', 'RELAY')
                  AND details #>> '{request,training}' = 'false'
                  AND details #>> '{request,turn_id}' = $4
                LIMIT 1
                """,
                ALERT_AGENT, ALERT_CHANNEL, owner, str(alert.turn_id),
            )
        if previous is not None:
            receipt_id = UUID(previous)
        else:
            payload = {
                "from": ALERT_AUTHOR,
                "to": ALERT_AGENT,
                "text": f"{_TEXT[alert.kind]} Событие {alert.event_id}.",
                "context": {"via": ALERT_CHANNEL, "event_id": str(alert.event_id), "kind": alert.kind},
            }
            receipt_id = await conn.fetchval(
                """
                INSERT INTO l1_raw_events (source_agent, domain, raw_payload, owner_user_id, processed_to_l2)
                VALUES ($1, 'agent_inbox', $2::jsonb, $3, true)
                RETURNING id
                """,
                ALERT_AUTHOR, json.dumps(payload, ensure_ascii=False), owner_id,
            )
    details = {"owner_user_id": owner, "request": request, "receipt_id": str(receipt_id)}
    await conn.execute(
        """
        INSERT INTO l5_audit_log (id, agent_id, action, target_table, target_id, details)
        VALUES ($1, $2, 'event_ingest', $3, $4, $5::jsonb)
        """,
        audit_id, ALERT_AGENT, ALERT_CHANNEL, alert.event_id, json.dumps(details),
    )
    return HandoffReceipt(id=receipt_id, training=alert.training)
