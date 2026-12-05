"""Use the PostgreSQL inbox and audit schemas with synthetic identities."""

import asyncio
import os
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest
from fastapi import FastAPI

from app.api import agents_collab, events
from app.security import auth

PATH = "/agents/handoff-alert"


@pytest.fixture
async def alerts(monkeypatch):
    dsn = os.getenv("COGCORE_TEST_DB_URL")
    if not dsn:
        pytest.skip("explicit test PostgreSQL database required")
    schema = f"handoff_test_{uuid4().hex}"
    setup = await asyncpg.connect(dsn)
    await setup.execute(f"CREATE SCHEMA {schema}")
    try:
        for table in ("agent_states", "agent_keys", "l1_raw_events", "l5_audit_log"):
            await setup.execute(f"CREATE TABLE {schema}.{table} (LIKE public.{table} INCLUDING ALL)")
        async with asyncpg.create_pool(dsn, server_settings={"search_path": f"{schema},public"},
                                       min_size=1, max_size=6) as pool:
            owner, outsider = uuid4(), uuid4()
            keys = {kind: uuid4().hex for kind in ("codex", "other", "outsider", "orphan", "revoked", "legacy")}
            await pool.executemany("INSERT INTO agent_states (agent_id, owner_user_id) VALUES ($1, $2)", [
                ("codex-desktop", owner), ("other-agent", owner),
            ])
            await pool.executemany(
                "INSERT INTO agent_keys (api_key, agent_id, owner_user_id, revoked_at) VALUES ($1,$2,$3,$4)", [
                    (keys["codex"], "codex-desktop", owner, None),
                    (keys["other"], "other-agent", owner, None),
                    (keys["outsider"], "codex-desktop", outsider, None),
                    (keys["orphan"], "codex-desktop", None, None),
                    (keys["revoked"], "codex-desktop", owner, datetime.now(timezone.utc)),
                ],
            )

            async def get_pool():
                return pool

            async def check_rate_limit(_agent):
                return True

            async def enforce_event_quota(_request):
                return None

            monkeypatch.setattr(agents_collab, "get_pool", get_pool)
            monkeypatch.setattr(auth, "get_pool", get_pool)
            monkeypatch.setattr(auth.settings, "agent_api_keys", f'{{"codex-desktop":"{keys["legacy"]}"}}')
            monkeypatch.setattr(events, "check_rate_limit", check_rate_limit)
            monkeypatch.setattr(events, "enforce_event_quota", enforce_event_quota)
            app = FastAPI()
            app.include_router(agents_collab.router)
            app.include_router(events.router)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test",
            ) as client:
                yield SimpleNamespace(
                    client=client, pool=pool, keys=keys, headers={"X-API-Key": keys["codex"]}, owner=owner,
                )
    finally:
        await setup.execute(f"DROP SCHEMA {schema} CASCADE")
        await setup.close()


def event(**changes):
    return {"event_id": str(uuid4()), "kind": "LOST_REPORT", "turn_id": str(uuid4()),
            "training": False, **changes}


async def counts(pool):
    return tuple(await pool.fetchrow(
        "SELECT (SELECT count(*) FROM l1_raw_events), (SELECT count(*) FROM l5_audit_log)"
    ))


async def test_requires_existing_owner_bound_codex_key(alerts):
    for kind, status in (
        ("missing", 401), ("legacy", 401), ("revoked", 401), ("other", 403), ("orphan", 403), ("outsider", 403),
    ):
        headers = {} if kind == "missing" else {"X-API-Key": alerts.keys[kind]}
        response = await alerts.client.post(PATH, json=event(), headers=headers)
        assert response.status_code == status, response.text
    assert await counts(alerts.pool) == (0, 0)


async def test_strict_payload_rejects_spoofing_and_coercion(alerts):
    for field in ("event_id", "kind", "turn_id", "training"):
        payload = event()
        del payload[field]
        assert (await alerts.client.post(PATH, json=payload, headers=alerts.headers)).status_code == 422
    for changes in ({"training": "false"}, {"training": 1}, {"kind": "other"}, {"turn_id": "remote-id"},
                    {"event_id": "bad-id"}, {"from": "other"}, {"to": "other-agent"}, {"text": "custom"}):
        response = await alerts.client.post(PATH, json=event(**changes), headers=alerts.headers)
        assert response.status_code == 422, response.text
    assert await counts(alerts.pool) == (0, 0)


async def test_turn_alerts_require_nonzero_ids_in_both_modes(alerts):
    zero = str(UUID(int=0))
    for training in (True, False):
        for kind in ("LOST_REPORT", "DUPLICATE", "UNCLOSED", "RELAY"):
            invalid = [{"event_id": zero}, {"turn_id": zero}]
            if kind != "RELAY":
                invalid.append({"turn_id": None})
            for changes in invalid:
                body = event(kind=kind, training=training, **changes)
                response = await alerts.client.post(PATH, json=body, headers=alerts.headers)
                assert response.status_code == 422, response.text
    assert await counts(alerts.pool) == (0, 0)


async def test_training_is_only_audit_and_cannot_be_promoted_on_retry(alerts):
    training = event(training=True)
    original = await alerts.client.post(PATH, json=training, headers=alerts.headers)
    assert original.status_code == 200
    repeated = await alerts.client.post(PATH, json=training, headers=alerts.headers)
    assert repeated.json() == original.json()
    assert original.json()["training"] is True
    audit = await alerts.pool.fetchrow("SELECT id, target_id FROM l5_audit_log")
    assert str(audit["id"]) == original.json()["id"]
    assert str(audit["target_id"]) == training["event_id"]
    assert await counts(alerts.pool) == (0, 1)
    changed = await alerts.client.post(PATH, json={**training, "training": False}, headers=alerts.headers)
    assert changed.status_code == 409
    inbox = await alerts.client.get("/agents/inbox", headers=alerts.headers)
    assert inbox.json()["count"] == 0
    live_event = event(turn_id=training["turn_id"])
    live = await alerts.client.post(PATH, json=live_event, headers=alerts.headers)
    assert live.status_code == 200
    assert live.json()["training"] is False
    assert live.json()["id"] != original.json()["id"]
    assert await counts(alerts.pool) == (1, 2)
    repeated_turn = await alerts.client.post(PATH, json=event(turn_id=live_event["turn_id"]), headers=alerts.headers)
    assert repeated_turn.status_code == 200
    assert repeated_turn.json() == live.json()
    assert await counts(alerts.pool) == (1, 3)


@pytest.mark.parametrize("second_kind", ("LOST_REPORT", "RELAY"))
async def test_concurrent_retries_and_same_turn_have_one_inbox_message(alerts, second_kind):
    first = event()
    same_turn = event(kind=second_kind, turn_id=first["turn_id"])
    responses = await asyncio.gather(*(
        alerts.client.post(PATH, json=body, headers=alerts.headers) for body in [first, same_turn] * 5
    ))
    assert {response.status_code for response in responses} == {200}
    ids = {response.json()["id"] for response in responses}
    assert len(ids) == 1
    assert await counts(alerts.pool) == (1, 2)
    assert await alerts.pool.fetchval("SELECT owner_user_id FROM l1_raw_events") == alerts.owner
    reply = await alerts.client.get("/agents/inbox", headers=alerts.headers)
    [message] = reply.json()["messages"]
    assert message["from"] == "Cognitive Core"
    assert message["id"] in ids
    source = message["context"]["event_id"]
    assert source in {first["event_id"], same_turn["event_id"]}
    expected_text = {
        "RELAY": "Доставка отчёта не подтверждена. Нужна сверка.",
        "LOST_REPORT": "Не получен отчёт о передаче задачи.",
    }
    assert message["text"] == f"{expected_text[message['context']['kind']]} Событие {source}."
    assert "turn_id" not in message["context"]
    for kind in ("other", "outsider", "orphan", "legacy"):
        other_inbox = await alerts.client.get("/agents/inbox", headers={"X-API-Key": alerts.keys[kind]})
        assert other_inbox.json()["messages"] == []
    collision = await alerts.client.post(PATH, json={**same_turn, "kind": "DUPLICATE"}, headers=alerts.headers)
    assert collision.status_code == 409
    promotion = await alerts.client.post(PATH, json={**first, "training": True}, headers=alerts.headers)
    assert promotion.status_code == 409
    assert await counts(alerts.pool) == (1, 2)


@pytest.mark.parametrize("first_kind,second_kind", (("RELAY", "LOST_REPORT"), ("LOST_REPORT", "RELAY")))
async def test_relay_and_lost_report_share_a_receipt_in_either_order(alerts, first_kind, second_kind):
    turn = str(uuid4())
    training = event(kind=first_kind, turn_id=turn, training=True)
    first = event(kind=first_kind, turn_id=turn)
    second = event(kind=second_kind, turn_id=turn)
    replies = [await alerts.client.post(PATH, json=body, headers=alerts.headers) for body in (training, first, second)]
    assert {reply.status_code for reply in replies} == {200}
    lesson, initial, repeated = (reply.json() for reply in replies)
    assert lesson["id"] != initial["id"]
    assert repeated == initial
    assert await counts(alerts.pool) == (1, 3)
    rows = await alerts.pool.fetch(
        "SELECT target_id::text AS event_id, details->>'receipt_id' AS receipt_id FROM l5_audit_log"
    )
    assert {row["event_id"]: row["receipt_id"] for row in rows} == {
        training["event_id"]: lesson["id"], first["event_id"]: initial["id"], second["event_id"]: initial["id"],
    }


async def test_optional_turn_and_other_kinds_are_deduplicated_by_event_only(alerts):
    bodies = [event(kind="RELAY", turn_id=None), event(kind="RELAY", turn_id=None)]
    turn = str(uuid4())
    bodies += [event(kind=kind, turn_id=turn) for kind in ("RELAY", "DUPLICATE", "UNCLOSED")]
    results = [await alerts.client.post(PATH, json=body, headers=alerts.headers) for body in bodies]
    assert {result.status_code for result in results} == {200}
    assert len({result.json()["id"] for result in results}) == len(bodies)
    assert await counts(alerts.pool) == (len(bodies), len(bodies))


async def test_failed_receipt_rolls_back_inbox_insert(alerts):
    await alerts.pool.execute("ALTER TABLE l5_audit_log ADD CHECK (target_table <> 'handoff_alert')")
    body = event()
    response = await alerts.client.post(PATH, json=body, headers=alerts.headers)
    assert response.status_code == 500
    assert await counts(alerts.pool) == (0, 0)


async def test_other_write_paths_cannot_impersonate_core_alerts(alerts):
    headers = {"X-API-Key": alerts.keys["other"]}
    payload = {"to": "codex-desktop", "text": "ordinary message"}
    for update in ({"from": "Cognitive Core"}, {"context": {"via": "handoff_alert"}}):
        response = await alerts.client.post(
            "/events", json={"source_agent": "other-agent", "domain": "agent_inbox", "payload": payload | update},
            headers=headers,
        )
        assert response.status_code == 403
    response = await alerts.client.post("/agents/message", json=payload | {"context": {"via": "handoff_alert"}},
                                        headers=headers)
    assert response.status_code == 403
    assert await counts(alerts.pool) == (0, 0)
    response = await alerts.client.post("/agents/message", json=payload, headers=headers)
    assert response.status_code == 200
    inbox = await alerts.client.get("/agents/inbox", headers=alerts.headers)
    assert inbox.json()["messages"][0]["from"] == "other-agent"
