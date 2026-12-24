from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import Request

from app.api import coord_tasks


def request():
    return Request({"type": "http", "method": "GET", "headers": [], "client": ("test", 1)})


@pytest.mark.asyncio
async def test_bound_browser_executor_uses_owner_queue_without_admin_rights(monkeypatch):
    user_id, owner_id = uuid4(), uuid4()
    actor = SimpleNamespace(user_id=user_id, is_admin=False, queue_owner_id=owner_id)

    async def current_user(_request):
        return actor

    monkeypatch.setattr(coord_tasks, "optional_user", current_user)

    assert await coord_tasks.identity(request()) == (str(owner_id), f"user:{user_id}", False)


@pytest.mark.asyncio
async def test_unbound_browser_account_keeps_private_queue(monkeypatch):
    user_id = uuid4()
    actor = SimpleNamespace(user_id=user_id, is_admin=False, queue_owner_id=None)

    async def current_user(_request):
        return actor

    monkeypatch.setattr(coord_tasks, "optional_user", current_user)

    assert await coord_tasks.identity(request()) == (str(user_id), f"user:{user_id}", True)


@pytest.mark.asyncio
async def test_bound_browser_admin_keeps_coordinator_rights(monkeypatch):
    user_id, owner_id = uuid4(), uuid4()
    actor = SimpleNamespace(user_id=user_id, is_admin=True, queue_owner_id=owner_id)

    async def current_user(_request):
        return actor

    monkeypatch.setattr(coord_tasks, "optional_user", current_user)

    assert await coord_tasks.identity(request()) == (str(owner_id), f"user:{user_id}", True)


def test_task_visibility_is_limited_to_assigned_agent_or_current_worker():
    allowed_by_assignment = {"assigned_agent_id": "user:dot", "worker": None}
    allowed_by_worker = {"status": "running", "assigned_agent_id": None, "worker": {"agent_id": "user:dot"}}
    other_task = {"assigned_agent_id": "user:other", "worker": {"agent_id": "user:other"}}
    unrestricted = {"assigned_agent_id": "user:other", "worker": None}

    assert coord_tasks.task_allowed("user:dot", allowed_by_assignment)
    assert coord_tasks.task_allowed("user:dot", allowed_by_worker)
    assert not coord_tasks.task_allowed("user:dot", other_task)
    assert coord_tasks.task_allowed(None, unrestricted)
