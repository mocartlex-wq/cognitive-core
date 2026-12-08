import asyncio
import base64
import hashlib
import os
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import httpx
import pytest
from fastapi import FastAPI, Request

from app.api import weekly_report as route
from app.api.auth import EmailRequestBody
from app.services.email_templates import otp_code
from app.services.weekly_report import (
    REPORT_NAVIGATION,
    active_revision,
    approved_report,
    render_report,
    report_policy,
    switch_revision,
)


def markup(body):
    return f'<!doctype html><meta charset="utf-8"><title>Weekly</title>{body}'.encode()


def digest(document):
    return hashlib.sha256(document).hexdigest()


REPORT = markup(
    '<style>p { color: #123; }\r\n</style><p id="total">2</p><script>document.title = "Пример";</script>'
    '<a href="https://example.test/guide" target="_blank" rel="noopener noreferrer">Источник</a>'
)


def test_policy_isolates_the_document_and_hashes_normalized_inline_content():
    policy = report_policy(REPORT)
    for body in ('document.title = "Пример";', "p { color: #123; }\n"):
        expected = base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()
        assert f"'sha256-{expected}'" in policy
    assert "sandbox allow-scripts allow-popups;" in policy
    assert "allow-same-origin" not in policy
    for directive in ("default-src", "connect-src", "form-action", "frame-ancestors", "base-uri", "script-src-attr"):
        assert f"{directive} 'none'" in policy
    approved_report(REPORT, digest(REPORT))
    with pytest.raises(ValueError, match="SHA-256"):
        approved_report(REPORT, "0" * 64)


@pytest.mark.parametrize("before, after", [
    ('<!doctype html><html><head><title>Пример</title></head><body\n class="report">', '<h1>Обзор</h1></body></html>'),
    ('<!doctype html><title>Пример</title>', '<h1>Обзор</h1>'),
    ('<!doctype html><head><template><p>example</p></template></head>', '<h1>Weekly</h1>'),
    ('<!doctype html><template><template><p>inner</p></template><p>outer</p></template>', '<h1>Weekly</h1>'),
    ('<!doctype html><head><template><body>sample</body></template></head><body>', '<h1>Weekly</h1></body>'),
])
def test_exit_link_is_added_before_report_content(before, after):
    document = (before + after).encode()
    page, policy = render_report(document)
    assert page == before + REPORT_NAVIGATION + after
    assert '<a href="/"' in REPORT_NAVIGATION
    assert policy == report_policy(document)


@pytest.mark.parametrize("body", [
    '<form action="/auth/logout"></form>',
    '<iframe src="https://example.test"></iframe>',
    '<base href="https://example.test/">',
    '<meta http-equiv="refresh" content="0;url=https://example.test/">',
    '<script src="https://example.test/script.js"></script>',
    '<link rel="preconnect" href="https://example.test">',
    '<button onclick="doSomething()">example</button>',
    '<template><button onclick="doSomething()">example</button></template>',
    '<img src="https://example.test/image.png">',
    '<a href="javascript:alert(1)" rel="noopener noreferrer" target="_blank">example</a>',
    '<a href="https://example.test" target="_blank">example</a>',
    '<a href="https://example.test" rel="noopener noreferrer opener" target="_blank">example</a>',
    '<a href="https://example.test" target="_blank" rel="noopener noreferrer" ping="/trace">example</a>',
])
def test_report_rejects_active_markup_and_links_without_isolation(body):
    with pytest.raises(ValueError):
        report_policy(markup(body))


def test_login_link_keeps_only_the_weekly_return():
    assert EmailRequestBody(email="sample@example.com", return_to="/weekly").return_to == "/weekly"
    with pytest.raises(ValueError):
        EmailRequestBody(email="sample@example.com", return_to="https://example.test")
    _, plain, html = otp_code(email="sample@example.com", code="123456", return_to="/weekly")
    assert "return=%2Fweekly" in plain and "return=%2Fweekly" in html
    _, plain, html = otp_code(email="sample@example.com", code="123456", return_to="https://example.test")
    assert "return=" not in plain and "return=" not in html


@pytest.fixture
async def owner_browser(monkeypatch):
    owner, other = uuid4(), uuid4()
    reads = []
    identity = {"owner-one": owner, "owner-two": owner, "other-admin": other}
    stored = {"sha256": digest(REPORT), "document": REPORT}

    @asynccontextmanager
    async def acquire():
        yield object()

    async def get_pool():
        return SimpleNamespace(acquire=acquire)

    async def private_owner(conn):
        return owner

    async def verify_session(cookie):
        user = identity.get(cookie)
        return SimpleNamespace(user_id=str(user), is_admin=True) if user else None

    async def active_revision(conn, owner_id, *, content):
        reads.append(owner_id)
        return stored

    monkeypatch.setattr(route, "get_pool", get_pool)
    monkeypatch.setattr(route, "private_owner", private_owner)
    monkeypatch.setattr(route, "verify_session", verify_session)
    monkeypatch.setattr(route, "active_revision", active_revision)
    app = FastAPI()
    app.include_router(route.router)

    @app.get("/")
    async def home(request: Request):
        return {"weekly": await route.can_open_weekly(request)}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test") as client:
        yield SimpleNamespace(client=client, reads=reads, owner=owner, stored=stored)


async def test_report_and_entry_are_limited_to_owner_cookies(owner_browser):
    f = owner_browser
    guest = await f.client.get("/weekly", headers={"X-Session-Id": "owner-one", "X-API-Key": "legacy"})
    assert guest.status_code == 303
    assert guest.headers["Location"] == "/ui/login?return=/weekly"
    assert "no-store" in guest.headers["Cache-Control"]
    assert (await f.client.get("/")).json() == {"weekly": False}
    for sid, report_status in (("other-admin", 404), ("expired", 303), ("owner-one", 200), ("owner-two", 200)):
        f.client.cookies.set("cogcore_session", sid)
        allowed = report_status == 200
        assert (await f.client.get("/")).json() == {"weekly": allowed}
        response = await f.client.get("/weekly")
        assert response.status_code == report_status
        assert "no-store" in response.headers["Cache-Control"]
        if allowed:
            assert response.text.count(REPORT_NAVIGATION) == 1
            assert response.text.replace(REPORT_NAVIGATION, "", 1) == REPORT.decode().replace("\r\n", "\n")
            assert response.headers["X-Weekly-Report-SHA256"] == digest(REPORT)
            assert response.headers["Content-Security-Policy"] == report_policy(REPORT)
            assert response.headers["Referrer-Policy"] == "no-referrer"
        else:
            assert REPORT not in response.content
    assert f.reads == [f.owner, f.owner]


async def test_subresource_and_frames_do_not_get_report_bytes(owner_browser):
    f = owner_browser
    f.client.cookies.set("cogcore_session", "owner-one")
    for mode, dest in (("cors", "empty"), ("navigate", "iframe")):
        response = await f.client.get("/weekly", headers={"Sec-Fetch-Mode": mode, "Sec-Fetch-Dest": dest})
        assert response.status_code == 404
    assert f.reads == []


async def test_stored_checksum_mismatch_fails_closed(owner_browser):
    f = owner_browser
    f.client.cookies.set("cogcore_session", "owner-one")
    f.stored["sha256"] = "0" * 64
    response = await f.client.get("/weekly")
    assert response.status_code == 503
    assert REPORT not in response.content


@pytest.fixture
async def revisions():
    dsn = os.getenv("COGCORE_TEST_DB_URL")
    if not dsn:
        pytest.skip("explicit test PostgreSQL database required")
    schema = f"weekly_test_{uuid4().hex}"
    setup = await asyncpg.connect(dsn)
    try:
        await setup.execute(f"CREATE SCHEMA {schema}")
        await setup.execute(f"CREATE TABLE {schema}.weekly_report_revisions "
                            "(LIKE public.weekly_report_revisions INCLUDING ALL)")
        async with asyncpg.create_pool(dsn, server_settings={"search_path": f"{schema},public"},
                                       min_size=1, max_size=3) as pool:
            yield pool
    finally:
        await setup.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await setup.close()


async def test_atomic_publish_stale_write_protection_and_restore(revisions):
    owner, other = uuid4(), uuid4()
    first, second, third = (markup(f"<p>{text}</p>") for text in ("One", "Two", "Three"))
    async with revisions.acquire() as conn:
        assert await active_revision(conn, owner) is None
        assert await switch_revision(conn, owner, "empty", digest(first), first) == {
            "sha256": digest(first), "previous_sha256": "empty",
        }
        with pytest.raises(ValueError, match="active revision changed"):
            await switch_revision(conn, owner, "empty", digest(second), second)
        with pytest.raises(ValueError, match="different owner"):
            await switch_revision(conn, other, digest(first), digest(second), second)
        assert await active_revision(conn, other, content=True) is None

    async def competing_publish(document):
        async with revisions.acquire() as conn:
            return await switch_revision(conn, owner, digest(first), digest(document), document)

    results = await asyncio.gather(competing_publish(second), competing_publish(third), return_exceptions=True)
    [receipt] = [result for result in results if isinstance(result, dict)]
    [conflict] = [result for result in results if isinstance(result, ValueError)]
    assert "active revision changed" in str(conflict)
    async with revisions.acquire() as conn:
        assert (await active_revision(conn, owner))["sha256"] == receipt["sha256"]
        assert await conn.fetchval("SELECT count(*) FROM weekly_report_revisions") == 2
        await switch_revision(conn, owner, receipt["sha256"], digest(first))
        assert (await active_revision(conn, owner, content=True))["document"] == first
        await switch_revision(conn, owner, digest(first), "empty")
        assert await active_revision(conn, owner) is None
        assert await conn.fetchval("SELECT count(*) FROM weekly_report_revisions") == 2
