"""HTTP and native MCP acceptance against an explicit, isolated live test stack."""
import json
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def actors():
    url = os.getenv("COGCORE_TEST_DB_URL")
    if not url:
        pytest.skip("explicit test DB required")
    asyncpg = pytest.importorskip("asyncpg")
    conn = await asyncpg.connect(url)
    identities = []
    try:
        for _ in range(2):
            token = uuid4().hex
            owner = await conn.fetchval("INSERT INTO accounts(email,email_verified) VALUES($1,true) RETURNING user_id", f"coord_{token}@cogcore.test")
            agent = "coord-test-" + token
            key, sid = "fixture-" + uuid4().hex, uuid4().hex + uuid4().hex
            await conn.execute("INSERT INTO agent_states(agent_id,owner_user_id) VALUES($1,$2)", agent, owner)
            await conn.execute("INSERT INTO agent_keys(api_key,agent_id,owner_user_id) VALUES($1,$2,$3)", key, agent, owner)
            await conn.execute("INSERT INTO sessions(session_id,user_id,expires_at) VALUES($1,$2,$3)", sid, owner, datetime.now(timezone.utc) + timedelta(hours=1))
            identities.append({"owner": owner, "agent": agent, "key": key, "sid": sid})
        yield identities
    finally:
        for identity in identities:
            await conn.execute("DELETE FROM orchestrator_tasks WHERE owner_user_id=$1", identity["owner"])
            await conn.execute("DELETE FROM agent_states WHERE agent_id=$1", identity["agent"])
            await conn.execute("DELETE FROM accounts WHERE user_id=$1", identity["owner"])
        await conn.close()


@pytest.fixture
async def api(actors):
    async with httpx.AsyncClient(base_url=os.getenv("COGCORE_TEST_API_URL", "http://localhost:8000"), timeout=20) as client:
        yield client


def create_body():
    return {"idempotency_key": uuid4().hex, "session_id": "coordinator", "project": "api-test",
            "title": "API acceptance", "description": "Exact description", "acceptance": "Verified by second session", "next_step": "Claim"}


async def test_anonymous_and_cross_owner_access_denied(api, actors):
    assert (await api.get("/coord/tasks")).status_code == 401
    owner, other = actors
    headers = {"X-API-Key": owner["key"]}
    result = await api.post("/coord/tasks", headers=headers, json=create_body())
    assert result.status_code == 201, result.text
    task = result.json()
    tid = task["task_id"]
    forged = {"X-API-Key": other["key"], "X-Owner-User-Id": str(owner["owner"])}
    assert (await api.get(f"/coord/tasks/{tid}", headers=forged)).status_code == 404
    assert (await api.get(f"/coord/tasks/{tid}/history", headers=forged)).status_code == 404
    assert (await api.get("/coord/tasks", headers=forged)).json()["tasks"] == []
    bad_action = {"idempotency_key": uuid4().hex, "session_id": "intruder", "expected_version": 0, "action": "claim"}
    assert (await api.post(f"/coord/tasks/{tid}/actions", headers=forged, json=bad_action)).status_code == 404
    assert (await api.get(f"/coord/tasks/{tid}", headers=headers)).json()["description"] == "Exact description"


async def test_browser_cookie_csrf_and_review_gate(api, actors):
    owner = actors[0]
    api.cookies.set("cogcore_session", owner["sid"])
    body = create_body()
    assert (await api.post("/coord/tasks", json=body)).status_code == 403
    assert (await api.post("/coord/tasks", headers={"Origin": "https://foreign.invalid"}, json=body)).status_code == 403
    origin = str(api.base_url).rstrip("/")
    result = await api.post("/coord/tasks", headers={"Origin": origin}, json=body)
    assert result.status_code == 201, result.text
    task = result.json()
    api.cookies.clear()
    headers = {"X-API-Key": owner["key"]}

    async def act(verb, session="executor", **kw):
        return await api.post(f"/coord/tasks/{task['task_id']}/actions", headers=headers,
                              json={"idempotency_key": uuid4().hex, "expected_version": task["version"],
                                    "session_id": session, "action": verb, **kw})

    task = (await act("claim")).json()
    result = await act("submit", attempt_id=task["attempt_id"], detail="Report", evidence=[{"uri": "qa://report", "description": "report"}])
    assert result.status_code == 200, result.text
    task = result.json()
    assert task["status"] == "review"
    proof = {"verdict": "approve", "detail": "Independent comparison", "evidence": [{"uri": "qa://review", "description": "comparison"}]}
    assert (await act("review", **proof)).status_code == 403
    result = await act("review", session="second-session", **proof)
    assert result.status_code == 200, result.text
    task = result.json()
    assert task["status"] == "verified_done"
    events = (await api.get(f"/coord/tasks/{task['task_id']}/history", headers=headers)).json()
    assert [e["action"] for e in events["events"]] == ["claim", "submit", "review"]


async def test_native_mcp_uses_same_owner_and_contract(api, actors):
    headers = {"X-API-Key": actors[0]["key"]}

    async def mcp(method, params):
        response = await api.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        assert response.status_code == 200, response.text
        data = response.json()
        assert "error" not in data, data
        return data["result"]

    names = {t["name"] for t in (await mcp("tools/list", {}))["tools"]}
    assert {"coord_task_create", "coord_task_list", "coord_task_get", "coord_task_action", "coord_task_history"} <= names
    created = await mcp("tools/call", {"name": "coord_task_create", "arguments": create_body()})
    assert not created["isError"], created
    task = created["structuredContent"]
    got = await mcp("tools/call", {"name": "coord_task_get", "arguments": {"task_id": task["task_id"]}})
    assert got["structuredContent"]["task_id"] == task["task_id"]
    assert json.loads(got["content"][0]["text"])["description"] == "Exact description"
    invalid = await api.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "coord_task_get", "arguments": {"task_id": "../../events"}}})
    assert invalid.json()["error"]["code"] == -32602


async def test_unbound_non_admin_owner_keeps_coordinator_rights_across_sessions(api, actors):
    owner = actors[0]
    asyncpg = pytest.importorskip("asyncpg")
    conn = await asyncpg.connect(os.environ["COGCORE_TEST_DB_URL"])
    new_sid = uuid4().hex + uuid4().hex
    origin = str(api.base_url).rstrip("/")
    try:
        await conn.execute("INSERT INTO sessions(session_id,user_id,expires_at) VALUES($1,$2,$3)",
                           new_sid, owner["owner"], datetime.now(timezone.utc) + timedelta(hours=1))
        api.cookies.set("cogcore_session", owner["sid"])
        body = create_body()
        body["session_id"] = "old-browser-session"
        created = await api.post("/coord/tasks", headers={"Origin": origin}, json=body)
        assert created.status_code == 201, created.text
        task_id = created.json()["task_id"]

        api.cookies.clear()
        api.cookies.set("cogcore_session", new_sid)
        assign = {"idempotency_key": uuid4().hex, "session_id": "new-browser-session", "expected_version": 0,
                  "action": "assign", "assigned_agent_id": "user:new-executor"}
        reassigned = await api.post(f"/coord/tasks/{task_id}/actions", headers={"Origin": origin}, json=assign)
        assert reassigned.status_code == 200, reassigned.text
        assert reassigned.json()["assigned_agent_id"] == "user:new-executor"
    finally:
        api.cookies.clear()
        await conn.execute("DELETE FROM sessions WHERE session_id=$1", new_sid)
        await conn.close()


async def test_bound_browser_executor_only_assigned_tasks_and_revocation(api, actors):
    owner, other = actors
    asyncpg = pytest.importorskip("asyncpg")
    conn = await asyncpg.connect(os.environ["COGCORE_TEST_DB_URL"])
    dot_id, dot_sid = None, uuid4().hex + uuid4().hex
    origin = str(api.base_url).rstrip("/")

    def use(sid):
        api.cookies.clear()
        api.cookies.set("cogcore_session", sid)

    async def create(owner_sid, assigned=None):
        body = create_body()
        if assigned:
            body["assigned_agent_id"] = assigned
        response = await api.post("/coord/tasks", headers={"Origin": origin}, json=body)
        assert response.status_code == 201, response.text
        return response.json()

    try:
        await conn.execute("UPDATE accounts SET is_admin=true WHERE user_id=$1", owner["owner"])
        dot_id = await conn.fetchval("INSERT INTO accounts(email,email_verified) VALUES($1,true) RETURNING user_id", f"dot_{uuid4().hex}@cogcore.test")
        await conn.execute("UPDATE accounts SET queue_owner_id=$1 WHERE user_id=$2", owner["owner"], dot_id)
        await conn.execute("INSERT INTO sessions(session_id,user_id,expires_at) VALUES($1,$2,$3)", dot_sid, dot_id, datetime.now(timezone.utc) + timedelta(hours=1))
        use(owner["sid"])
        task = await create(owner["sid"], f"user:{dot_id}")
        other_task = await create(owner["sid"], "user:someone-else")
        tid = task["task_id"]

        use(other["sid"])
        assert (await api.get(f"/coord/tasks/{tid}")).status_code == 404

        use(dot_sid)
        assert (await api.get(f"/coord/tasks/{tid}")).status_code == 200
        assert (await api.get(f"/coord/tasks/{tid}/history")).status_code == 200
        listed = (await api.get("/coord/tasks")).json()["tasks"]
        assert {item["task_id"] for item in listed} == {tid}
        assert (await api.get(f"/coord/tasks/{other_task['task_id']}")).status_code == 404
        assert (await api.get(f"/coord/tasks/{other_task['task_id']}/history")).status_code == 404
        denied_action = {"idempotency_key": uuid4().hex, "session_id": "dot-cloud", "expected_version": 0, "action": "claim"}
        assert (await api.post(f"/coord/tasks/{other_task['task_id']}/actions", headers={"Origin": origin}, json=denied_action)).status_code == 404
        assert (await api.post("/coord/tasks", headers={"Origin": origin}, json=create_body())).status_code == 403

        claim = {"idempotency_key": uuid4().hex, "session_id": "dot-cloud", "expected_version": 0, "action": "claim"}
        first = await api.post(f"/coord/tasks/{tid}/actions", headers={"Origin": origin}, json=claim)
        assert first.status_code == 200, first.text
        attempt = first.json()
        assert attempt["worker"]["agent_id"] == f"user:{dot_id}"
        replay = await api.post(f"/coord/tasks/{tid}/actions", headers={"Origin": origin}, json=claim)
        assert replay.status_code == 200, replay.text
        assert replay.json()["attempt_id"] == attempt["attempt_id"]
        assert replay.json()["version"] == attempt["version"]

        submit = {"idempotency_key": uuid4().hex, "session_id": "dot-cloud", "expected_version": attempt["version"],
                  "action": "submit", "attempt_id": attempt["attempt_id"], "detail": "DOT-CLOUD-UUID-RESULT",
                  "evidence": [{"uri": "https://example.test/dot-result", "description": "Cloud browser result"}]}
        submitted = await api.post(f"/coord/tasks/{tid}/actions", headers={"Origin": origin}, json=submit)
        assert submitted.status_code == 200, submitted.text
        current = submitted.json()
        assert current["status"] == "review"
        review = {"idempotency_key": uuid4().hex, "session_id": "dot-cloud", "expected_version": current["version"],
                  "action": "review", "verdict": "approve", "detail": "Self review",
                  "evidence": [{"uri": "https://example.test/self-review", "description": "Invalid self review"}]}
        assert (await api.post(f"/coord/tasks/{tid}/actions", headers={"Origin": origin}, json=review)).status_code == 403
        review["idempotency_key"] = uuid4().hex
        review["session_id"] = "dot-other-browser-session"
        assert (await api.post(f"/coord/tasks/{tid}/actions", headers={"Origin": origin}, json=review)).status_code == 403

        use(owner["sid"])
        review["idempotency_key"] = uuid4().hex
        review["session_id"] = "owner-review"
        accepted = await api.post(f"/coord/tasks/{tid}/actions", headers={"Origin": origin}, json=review)
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["status"] == "verified_done"

        assignment_changes = [
            {"assigned_agent_id": "user:someone-else", "assigned_session_id": None},
            {"assigned_agent_id": None, "assigned_session_id": None},
            {"assigned_agent_id": None, "assigned_session_id": "another-dot-session"},
        ]
        for assignment_change in assignment_changes:
            use(owner["sid"])
            reassigned = await create(owner["sid"], f"user:{dot_id}")
            reassigned_id = reassigned["task_id"]
            use(dot_sid)
            reassigned_claim = {"idempotency_key": uuid4().hex, "session_id": "dot-cloud", "expected_version": 0, "action": "claim"}
            claimed = await api.post(f"/coord/tasks/{reassigned_id}/actions", headers={"Origin": origin}, json=reassigned_claim)
            assert claimed.status_code == 200, claimed.text
            use(owner["sid"])
            block = {"idempotency_key": uuid4().hex, "session_id": "owner-block", "expected_version": 1,
                     "action": "block", "detail": "Меняем назначение исполнителя"}
            blocked = await api.post(f"/coord/tasks/{reassigned_id}/actions", headers={"Origin": origin}, json=block)
            assert blocked.status_code == 200, blocked.text
            assign = {"idempotency_key": uuid4().hex, "session_id": "owner-new-session", "expected_version": 2,
                      "action": "assign", **assignment_change}
            assigned = await api.post(f"/coord/tasks/{reassigned_id}/actions", headers={"Origin": origin}, json=assign)
            assert assigned.status_code == 200, assigned.text
            use(dot_sid)
            assert (await api.get(f"/coord/tasks/{reassigned_id}")).status_code == 404
            assert (await api.get(f"/coord/tasks/{reassigned_id}/history")).status_code == 404
            assert reassigned_id not in {item["task_id"] for item in (await api.get("/coord/tasks")).json()["tasks"]}
            stale_worker_action = {"idempotency_key": uuid4().hex, "session_id": "dot-cloud", "expected_version": 3,
                                   "action": "heartbeat", "attempt_id": claimed.json()["attempt_id"]}
            assert (await api.post(f"/coord/tasks/{reassigned_id}/actions", headers={"Origin": origin}, json=stale_worker_action)).status_code == 404

        await conn.execute("UPDATE accounts SET queue_owner_id=NULL WHERE user_id=$1", dot_id)
        use(dot_sid)
        assert (await api.get(f"/coord/tasks/{tid}")).status_code == 404
        assert (await api.get(f"/coord/tasks/{tid}/history")).status_code == 404
        assert (await api.get("/coord/tasks")).json()["tasks"] == []
        denied_action["idempotency_key"] = uuid4().hex
        denied_action["expected_version"] = accepted.json()["version"]
        assert (await api.post(f"/coord/tasks/{tid}/actions", headers={"Origin": origin}, json=denied_action)).status_code == 404
    finally:
        api.cookies.clear()
        if dot_id is not None:
            await conn.execute("DELETE FROM sessions WHERE user_id=$1", dot_id)
            await conn.execute("DELETE FROM accounts WHERE user_id=$1", dot_id)
        await conn.close()
