from playwright.sync_api import expect

from goodprice.models import Listing


def test_task_detail_refreshes_results_without_discarding_the_form(live_app, browser_page):
    app, url, _ = live_app
    task = app.state.task_service.create_task({"keyword": "camera"})
    page = browser_page
    assert app.state.guard.try_start(task.id)
    try:
        page.goto(f"{url}/tasks/{task.id}")
        expect(page.get_by_role("button", name="立即执行")).to_be_disabled()
        expect(page.locator("#progress-card")).to_have_attribute("data-ui-state", "active")
        draft = page.get_by_role("textbox", name="关键词")
        draft.fill("unsaved camera")
        with app.state.session_factory() as session:
            session.add(Listing(platform="fixture", external_id="new", task_id=task.id,
                                title="camera found during poll", price=10, url="x"))
            session.commit()
        app.state.guard.finish(task.id)
        expect(page.get_by_role("button", name="立即执行")).to_be_enabled()
        expect(page.get_by_role("link", name="camera found during poll")).to_be_visible()
        expect(page.locator(".task-stats dd").nth(1)).to_have_text("1")
        expect(draft).to_have_value("unsaved camera")
        expect(draft).to_be_focused()
    finally:
        app.state.guard.finish(task.id)


def test_task_list_polls_for_other_runs_after_the_selected_run_ends(live_app, browser_page):
    app, url, _ = live_app
    first = app.state.task_service.create_task({"keyword": "camera body"})
    second = app.state.task_service.create_task({"keyword": "camera lens"})
    page = browser_page
    assert app.state.guard.try_start(first.id)
    assert app.state.guard.try_start(second.id)
    try:
        page.goto(f"{url}/tasks?run={first.id}")
        first_row = page.locator(".task-row").filter(has_text="camera body")
        second_row = page.locator(".task-row").filter(has_text="camera lens")
        expect(first_row.get_by_role("button", name="立即执行")).to_be_disabled()
        expect(second_row.get_by_role("button", name="立即执行")).to_be_disabled()
        app.state.guard.finish(first.id)
        expect(first_row.get_by_role("button", name="立即执行")).to_be_enabled()
        expect(second_row.get_by_role("button", name="立即执行")).to_be_disabled()
        app.state.guard.finish(second.id)
        expect(second_row.get_by_role("button", name="立即执行")).to_be_enabled()
        expect(second_row.locator(".task-state")).to_have_text("已启用")
    finally:
        app.state.guard.finish(first.id)
        app.state.guard.finish(second.id)
