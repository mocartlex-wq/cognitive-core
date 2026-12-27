"""Actual Chromium layout + pagination on synthetic intercepted responses."""
import mimetypes
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest

ROOT=Path(__file__).parents[1]
SANDBOX=ROOT/"sandbox"


def test_project_pagination_and_running_layout():
    playwright=pytest.importorskip("playwright.sync_api")
    # 520 synthetic cards; the only older-project cards start after page 500.
    tasks=[]
    for i in range(520):
        project="current" if i<500 else "older-project"
        status="running" if i==0 else "queued"
        row={"task_id":str(UUID(int=i+1)),"project":project,"title":f"Task {i}",
             "status":status,"version":1,"updated_at":"2026-01-01T10:00:00+00:00",
             "description":"Fixture", "acceptance":"Check", "next_step":"Work",
             "assigned_agent_id":"fixture-agent","assigned_session_id":"fixture-session",
             "worker":{"agent_id":"fixture-agent","session_id":"fixture-session"} if i==0 else None,
             "attempt_id":str(UUID(int=999)) if i==0 else None,
             "lease_until":"2099-01-01T00:00:00+00:00",
             "execution_context":{"agent_id":"fixture-agent","agent_label":"Fixture worker",
                 "registered_device_label":"Fixture PC","registry_source":"agent_states",
                 "model":None,"environment":None,"session_link":None}}
        tasks.append(row)
    summary={"total":520,"statuses":{"running":1,"queued":519},
             "projects":[{"project":"current","total":500,"statuses":{"running":1,"queued":499}},
                         {"project":"older-project","total":20,"statuses":{"queued":20}}]}
    html=(SANDBOX/"coordination.html").read_text(encoding="utf-8")
    requests=[]
    deny=False

    def serve(route):
        path=urlsplit(route.request.url)
        if path.hostname!="fixture.test":
            return route.abort()
        if path.path=="/coordination":
            return route.fulfill(status=200,content_type="text/html; charset=utf-8",body=html)
        if path.path.startswith("/static/"):
            filename=(SANDBOX/path.path.removeprefix("/static/")).resolve()
            if filename.is_relative_to(SANDBOX.resolve()) and filename.is_file():
                return route.fulfill(status=200,content_type=mimetypes.guess_type(str(filename))[0] or "application/octet-stream",body=filename.read_bytes())
        if path.path=="/coord/tasks":
            if deny:
                return route.fulfill(status=401,json={"detail":"not authorized"})
            query=parse_qs(path.query)
            project=query.get("project",[None])[0]
            offset=int(query.get("cursor",["0"])[0])
            limit=int(query.get("limit",["200"])[0])
            selected=[t for t in tasks if not project or t["project"]==project]
            page=selected[offset:offset+limit]
            result={"tasks":page,"limit":limit,"next_cursor":str(offset+limit) if offset+limit<len(selected) else None}
            if query.get("overview")==["true"] and offset==0:
                result["overview"]=summary
            requests.append((project,offset,limit))
            return route.fulfill(json=result)
        if path.path.startswith("/coord/tasks/"):
            selected=next((t for t in tasks if path.path.endswith(t["task_id"])),None)
            return route.fulfill(status=200 if selected else 404,json=selected or {"detail":"not found"})
        return route.fulfill(status=404,json={"detail":"fixture"})

    with playwright.sync_playwright() as pw:
        try:
            browser=pw.chromium.launch(headless=True, executable_path=os.getenv("COGCORE_BROWSER_EXECUTABLE"))
        except playwright.Error as error:
            if not os.getenv("COGCORE_BROWSER_EXECUTABLE") and "Executable doesn" in str(error):
                pytest.skip("Chromium executable unavailable")
            raise
        try:
            page=browser.new_page(viewport={"width":1920,"height":1080})
            errors=[]
            page.on("pageerror",lambda e: errors.append(str(e)))
            page.route("**/*",serve)
            page.goto("http://fixture.test/coordination")
            page.wait_for_function("document.querySelectorAll('.task-card').length === 520")
            assert (None,0,500) in requests and (None,500,500) in requests
            assert page.locator("#listCount").inner_text()=="520 из 520 доступных"
            assert page.locator("#projectFilter option").filter(has_text="older-project (20)").count()==1
            assert page.locator('button[data-status="queued"] .filter-count').inner_text()=="519"
            assert page.locator(".queue-project-heading").count()==2
            assert page.locator("#detailEnvironment").inner_text().startswith("Fixture PC")
            assert page.locator("#detailModel").inner_text()=="Не определена"
            assert "Не определён" in page.locator("#detailSessionLink").inner_text()

            def check_layout():
                page.wait_for_function("!document.getElementById('executionSection').hidden")
                page.locator("#executionHint").scroll_into_view_if_needed()
                rect=page.evaluate("""() => {
                  const hint=document.getElementById('executionHint');
                  const button=document.getElementById('openSubmit');
                  const box=document.getElementById('executionSection');
                  const panel=document.getElementById('detailPane');
                  const h=hint.getBoundingClientRect(), b=button.getBoundingClientRect(), p=panel.getBoundingClientRect();
                  const style=getComputedStyle(hint);
                  return {hintWidth:h.width, hintHeight:h.height, display:style.display,
                    text:hint.textContent, overlap:h.bottom>b.top+1, inPanel:h.left>=p.left&&h.right<=p.right+1,
                    buttonInPanel:b.left>=p.left&&b.right<=p.right+1,
                    clipped:hint.scrollWidth>hint.clientWidth+1, sectionClipped:box.scrollWidth>box.clientWidth+1,
                    pageOverflow:document.documentElement.scrollWidth>innerWidth+1};
                }""")
                assert "Повтор не создаст дубль" in rect["text"]
                assert rect["display"]=="block" and rect["hintWidth"]>160 and rect["hintHeight"]>12
                assert not any(rect[key] for key in ("overlap","clipped","sectionClipped","pageOverflow")),rect
                assert rect["inPanel"] and rect["buttonInPanel"],rect

            check_layout()
            artifacts=os.getenv("COGCORE_BROWSER_ARTIFACT_DIR")
            if artifacts:
                page.screenshot(path=str(Path(artifacts)/"coordination-wide.png"))
            page.set_viewport_size({"width":390,"height":844})
            page.locator(".task-card").first.click()
            check_layout()
            if artifacts:
                page.screenshot(path=str(Path(artifacts)/"coordination-narrow.png"))
            page.set_viewport_size({"width":1920,"height":1080})
            page.select_option("#projectFilter","older-project")
            page.wait_for_function("document.querySelectorAll('.task-card').length === 20")
            assert page.locator("#listCount").inner_text()=="20 из 20 доступных"
            assert page.locator('button[data-status="queued"] .filter-count').inner_text()=="20"
            assert page.locator('button[data-status="running"] .filter-count').inner_text()=="0"
            assert len(set(page.locator(".task-card").evaluate_all("(nodes)=>nodes.map(x=>x.dataset.taskId)")))==20
            link=page.locator("#detailTaskLink").get_attribute("href")
            assert link.startswith("/coordination?task=")
            page.goto("http://fixture.test/coordination?task="+tasks[-1]["task_id"])
            page.wait_for_function("document.getElementById('detailTitle').textContent === 'Task 519'")
            deny=True
            page.locator("#refreshButton").click()
            page.wait_for_function("document.querySelectorAll('.task-card').length === 0")
            assert page.locator("#detailContent").is_hidden()
            assert "older-project" not in page.locator("#projectFilter").inner_text()
            assert not errors,errors
        finally:
            browser.close()


def _mobile_deep_link_fixture(page, *, denied_status=None):
    """Small synthetic route fixture: the second card is available only by exact GET."""
    listed = {"task_id": str(UUID(int=1001)), "project": "fixture", "title": "Listed task",
        "status": "queued", "version": 1, "updated_at": "2026-01-01T10:00:00+00:00",
        "description": "Fixture", "acceptance": "Check", "next_step": "Work"}
    exact = {**listed, "task_id": str(UUID(int=1002)), "title": "Exact task"}
    html = (SANDBOX / "coordination.html").read_text(encoding="utf-8")
    requests = []

    def serve(route):
        path = urlsplit(route.request.url)
        if path.hostname != "fixture.test":
            return route.abort()
        if path.path == "/coordination":
            return route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)
        if path.path.startswith("/static/"):
            filename = (SANDBOX / path.path.removeprefix("/static/")).resolve()
            if filename.is_relative_to(SANDBOX.resolve()) and filename.is_file():
                return route.fulfill(status=200, content_type=mimetypes.guess_type(str(filename))[0] or "application/octet-stream", body=filename.read_bytes())
        if path.path == "/coord/tasks":
            return route.fulfill(json={"tasks": [listed], "limit": 500, "next_cursor": None,
                "overview": {"total": 1, "statuses": {"queued": 1}, "projects": [{"project": "fixture", "total": 1, "statuses": {"queued": 1}}]}})
        if path.path.startswith("/coord/tasks/"):
            requests.append(path.path)
            if denied_status is not None:
                return route.fulfill(status=denied_status, json={"detail": "fixture denial"})
            if path.path == f"/coord/tasks/{exact['task_id']}":
                return route.fulfill(json=exact)
            return route.fulfill(status=404, json={"detail": "fixture not found"})
        return route.fulfill(status=404, json={"detail": "fixture"})

    page.route("**/*", serve)
    return listed, exact, requests


@pytest.mark.parametrize("route_kind", ["listed", "exact"])
def test_mobile_direct_link_opens_details_and_back_stays_in_queue(route_kind):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(headless=True, executable_path=os.getenv("COGCORE_BROWSER_EXECUTABLE"))
        except playwright.Error as error:
            if not os.getenv("COGCORE_BROWSER_EXECUTABLE") and "Executable doesn" in str(error):
                pytest.skip("Chromium executable unavailable")
            raise
        try:
            page = browser.new_page(viewport={"width": 390, "height": 844})
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            listed, exact, requests = _mobile_deep_link_fixture(page)
            task = listed if route_kind == "listed" else exact
            page.goto("http://fixture.test/coordination?task=" + task["task_id"])
            playwright.expect(page.locator("#detailTitle")).to_have_text(task["title"], use_inner_text=True)
            # Title text alone isn't enough: narrow CSS must expose the details.
            assert page.locator("#detailContent").is_visible()
            assert page.locator("#detailPane").is_visible()
            assert page.locator(".queue").is_hidden()
            assert page.locator("#detailTitle").evaluate("el => document.activeElement === el")
            assert (f"/coord/tasks/{task['task_id']}" in requests) == (route_kind == "exact")
            page.locator("#backToList").click()
            assert page.locator(".queue").is_visible()
            assert page.locator("#detailPane").is_hidden()
            page.locator("#refreshButton").click()
            playwright.expect(page.locator("#refreshButton")).to_be_enabled()
            assert page.locator(".queue").is_visible() and page.locator("#detailPane").is_hidden()
            # CSS desktop split remains usable for a fresh direct link.
            page.set_viewport_size({"width": 1440, "height": 900})
            page.goto("http://fixture.test/coordination?task=" + task["task_id"])
            playwright.expect(page.locator("#detailTitle")).to_have_text(task["title"], use_inner_text=True)
            assert page.locator("#detailPane").is_visible() and page.locator(".queue").is_visible()
            assert not errors, errors
        finally:
            browser.close()


@pytest.mark.parametrize("denied_status", [None, 404, 403, 401], ids=["invalid-id", "not-found", "forbidden", "expired"])
def test_mobile_direct_link_invalid_or_denied_never_opens_details(denied_status):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(headless=True, executable_path=os.getenv("COGCORE_BROWSER_EXECUTABLE"))
        except playwright.Error as error:
            if not os.getenv("COGCORE_BROWSER_EXECUTABLE") and "Executable doesn" in str(error):
                pytest.skip("Chromium executable unavailable")
            raise
        try:
            page = browser.new_page(viewport={"width": 390, "height": 844})
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            _, exact, requests = _mobile_deep_link_fixture(page, denied_status=denied_status)
            task_id = "not-a-uuid" if denied_status is None else exact["task_id"]
            page.goto("http://fixture.test/coordination?task=" + task_id)
            playwright.expect(page.locator("#refreshButton")).to_be_enabled()
            if denied_status is not None:
                playwright.expect(page.locator("#globalBanner")).to_be_visible()
                assert f"/coord/tasks/{task_id}" in requests
            else:
                playwright.expect(page.locator(".task-card")).to_have_count(1)
                assert requests == []
            assert page.locator(".queue").is_visible() and page.locator("#detailPane").is_hidden()
            assert not page.locator("body").evaluate("el => el.classList.contains('detail-open')")
            if denied_status in (401, 403):
                assert page.locator(".task-card").count() == 0
                assert page.locator("#detailContent").is_hidden()
            if denied_status == 401:
                assert "очищены" in page.locator("#globalMessage").inner_text()
                assert "сохранена" not in page.locator("#globalMessage").inner_text()
            assert not errors, errors
        finally:
            browser.close()
