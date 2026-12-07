from datetime import datetime
from types import SimpleNamespace
from uuid import uuid4

from playwright.sync_api import expect


def test_open_settings_detects_verification_and_waits_for_original_operation(live_app, browser_page):
    app, url, _ = live_app
    app.state.settings_service.set_many({"xianyu_cookie": "fixture-private-cookie"})
    marker = SimpleNamespace(current=None)
    app.state.xianyu_verification_store = SimpleNamespace(verification=lambda: marker.current)

    class LoginWindow:
        verification_status = False
        phase = "idle"
        message = ""

        def status(self):
            return self.phase, self.message

        def start(self):
            self.verification_status = True
            self.phase = "running"
            self.message = "正在打开闲鱼验证窗口"

    login = LoginWindow()
    app.state.login_session = login
    page = browser_page
    page.set_viewport_size({"width": 320, "height": 740})
    page.goto(url + "/settings")
    banner = page.locator("#xianyu-verification-banner")
    expect(banner).to_have_attribute("data-ui-state", "idle")

    marker.current = SimpleNamespace(token=str(uuid4()), stage="search", target="离线测试关键词" * 35,
                                   task_id=None, listing_id=None, started_at=datetime(2026, 12, 6, 8))
    expect(banner.get_by_text("闲鱼监控已暂停", exact=True)).to_be_visible(timeout=8000)
    banner.get_by_role("link", name="前往闲鱼验证").click()
    account = page.locator("#login-status")
    expect(account.get_by_role("button", name="打开闲鱼验证窗口")).to_be_enabled()
    assert page.evaluate("document.documentElement.scrollWidth") == 320

    login.start()
    expect(account.get_by_text("正在打开闲鱼验证窗口", exact=True)).to_be_visible()
    login.message = "正在确认原操作是否通过"
    expect(account.get_by_text("正在确认原操作是否通过", exact=True)).to_be_visible()
    expect(banner.get_by_text("闲鱼监控已暂停", exact=True)).to_be_visible()

    marker.current = None
    login.phase = "success"
    expect(account.get_by_text("闲鱼验证已通过，监控已恢复。", exact=True)).to_be_visible(timeout=8000)
    expect(banner).to_have_attribute("data-ui-state", "idle", timeout=8000)
    assert "fixture-private-cookie" not in page.content()
