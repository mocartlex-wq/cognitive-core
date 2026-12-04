"""Room-role and single-recipient routing checks against the rooms schema."""

import os
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import httpx
import pytest
from fastapi import FastAPI, Request

from app.api import user


@pytest.fixture
async def room_routes(monkeypatch):
    dsn = os.getenv("COGCORE_TEST_DB_URL")
    if not dsn:
        pytest.skip("COGCORE_TEST_DB_URL is required")
    owner, outsider = str(uuid4()), str(uuid4())
    room, other_room = str(uuid4()), str(uuid4())
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=2)
    app = FastAPI()
    app.include_router(user.router)

    async def require_user(request: Request):
        return SimpleNamespace(
            user_id=outsider if request.headers.get("x-other-fixture-owner") else owner,
            email=f"{owner[:8]}@example.test",
        )

    async def get_pool():
        return pool

    monkeypatch.setattr(user, "require_user", require_user)
    monkeypatch.setattr(user, "get_pool", get_pool)
    try:
        for rid in (room, other_room):
            await pool.execute(
                "INSERT INTO rooms (id, name, created_by, api_key, owner_user_id) "
                "VALUES ($1::uuid, 'Fixture room', $2::text, $3, $2::text::uuid)",
                rid, owner, f"fixture-{rid}",
            )
        await pool.executemany(
            "INSERT INTO room_participants (room_id, agent_id, platform) VALUES ($1::uuid, $2, $3)",
            [
                (room, "qa-principal", "unknown"),
                (room, "qa-reviewer", "unknown"),
                (room, "qa-legacy", "unknown"),
                (room, "qwen", "orchestra-listener"),
                (room, "codex-desktop", "unknown"),
                (room, "kimi-code", "unknown"),
                (other_room, "qa-only-other-room", "unknown"),
                (other_room, "qa-reviewer", "unknown"),
            ],
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            yield client, pool, f"/user/rooms/{room}", f"/user/rooms/{other_room}"
    finally:
        await pool.execute(
            "DELETE FROM l1_raw_events WHERE domain = 'agent_inbox' "
            "AND raw_payload->'context'->>'room_id' = $1", room,
        )
        await pool.execute("DELETE FROM rooms WHERE id IN ($1::uuid, $2::uuid)", room, other_room)
        await pool.close()


@pytest.mark.asyncio
async def test_roles_persist_and_only_owner_can_change_them(room_routes):
    client, _, room, other_room = room_routes
    reviewer_role = room + "/participants/qa-reviewer/role"
    response = await client.patch(reviewer_role, json={"role": "reviewer"})
    assert response.status_code == 200 and response.json()["role"] == "reviewer"
    response = await client.post(room + "/conductor", json={"agent_id": "qa-principal"})
    assert response.status_code == 200
    response = await client.post(room + "/conductor", json={"agent_id": "qa-reviewer"})
    assert response.status_code == 200
    detail = (await client.get(room + "/detail")).json()
    assert detail["conductor_agent_id"] == "qa-reviewer"
    assert {p["agent_id"]: p["role"] for p in detail["participants"]}["qa-reviewer"] == "reviewer"
    detail = (await client.get(other_room + "/detail")).json()
    assert detail["conductor_agent_id"] is None
    assert {p["agent_id"]: p["role"] for p in detail["participants"]}["qa-reviewer"] == "member"

    non_owner = {"x-other-fixture-owner": "yes"}
    response = await client.patch(reviewer_role, json={"role": "executor"}, headers=non_owner)
    assert response.status_code == 403
    response = await client.post(room + "/conductor", json={"agent_id": None}, headers=non_owner)
    assert response.status_code == 403
    response = await client.patch(reviewer_role, json={"role": "owner"})
    assert response.status_code == 422
    response = await client.patch(room + "/participants/qa-only-other-room/role", json={"role": "executor"})
    assert response.status_code == 404
    response = await client.patch(reviewer_role, json={"role": "member"})
    assert response.status_code == 200
    response = await client.post(room + "/conductor", json={"agent_id": None})
    assert response.status_code == 200 and response.json()["conductor_agent_id"] is None
    detail = (await client.get(room + "/detail")).json()
    assert detail["conductor_agent_id"] is None
    assert {p["agent_id"]: p["role"] for p in detail["participants"]}["qa-reviewer"] == "member"


@pytest.mark.asyncio
async def test_webchat_post_uses_one_route_without_copying_the_conductor(room_routes):
    client, pool, room, _ = room_routes
    rid = room.rsplit("/", 1)[1]
    assert (await client.post(room + "/conductor", json={"agent_id": "qa-principal"})).is_success
    posts = [
        ("@qa-reviewer проверь", "qa-reviewer", "inbox"),
        ("сведи итог", "qa-principal", "inbox"),
        ("для ленты", None, "room"),
        ("проверь Qwen", "qwen", "room_listener"),
        ("проверь Codex", "codex-desktop", "room_listener"),
        ("проверь Kimi", "kimi-code", "room_listener"),
    ]
    ids = []
    for message, target, channel in posts:
        response = await client.post(room + "/post", json={"text": message, "target_agent_id": target})
        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["target_agent_id"], body["delivery_channel"]) == (target, channel)
        ids.append(body["message_id"])

    response = await client.post(
        room + "/post", json={"text": "чужой адресат", "target_agent_id": "qa-only-other-room"},
    )
    assert response.status_code == 404
    response = await client.post(
        room + "/post", json={"text": "чужой автор", "target_agent_id": "qa-reviewer"},
        headers={"x-other-fixture-owner": "yes"},
    )
    assert response.status_code == 403
    # Older clients omit the field and still use the text-based bridge.
    response = await client.post(room + "/post", json={"text": "@qa-legacy совместимость"})
    assert response.status_code == 200
    inbox = await pool.fetch(
        "SELECT raw_payload->>'to' AS recipient, raw_payload->'context'->>'message_id' AS message "
        "FROM l1_raw_events WHERE domain = 'agent_inbox' AND raw_payload->'context'->>'room_id' = $1",
        rid,
    )
    assert sorted((row["recipient"], row["message"]) for row in inbox) == [
        ("qa-legacy", None), ("qa-principal", ids[1]), ("qa-reviewer", ids[0]),
    ]
    room_posts = await pool.fetch("SELECT id::text, text FROM room_messages WHERE room_id = $1::uuid", rid)
    assert len(room_posts) == len(posts) + 1
    actual_text = {post["id"]: post["text"] for post in room_posts}
    for index, (message, target, _) in enumerate(posts):
        prefix = f"@{target} " if target and not message.startswith(f"@{target} ") else ""
        assert actual_text[ids[index]] == prefix + message

    reply_id = await pool.fetchval(
        "INSERT INTO room_messages (room_id, from_agent, text, msg_type, parent_id, metadata) "
        "VALUES ($1::uuid, 'kimi-code', 'Ответ', 'message', $2::uuid, "
        "'{\"target_agent_id\":\"qa-reviewer\"}'::jsonb) RETURNING id::text",
        rid, ids[-1],
    )
    detail = await client.get(room + "/detail")
    assert detail.is_success
    by_id = {message["id"]: message for message in detail.json()["messages"]}
    for msg_id, (_, target, _) in zip(ids, posts, strict=True):
        assert by_id[msg_id]["is_owner_message"] is True
        assert by_id[msg_id]["target_agent_id"] == target
    assert by_id[reply_id]["parent_id"] == ids[-1]
    assert by_id[reply_id]["is_owner_message"] is False
    assert "target_agent_id" not in by_id[reply_id]
    assert "target_agent_id" not in by_id[response.json()["message_id"]]
