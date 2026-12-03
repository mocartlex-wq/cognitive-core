import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api import auth
from app.api import private_access as p


def run(coro):
    return asyncio.run(coro)


def test_public_unchanged(monkeypatch):
    monkeypatch.delenv("COGCORE_PRIVATE_MODE", raising=False)
    assert run(p.allowed("any@example.org"))
    with pytest.raises(HTTPException) as e:
        run(p.owner_only(None))
    assert e.value.status_code == 404


def test_no_email_issued_for_unknown_address(monkeypatch):
    monkeypatch.setenv("COGCORE_PRIVATE_MODE", "1")
    pool = SimpleNamespace(fetchval=AsyncMock(return_value=False))
    monkeypatch.setattr(p, "get_pool", AsyncMock(return_value=pool))
    issue = AsyncMock()
    monkeypatch.setattr(auth, "issue_otp_code", issue)
    assert run(auth.request_email_code(SimpleNamespace(email="guest@example.org"), None))["private"]
    issue.assert_not_called()
    pool.fetchval.return_value = True
    assert run(p.allowed("invited@example.org"))


@pytest.mark.parametrize("path,status", [
    ("/",303), ("/ui/pricing",303), ("/demo/run",403), ("/static/pricing.html",403),
    ("/ui/login",200), ("/health",200), ("/chat",200), ("/mcp",200),
])
def test_private_pages_and_agents(monkeypatch,path,status):
    monkeypatch.setenv("COGCORE_PRIVATE_MODE", "1")
    monkeypatch.setattr(p, "require_user", AsyncMock(side_effect=HTTPException(401)))
    next_handler = AsyncMock(return_value=SimpleNamespace(status_code=200))
    req = SimpleNamespace(url=SimpleNamespace(path=path))
    assert run(p.page_filter(req,next_handler)).status_code == status


def test_admin_must_be_primary_owner(monkeypatch):
    monkeypatch.setenv("COGCORE_PRIVATE_MODE", "1")
    user=SimpleNamespace(is_admin=True,user_id="test")
    pool=SimpleNamespace(fetchval=AsyncMock(return_value=False))
    monkeypatch.setattr(p, "get_pool", AsyncMock(return_value=pool))
    monkeypatch.setattr(p, "require_user", AsyncMock(return_value=user))
    with pytest.raises(HTTPException):
        run(p.owner_only(None))
    pool.fetchval.return_value=True
    assert run(p.owner_only(None)) is pool
    user.is_admin=False
    with pytest.raises(HTTPException):
        run(p.owner_only(None))


def test_foreign_origin_denied_before_database():
    req=SimpleNamespace(headers={"origin":"https://other.invalid","host":"example.org","x-private-access":"edit"})
    with pytest.raises(HTTPException) as e:
        run(p.change_access(None,req))
    assert e.value.status_code==403


def test_legacy_requires_owner_identity_in_addition_to_room(monkeypatch):
    monkeypatch.setenv("COGCORE_PRIVATE_MODE", "1")
    monkeypatch.setattr(p, "require_user", AsyncMock(side_effect=HTTPException(401)))
    req = SimpleNamespace(headers={"x-room-key": "dummy"})
    with pytest.raises(HTTPException):
        run(p.legacy_access(req))
    req.headers["x-api-key"]="fixture"
    pool=SimpleNamespace(fetchval=AsyncMock(return_value=False))
    monkeypatch.setattr(p,"get_pool",AsyncMock(return_value=pool))
    with pytest.raises(HTTPException):
        run(p.legacy_access(req))
    pool.fetchval.return_value=True
    assert run(p.legacy_access(req)).status_code==204
