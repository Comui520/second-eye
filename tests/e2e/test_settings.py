import pytest
from playwright.sync_api import expect


def test_category_save_and_invalid_input_keep_other_settings(live_app, browser_page):
    app, url, _ = live_app
    app.state.settings_service.set_many({"feishu_enabled": "1", "llm_api_key": "private"})
    page = browser_page
    page.goto(url + "/settings#models")
    page.locator("#llm_model").fill("offline-test-model")
    page.get_by_role("button", name="保存模型设置", exact=True).click()
    expect(page.locator("#llm_model")).to_have_value("offline-test-model")
    assert app.state.settings_service.get().feishu_enabled
    assert app.state.settings_service.get().llm_api_key == "private"
    page.locator("details").filter(has=page.locator("input[name=gotify_priority]")).locator("summary").click()
    page.locator("input[name=gotify_priority]").fill("11")
    # Force the server boundary rather than relying on HTML min/max validation.
    page.locator("#notifications form").evaluate("form => {form.noValidate = true;}")
    page.get_by_role("button", name="保存通知设置", exact=True).click()
    expect(page.get_by_role("alert")).to_be_visible()
    expect(page).to_have_url(url + "/settings#notifications")
    expect(page.locator("input[name=gotify_priority]")).to_be_visible()
    expect(page.locator("input[name=gotify_priority]")).to_have_value("11")


def test_login_status_updates_saved_credential_after_poll(live_app, browser_page, monkeypatch):
    app, url, _ = live_app

    class LoginStatus:
        phase = "running"
        committed = False

        def status(self):
            if self.phase == "success" and not self.committed:
                app.state.settings_service.set_many({"xianyu_cookie": "fixture-secret-cookie"})
                self.committed = True
            return self.phase, "正在验证闲鱼登录"

    login = LoginStatus()
    monkeypatch.setattr(app.state, "login_session", login)
    page = browser_page
    page.goto(url + "/settings#account")
    expect(page.get_by_text("尚未登录", exact=True)).to_be_visible()
    login.phase = "success"
    expect(page.get_by_role("link", name="继续首次搜索")).to_be_visible()
    expect(page.get_by_text("已保存登录凭据", exact=True)).to_be_visible()
    assert "fixture-secret-cookie" not in page.content()
    account = page.locator("#account")
    account.get_by_text("清除闲鱼登录凭据", exact=True).click()
    clear_form = account.locator("form").filter(has=page.locator("input[name=clear_xianyu_cookie]"))
    clear_form.evaluate("form => {form.noValidate = true;}")
    clear_button = clear_form.get_by_role("button", name="清除登录凭据", exact=True)
    clear_button.click()
    expect(account.get_by_role("alert")).to_contain_text("确认清除")
    assert app.state.settings_service.get().xianyu_cookie == "fixture-secret-cookie"
    account.locator("input[name=confirm_clear]").check()
    clear_button.click()
    expect(page.get_by_text("尚未登录", exact=True)).to_be_visible()
    expect(page.get_by_role("link", name="继续首次搜索")).to_have_count(0)
    assert app.state.settings_service.get().xianyu_cookie == ""


def test_model_save_error_preserves_disabled_vision_and_address(live_app, browser_page):
    app, url, _ = live_app
    service = app.state.settings_service
    service.set_many({"llm_base_url": "https://old.invalid/v1", "llm_api_key": "fixture-saved-key"})
    page = browser_page
    page.goto(url + "/settings#models")
    page.locator("#vision_enabled").uncheck()
    page.locator("#llm_base_url").fill("https://new.invalid/v1")
    page.get_by_role("button", name="保存模型设置", exact=True).click()
    expect(page.get_by_role("alert")).to_contain_text("新地址")
    expect(page.locator("#vision_enabled")).not_to_be_checked()
    expect(page.locator("#llm_base_url")).to_have_value("https://new.invalid/v1")
    assert service.get().vision_enabled is True


def test_notification_probe_keeps_draft_and_sends_no_form_fields(live_app, browser_page, monkeypatch):
    from goodprice.notify.serverchan import ServerChanNotifier

    app, url, _ = live_app
    app.state.settings_service.set_many({"serverchan_sendkey": "fixture-saved-key"})
    page = browser_page
    requests = []
    sent_with = []

    def record_probe(request):
        if request.url == f"{url}/settings/test-notification/serverchan":
            requests.append(request.post_data)

    monkeypatch.setattr(ServerChanNotifier, "send", lambda notifier, message: sent_with.append(notifier.sendkey))
    page.on("request", record_probe)
    page.goto(url + "/settings#notifications")
    page.locator("details").filter(has=page.locator("input[name=serverchan_sendkey]")).locator("summary").click()
    field = page.locator("input[name=serverchan_sendkey]")
    field.fill("fixture-draft-only")
    page.locator("details").filter(has=field).get_by_role("button", name="测试发送").click()
    expect(page.get_by_text("测试通知已发送", exact=False)).to_be_visible()
    expect(field).to_have_value("fixture-draft-only")
    assert requests and not any(requests)
    assert sent_with == ["fixture-saved-key"]
    assert app.state.settings_service.get().serverchan_sendkey == "fixture-saved-key"


@pytest.mark.parametrize("target", ["llm", "vision"])
def test_page_lists_provider_models_and_fills_selected_model(live_app, browser_page, target):
    app, url, _ = live_app
    page = browser_page
    page.route(f"{url}/settings/models/{target}/list", lambda route: route.fulfill(
        json={"ok": True, "models": ["sample-model-a", "sample-model-b"]}))
    page.goto(url + "/settings#models")
    page.locator(f"#btn-models-{target}").click()
    picker = page.locator(f"#models-{target}")
    expect(picker).to_be_visible()
    picker.select_option("sample-model-b")
    expect(page.locator(f"#{target}_model")).to_have_value("sample-model-b")
    page.get_by_role("button", name="保存模型设置", exact=True).click()
    expect(page.locator(f"#{target}_model")).to_have_value("sample-model-b")
    assert getattr(app.state.settings_service.get(), f"{target}_model") == "sample-model-b"
