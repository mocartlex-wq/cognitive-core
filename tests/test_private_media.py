import io
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import httpx
import pytest
from fastapi import FastAPI, HTTPException

from app.api import media, private_access
from app.security import session
from app.services import media_access


class FixtureObjectStore:
    def __init__(self):
        self.files = {}
        self.reads = []

    def stat_object(self, bucket, key):
        return SimpleNamespace(size=len(self.files[key]))

    def get_object(self, bucket, key, *, offset=0, length=0):
        self.reads.append((key, offset, length))
        value = self.files[key][offset:offset + length] if length else self.files[key][offset:]
        obj = io.BytesIO(value)
        obj.headers = {"Content-Length": str(len(value))}
        obj.release_conn = lambda: None
        return obj


@pytest.fixture
async def private_media(monkeypatch):
    dsn = os.getenv("COGCORE_TEST_DB_URL")
    if not dsn:
        pytest.skip("COGCORE_TEST_DB_URL is required")
    owner, invited, excluded = [uuid4() for _ in range(3)]
    users = [owner, invited, excluded]
    sessions = {uid: uuid4().hex for uid in users}
    agent = "kimi-media-test-" + uuid4().hex
    valid_key, revoked_key, mismatched_key = [uuid4().hex for _ in range(3)]
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=3)

    async def get_pool():
        return pool

    for module in (media, media_access, private_access, session):
        monkeypatch.setattr(module, "get_pool", get_pool)
    monkeypatch.setenv("COGCORE_PRIVATE_MODE", "1")
    store = FixtureObjectStore()
    monkeypatch.setattr(media, "get_s3", lambda: store)
    media_ids = [uuid4().hex for _ in range(3)]
    try:
        async with pool.acquire() as db:
            await db.execute("""
                CREATE SCHEMA IF NOT EXISTS core_private;
                CREATE TABLE IF NOT EXISTS core_private.permit (email text PRIMARY KEY, primary_owner boolean NOT NULL);
            """)
            for uid in users:
                await db.execute("INSERT INTO accounts (user_id,email,is_admin) VALUES ($1,$2,$3)",
                                 uid, f"{uid}@example.test", uid == owner)
                await db.execute(
                    "INSERT INTO sessions (session_id,user_id,expires_at) VALUES ($1,$2,NOW() + interval '30 days')",
                    sessions[uid], uid,
                )
            for uid in (owner, invited):
                await db.execute("INSERT INTO core_private.permit (email,primary_owner) VALUES ($1,$2)",
                                 f"{uid}@example.test", uid == owner)
            await db.execute("INSERT INTO agent_states (agent_id,owner_user_id) VALUES ($1,$2)", agent, owner)
            await db.execute("INSERT INTO agent_keys (api_key,agent_id,owner_user_id) VALUES ($1,$2,$3)",
                             valid_key, agent, owner)
            await db.execute("INSERT INTO agent_keys (api_key,agent_id,owner_user_id,revoked_at) VALUES ($1,$2,$3,NOW())",
                             revoked_key, agent, owner)
            await db.execute("INSERT INTO agent_keys (api_key,agent_id,owner_user_id) VALUES ($1,$2,$3)",
                             mismatched_key, agent, invited)

        payloads = []
        for uid, mid in zip([owner, invited, None], media_ids):
            key = f"video/{mid}/original.mp4"
            frame = f"video/{mid}/frame_0001.jpg"
            store.files[key], store.files[frame] = b"0123456789", b"fixture-jpeg"
            context = SimpleNamespace(user_id=uid) if uid else media._OwnerCtx()
            payload = {"media_id": mid, "kind": "video", "url": "/api/media/frame/" + key,
                       "frames": [{"url": "/api/media/frame/" + frame}], "transcript": "fixture transcript"}
            await media._save_to_l1(payload, context)
            payloads.append(payload)

        # A regular memory record cannot replace the registered upload.
        await pool.execute(
            """INSERT INTO l1_raw_events (domain,source_agent,owner_user_id,raw_payload)
               VALUES ('media_analysis',$1,$2,$3::jsonb)""",
            agent, invited, json.dumps({**payloads[0], "transcript": "forged"}),
        )
        app = FastAPI()
        app.include_router(media.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
            yield SimpleNamespace(
                cli=client, store=store, media_ids=media_ids, payloads=payloads, pool=pool,
                owner={"Cookie": f"cogcore_session={sessions[owner]}"},
                invited={"Cookie": f"cogcore_session={sessions[invited]}"},
                excluded={"Cookie": f"cogcore_session={sessions[excluded]}"},
                agent={"X-API-Key": valid_key}, bad_keys=[revoked_key, mismatched_key, "unknown"],
                owner_email=f"{owner}@example.test",
            )
    finally:
        async with pool.acquire() as db:
            await db.execute("DELETE FROM l1_raw_events WHERE domain='media_analysis' AND raw_payload->>'media_id'=ANY($1)",
                             media_ids)
            await db.execute("DELETE FROM agent_states WHERE agent_id=$1", agent)
            await db.execute("DELETE FROM core_private.permit WHERE email=ANY($1)",
                             [f"{uid}@example.test" for uid in users])
            await db.execute("DELETE FROM accounts WHERE user_id=ANY($1)", users)
        await pool.close()


async def test_private_media_allows_only_current_file_owner_and_bound_agent(private_media):
    f = private_media
    own, guest, legacy = f.media_ids
    for path in (f"/api/media/info/{own}", f.payloads[0]["url"]):
        assert (await f.cli.get(path)).status_code == 401
        assert (await f.cli.get(path, headers={"X-Room-Key": "not-a-media-credential"})).status_code == 401
        assert (await f.cli.get(path, headers=f.invited)).status_code == 404
        assert (await f.cli.get(path, headers=f.excluded)).status_code == 403
        for key in f.bad_keys:
            assert (await f.cli.get(path, headers={"X-API-Key": key})).status_code == 401
        assert not f.store.reads
    for headers in (f.owner, f.agent):
        info = await f.cli.get(f"/api/media/info/{own}", headers=headers)
        assert info.status_code == 200 and info.json()["transcript"] == "fixture transcript"
        assert info.headers["Cache-Control"] == "private, no-store"
        frame = await f.cli.get(info.json()["frames"][0]["url"], headers=headers)
        assert frame.content == b"fixture-jpeg"
        assert (await f.cli.get(f"/api/media/info/{legacy}", headers=headers)).status_code == 200
        assert (await f.cli.get(f"/api/media/info/{guest}", headers=headers)).status_code == 404
        assert (await f.cli.get(f"/api/media/frame/video/{own}/wrong.jpg", headers=headers)).status_code == 404
    rv = await f.cli.get(f.payloads[1]["url"], headers=f.invited)
    assert rv.content == b"0123456789"
    await f.pool.execute("DELETE FROM core_private.permit WHERE email=$1", f.owner_email)
    assert (await f.cli.get(f.payloads[0]["url"], headers=f.owner)).status_code == 403
    assert (await f.cli.get(f.payloads[0]["url"], headers=f.agent)).status_code == 403


async def test_private_video_ranges_and_downloads(private_media):
    f = private_media
    path = f.payloads[0]["url"]
    for value, span, expected in (("bytes=2-4", "2-4", b"234"),
                                  ("bytes=4-", "4-9", b"456789"),
                                  ("bytes=-3", "7-9", b"789")):
        r = await f.cli.get(path, headers={**f.owner, "Range": value})
        assert r.status_code == 206 and r.headers["Content-Range"] == f"bytes {span}/10"
        assert r.content == expected and r.headers["Content-Type"] == "video/mp4"
        assert r.headers["Cache-Control"] == "private, no-store"
    for invalid in ("bytes=10-", "bytes=8-5", "bytes=-0", "bytes=1-2,4-5"):
        r = await f.cli.get(path, headers={**f.agent, "Range": invalid})
        assert r.status_code == 416 and r.headers["Content-Range"] == "bytes */10"
    r = await f.cli.head(path, headers=f.owner)
    assert r.status_code == 200 and r.headers["Content-Length"] == "10" and r.content == b""
    assert (await f.cli.head(path)).status_code == 401
    assert (await f.cli.get(path, headers=f.agent)).content == b"0123456789"


def test_range_arithmetic():
    assert media._byte_range("bytes=2-100", 10) == (2, 9)
    assert media._byte_range("bytes=-99", 10) == (0, 9)
    with pytest.raises(HTTPException) as exc:
        media._byte_range("bytes=0-", 0)
    assert exc.value.status_code == 416
