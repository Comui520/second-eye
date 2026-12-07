from datetime import datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from goodprice.main import build_app
from goodprice.models import Listing, TaskRun


@pytest.fixture
def verification_app(base_settings, session_factory):
    app = build_app(base_settings, session_factory, with_scheduler=False)
    marker = SimpleNamespace(current=None)
    app.state.xianyu_verification_store = SimpleNamespace(verification=lambda: marker.current)
    return TestClient(app), marker


def _marker(stage, target, task_id=None, listing_id=None):
    return SimpleNamespace(token=str(uuid4()), stage=stage, target=target, task_id=task_id,
                           listing_id=listing_id, started_at=datetime(2026, 12, 6, 8),
                           challenge_url="https://example.invalid/?credential=private-challenge-data")


def _element(response, selector):
    assert response.status_code == 200
    return BeautifulSoup(response.text, "html.parser").select_one(selector)


@pytest.mark.parametrize(("runtime_mode", "has_chrome", "shows_download"), [
    ("local", False, True),
    ("local", True, False),
    ("docker", False, False),
])
def test_windows_chromium_settings_link_to_the_official_chrome_download(
    base_settings, session_factory, monkeypatch, runtime_mode, has_chrome, shows_download,
):
    from goodprice.crawler import login

    monkeypatch.setattr(login, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(login.LoginSession, "_system_chrome_available", staticmethod(lambda: has_chrome))
    settings = base_settings.model_copy(update={"runtime_mode": runtime_mode, "enable_novnc": True})
    app = build_app(settings, session_factory, with_scheduler=False)
    account = _element(TestClient(app).get("/settings"), "#login-status")
    link = account.find("a", string="Chrome 官方下载")
    assert (link is not None) == shows_download
    if link:
        assert link["href"] == "https://www.google.com/intl/zh-CN/chrome/"
        assert link["target"] == "_blank" and "noopener" in link["rel"]


def test_banner_polls_for_pause_and_clears_when_verified(verification_app):
    client, marker = verification_app
    initial = _element(client.get("/"), "#xianyu-verification-banner")
    endpoint = initial["hx-get"]
    assert initial["data-ui-state"] == "idle"
    assert client.get(endpoint, params={"pending": False}).status_code == 204

    marker.current = _marker("search", "二手相机")
    response = client.get(endpoint, params={"pending": False})
    paused = _element(response, "#xianyu-verification-banner")
    assert paused["data-ui-state"] == "waiting_verification"
    assert paused.select_one('a[href="/settings#account"]')
    assert response.headers["HX-Trigger-After-Swap"] == "xianyu-verification-changed"
    assert "private-challenge-data" not in response.text and marker.current.token not in response.text
    assert client.get(endpoint, params={"pending": True}).status_code == 204

    marker.current = None
    restarted = _element(client.get(endpoint, params={"pending": True}), "#xianyu-verification-banner")
    assert restarted["data-ui-state"] == "idle" and restarted.select_one("a") is None


def test_account_opens_verification_and_shows_monitoring_resume(verification_app):
    client, marker = verification_app
    state = client.app.state
    state.settings_service.set_many({"xianyu_cookie": "private-fixture-cookie"})
    marker.current = _marker("detail", "12345")

    class LoginWindow:
        verification_status = False
        phase = "idle"

        def status(self):
            return self.phase, "正在等待人工验证"

        def start(self):
            self.verification_status = True
            self.phase = "running"

    login = LoginWindow()
    state.login_session = login
    page = client.get("/settings")
    account = _element(page, "#login-status")
    form = account.select_one('form[action="/settings/login"]')
    assert "打开闲鱼验证窗口" in form.get_text() and "12345" in account.get_text()
    assert "读取商品详情" in account.get_text()
    assert all(secret not in page.text for secret in (
        "private-fixture-cookie", "private-challenge-data", marker.current.token,
    ))
    response = client.post(form["action"], follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"].endswith("#account")
    progress = _element(client.get("/settings/login-status"), "#login-status")
    assert progress.select_one('form[action="/settings/login"] button').has_attr("disabled")
    assert "正在等待人工验证" in progress.get_text()

    marker.current = None
    login.phase = "success"
    completed = _element(client.get("/settings/login-status"), "#login-status")
    assert "监控已恢复" in completed.get_text()
    assert completed.select_one('a[href="/tasks"]')
    assert completed.select_one('a[href="/?guide=1#first-run"]') is None


def test_search_progress_keeps_the_original_run_and_persisted_results(verification_app, session_factory):
    client, marker = verification_app
    task = client.app.state.task_service.create_task({"keyword": "相机"})
    assert client.post(f"/tasks/{task.id}/run", follow_redirects=False).status_code == 303
    with session_factory() as session:
        run = session.query(TaskRun).filter_by(task_id=task.id).one()
        listing = Listing(platform="xianyu", external_id="12345", task_id=task.id,
                          title="已采集的相机", price=100, url="https://example.invalid/item")
        session.add(listing)
        session.flush()
        run.state = "active"
        run.cursor = {"newly_discovered_ids": [listing.id]}
        session.commit()
    marker.current = _marker("detail", listing.external_id, task.id, listing.id)
    path = f"/tasks/progress?task_id={task.id}"
    paused = _element(client.get(path), "#progress-card")
    assert paused["data-ui-state"] == "waiting_verification" and paused.has_attr("hx-get")
    assert paused.select_one('a[href="/settings#account"]')
    assert "已采集的相机" in paused.get_text()

    marker.current = None
    resumed = _element(client.get(path), "#progress-card")
    assert resumed["data-ui-state"] == "active" and "已采集的相机" in resumed.get_text()
    with session_factory() as session:
        assert session.query(TaskRun).filter_by(task_id=task.id).one().id == run.id


def test_reanalysis_submitted_during_pause_waits_for_verification(verification_app, session_factory):
    client, marker = verification_app
    task = client.app.state.task_service.create_task({"keyword": "相机"})
    with session_factory() as session:
        listing = Listing(platform="xianyu", external_id="12345", task_id=task.id,
                          title="已采集的相机", price=100, url="https://example.invalid/item")
        session.add(listing)
        session.commit()
    marker.current = _marker("seller", "seller42")
    path = f"/listings/{listing.id}"
    page = client.post(f"{path}/reanalyze", follow_redirects=True)
    paused = _element(page, "#reanalysis-status")
    assert paused["data-ui-state"] == "waiting_verification"
    assert paused.select_one('a[href="/settings#account"]')
    assert "已采集的相机" in page.text
    assert paused["hx-get"].startswith(f"{path}/analysis-status")

    marker.current = None
    resumed = _element(client.get(paused["hx-get"]), "#reanalysis-status")
    assert resumed["data-ui-state"] == "queued"
