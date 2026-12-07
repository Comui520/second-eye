from datetime import datetime, timezone

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from goodprice.execution.types import Stage, WorkResult
from goodprice.main import build_app
from goodprice.models import Listing, TaskRun, WorkItem
from goodprice.services.task_service import TaskService


def test_missing_or_paused_task_does_not_report_started(session_factory, base_settings):
    app = build_app(base_settings, session_factory, with_scheduler=False)
    calls = []
    app.state.run_job = lambda task_id: calls.append(task_id)
    client = TestClient(app)
    assert client.post("/tasks/9999/run").status_code == 404
    task = TaskService(session_factory).create_task({"keyword": "offline", "enabled": False})
    assert client.post(f"/tasks/{task.id}/run").status_code == 409
    assert not calls


def test_terminal_progress_distinguishes_empty_search_and_search_failure(session_factory, base_settings):
    app = build_app(base_settings, session_factory, with_scheduler=False)
    client = TestClient(app)
    with session_factory() as session:
        empty = app.state.task_service.create_task({"keyword": "empty"})
        failed = app.state.task_service.create_task({"keyword": "failed"})
        session.add_all([
            TaskRun(task_id=empty.id, task_version=empty.version, kind="crawl", state="completed",
                    cursor={"seen_ids": [], "newly_discovered_ids": [], "search_result_count": 0}),
            TaskRun(task_id=failed.id, task_version=failed.version, kind="crawl", state="failed"),
        ])
        saved_failed = session.get(type(failed), failed.id)
        saved_failed.last_error = "闲鱼搜索失败。请在设置中重新登录后再执行。"
        session.commit()
    complete = client.get(f"/tasks/progress?task_id={empty.id}").text
    assert "本次搜索没有返回商品" in complete
    assert "hx-trigger" not in complete
    error = client.get(f"/tasks/progress?task_id={failed.id}").text
    assert "闲鱼搜索失败" in error and '/settings#account' in error
    assert "本次搜索没有返回商品" not in error


def test_progress_shows_only_current_tasks_new_discoveries(session_factory, base_settings):
    app = build_app(base_settings, session_factory, with_scheduler=False)
    task = app.state.task_service.create_task({"keyword": "owner"})
    other = app.state.task_service.create_task({"keyword": "other"})
    with session_factory() as session:
        own = Listing(platform="xianyu", external_id="1", title="matched this run", price=10, url="x", task_id=task.id)
        foreign = Listing(platform="xianyu", external_id="2", title="foreign task title", price=10, url="x", task_id=other.id)
        session.add_all([own, foreign])
        session.flush()
        session.add(TaskRun(task_id=task.id, task_version=task.version, kind="crawl", state="completed",
            cursor={"seen_ids": [own.id], "newly_discovered_ids": [own.id, foreign.id], "search_result_count": 1}))
        session.commit()
    response = TestClient(app).get(f"/tasks/progress?task_id={task.id}")
    assert "matched this run" in response.text
    assert "foreign task title" not in response.text


def test_saved_cookie_prefix_is_not_rendered_in_settings(session_factory, base_settings):
    app = build_app(base_settings, session_factory, with_scheduler=False)
    app.state.settings_service.set_many({"xianyu_cookie": "unb=secret-login-session"})
    html = TestClient(app).get("/settings").text
    assert "secret-login-session" not in html
    assert "已保存登录凭据" in html


def test_manual_task_progress_polls_the_followup_queued_while_active(session_factory, base_settings):
    app = build_app(base_settings, session_factory, with_scheduler=False)
    task = app.state.task_service.create_task({"keyword": "queued again"})
    store = app.state.coordinator.store
    first_run = store.submit(task.id)
    now = datetime.now(timezone.utc)
    work = store.claim(Stage.SEARCH, now)
    client = TestClient(app)
    response = client.post(f"/tasks/{task.id}/run", follow_redirects=False)
    current = client.get(response.headers["location"])
    assert f'hx-get="/tasks/progress?task_id={task.id}"' in current.text

    store.complete(WorkResult(work.token, Stage.SEARCH, work.input_fingerprint, {}), now)
    assert store.finish_run(first_run, now)
    after = client.get(f"/tasks/progress?task_id={task.id}")
    assert "排队中" in after.text and 'hx-trigger="every 2s"' in after.text


def test_single_listing_reanalysis_does_not_report_a_zero_result_search(session_factory, base_settings):
    app = build_app(base_settings, session_factory, with_scheduler=False)
    task = app.state.task_service.create_task({"keyword": "single listing"})
    pipeline = app.state.coordinator.pipeline
    previous_search_at = datetime(2026, 10, 7, 8)
    with session_factory() as session:
        owned_task = session.get(type(task), task.id)
        owned_task.last_run_at = previous_search_at
        owned_task.last_run_count = 3
        owned_task.last_error = "闲鱼搜索失败"
        listing = Listing(platform="xianyu", task_id=task.id, external_id="one", title="existing",
                          price=100, url="https://www.goofish.com/item?id=one")
        session.add(listing)
        session.flush()
        session.add(TaskRun(task_id=task.id, task_version=task.version, kind="crawl", state="failed"))
        session.flush()
        run = TaskRun(task_id=task.id, task_version=task.version, kind="reanalyze", state="completed")
        session.add(run)
        pipeline._search(session, run, owned_task, {"manual_ids": [listing.id]}, base_settings)
        session.commit()
    progress = TestClient(app).get(f"/tasks/progress?task_id={task.id}").text
    assert "闲鱼搜索失败" in progress
    assert "本次搜索没有返回商品" not in progress
    task = app.state.task_service.get_task(task.id)
    assert (task.last_run_at, task.last_run_count, task.last_error) == (previous_search_at, 3, "闲鱼搜索失败")


def test_first_visit_guide_advances_with_saved_setup_and_a_completed_search(session_factory, base_settings):
    app = build_app(base_settings, session_factory, with_scheduler=False)
    client = TestClient(app)

    def active_step():
        page = BeautifulSoup(client.get("/").text, "html.parser")
        return page.select_one("#first-run [aria-current=step]")["data-guide-step"]

    assert active_step() == "account"
    app.state.settings_service.set_many({"xianyu_cookie": "unb=local-only"})
    assert active_step() == "task"
    task = app.state.task_service.create_task({"keyword": "first search"})
    assert active_step() == "run"
    with session_factory() as session:
        session.add(TaskRun(task_id=task.id, task_version=task.version, state="completed",
                            cursor={"seen_ids": [], "search_result_count": 0}))
        session.commit()
    assert 'id="first-run"' not in client.get("/").text
    reopened = BeautifulSoup(client.get("/?guide=1").text, "html.parser")
    assert reopened.select_one("#first-run [aria-current=step]")["data-guide-step"] == "results"
    assert "local-only" not in reopened.get_text()


def test_dismissing_guide_persists_and_manual_reopening_is_available(session_factory, base_settings):
    client = TestClient(build_app(base_settings, session_factory, with_scheduler=False))
    assert 'id="first-run"' in client.get("/").text
    assert client.post("/guide/dismiss", follow_redirects=False).status_code == 303
    assert 'id="first-run"' not in client.get("/").text
    assert 'id="first-run"' in client.get("/?guide=1").text


def test_failed_step_explains_cause_and_action_for_a_persisted_legacy_error(session_factory, base_settings):
    app = build_app(base_settings, session_factory, with_scheduler=False)
    task = app.state.task_service.create_task({"keyword": "expired fixture"})
    with session_factory() as session:
        run = TaskRun(task_id=task.id, task_version=task.version, state="failed")
        session.add(run)
        session.flush()
        session.add(WorkItem(run_id=run.id, task_id=task.id, stage="search", state="failed",
                            output={"error": {"type": "CrawlerAuthError", "message": "private legacy payload"}}))
        session.commit()
    html = TestClient(app).get(f"/tasks/progress?task_id={task.id}").text
    assert "发生了什么" in html and "怎么处理" in html
    assert "扫码" in html and 'href="/settings#account"' in html
    assert "private legacy payload" not in html


@pytest.mark.parametrize(
    ("extra", "message"),
    [({"min_price": "200", "max_price": "100"}, "最低价不能高于最高价"),
     ({"interval_minutes": "broken"}, "搜索间隔必须是整数"),
     ({"interval_minutes": "100000000000000000000"}, "搜索间隔超出可安排的范围")],
)
def test_invalid_task_creation_keeps_entered_fields(session_factory, base_settings, extra, message):
    client = TestClient(build_app(base_settings, session_factory, with_scheduler=False), raise_server_exceptions=False)
    response = client.post("/tasks", data={"keyword": "便携相机", "exclude_words": "空盒", **extra})
    assert response.status_code == 422
    page = BeautifulSoup(response.text, "html.parser")
    form = page.select_one("#new-task form")
    assert message in form.select_one('[role="alert"]').get_text()
    assert form.select_one('[name="keyword"]')["value"] == "便携相机"
    assert form.select_one('[name="exclude_words"]')["value"] == "空盒"
    assert form.select_one("details[open]")
    assert client.get("/api/tasks").json() == []


def test_invalid_task_edit_shows_the_unsaved_draft(session_factory, base_settings):
    app = build_app(base_settings, session_factory, with_scheduler=False)
    task = app.state.task_service.create_task({"keyword": "旧关键词", "min_price": 100})
    response = TestClient(app).post(f"/tasks/{task.id}/edit", data={"keyword": "新关键词", "min_price": "-1"})
    assert response.status_code == 422
    form = BeautifulSoup(response.text, "html.parser").select_one(".task-form")
    assert "价格下限" in form.select_one('[role="alert"]').get_text()
    assert form.select_one('[name="keyword"]')["value"] == "新关键词"
    assert form.select_one('[name="min_price"]')["value"] == "-1"
    assert app.state.task_service.get_task(task.id).keyword == "旧关键词"


def test_api_rejects_an_interval_that_cannot_be_scheduled(session_factory, base_settings):
    client = TestClient(build_app(base_settings, session_factory, with_scheduler=False), raise_server_exceptions=False)
    response = client.post("/api/tasks", json={"keyword": "camera", "interval_minutes": 5_000_000_000})
    assert response.status_code == 422
    assert client.get("/api/tasks").json() == []


def test_manual_run_from_task_detail_returns_to_its_progress(session_factory, base_settings):
    app = build_app(base_settings, session_factory, with_scheduler=False)
    task = app.state.task_service.create_task({"keyword": "便携相机"})
    client = TestClient(app)
    response = client.post(f"/tasks/{task.id}/run", data={"view": "detail"}, follow_redirects=False)
    assert response.headers["location"] == f"/tasks/{task.id}#progress-area"
    assert "排队中" in client.get(response.headers["location"]).text


def test_queued_duplicate_and_full_capacity_have_distinct_feedback(session_factory, base_settings):
    app = build_app(base_settings, session_factory, with_scheduler=False)
    first = app.state.task_service.create_task({"keyword": "便携相机"})
    second = app.state.task_service.create_task({"keyword": "定焦镜头"})
    app.state.coordinator.store.global_limit = 1
    client = TestClient(app)
    client.post(f"/tasks/{first.id}/run", follow_redirects=False)
    duplicate = client.post(f"/tasks/{first.id}/run", follow_redirects=False)
    assert "排队中" in client.get(duplicate.headers["location"]).text
    rejected = client.post(f"/tasks/{second.id}/run", follow_redirects=False)
    assert "运行队列暂满" in client.get(rejected.headers["location"]).text
    with session_factory() as session:
        assert session.query(TaskRun.task_id).all() == [(first.id,)]


@pytest.mark.parametrize("state", ["failed", "deferred", "cancelled"])
def test_incomplete_run_explains_its_state_and_keeps_saved_results(session_factory, base_settings, state):
    app = build_app(base_settings, session_factory, with_scheduler=False)
    task = app.state.task_service.create_task({"keyword": "相机"})
    with session_factory() as session:
        item = Listing(platform="xianyu", task_id=task.id, external_id="one", title="已保存的相机", price=100, url="x")
        session.add(item)
        session.flush()
        session.add(TaskRun(task_id=task.id, task_version=task.version, kind="crawl", state=state,
            cursor={"seen_ids": [item.id], "newly_discovered_ids": [item.id], "search_result_count": 1,
                    "source_truncated": 1, "search_info": {"source": "http", "truncated": False}}))
        session.commit()
    page = BeautifulSoup(TestClient(app).get(f"/tasks/progress?task_id={task.id}").text, "html.parser")
    assert page.select_one("#progress-card")["data-ui-state"] == state
    assert "新发现 1 件" in page.select_one("#progress-card").get_text()
    assert "仅检查部分结果" in page.select_one(".task-run-source").get_text()
    assert "已保存的相机" in page.select_one(".task-result").get_text()
    if state == "cancelled":
        assert "剩余步骤已停止" in page.get_text()
