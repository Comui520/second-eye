import pytest
from fastapi.testclient import TestClient

from goodprice.main import build_app
from goodprice.services.settings_service import SettingsService
from goodprice.web.settings_sections import save_section


def test_section_only_changes_its_own_checkboxes_and_secrets(session_factory, base_settings):
    service = SettingsService(session_factory, base_settings)
    service.set_many({"feishu_enabled": "1", "vision_enabled": "1", "llm_api_key": "private"})
    save_section(service, "models", {"llm_model": "model", "llm_api_key": ""})
    assert service.get().feishu_enabled is True
    assert service.get().vision_enabled is False
    assert service.get().llm_api_key == "private"
    with pytest.raises(ValueError):
        save_section(service, "models", {"database_url": "sqlite:///evil"})
    with pytest.raises(ValueError):
        save_section(service, "models", {"clear_llm_api_key": "1"})
    save_section(service, "models", {"clear_llm_api_key": "1", "confirm_clear": "1"})
    assert service.get().llm_api_key == ""


def test_invalid_category_save_is_atomic_and_reports_error(session_factory, base_settings):
    app = build_app(base_settings, session_factory, with_scheduler=False)
    client = TestClient(app)
    response = client.post("/settings/sections/notifications", data={"gotify_priority": "invalid", "gotify_token": "do-not-echo"})
    assert response.status_code == 422
    assert "Gotify 通知优先级" in response.text and "整数" in response.text
    assert "do-not-echo" not in response.text
    assert app.state.settings_service.get().gotify_token == ""
    html = client.get("/settings").text
    assert '/settings/sections/account' in html
    assert '/settings/sections/models' in html
    assert '/settings/sections/notifications' in html


def test_explicit_clear_overrides_environment_secret(session_factory, base_settings):
    service = SettingsService(session_factory, base_settings.model_copy(update={"llm_api_key": "env-secret"}))
    service.set_many({"llm_api_key": "override"})
    returned = service.set_many({"llm_api_key": ""})
    assert returned.llm_api_key == service.get().llm_api_key == "env-secret"
    save_section(service, "models", {"clear_llm_api_key": "1", "confirm_clear": "1"})
    assert service.get().llm_api_key == ""


def test_changing_saved_provider_cannot_silently_carry_the_previous_key(session_factory, base_settings):
    app = build_app(base_settings, session_factory, with_scheduler=False)
    service = app.state.settings_service
    service.set_many({"llm_base_url": "https://service-a.invalid/v1", "llm_api_key": "previous-secret"})
    result = TestClient(app).post("/settings/sections/models", data={
        "llm_base_url": "https://service-b.invalid/v1", "llm_api_key": "",
    })
    assert result.status_code == 422
    assert "新地址" in result.text and "previous-secret" not in result.text
    assert service.get().llm_base_url == "https://service-a.invalid/v1"


def test_authenticated_proxy_stays_private_and_can_be_replaced_or_cleared(session_factory, base_settings):
    base_settings = base_settings.model_copy(update={"proxy": "http://fixture-account:fixture-password@127.0.0.1:9990"})
    app = build_app(base_settings, session_factory, with_scheduler=False)
    service = app.state.settings_service
    client = TestClient(app, follow_redirects=False)
    assert "fixture-password" not in client.get("/settings").text
    assert client.post("/settings/sections/account", data={"proxy": ""}).status_code == 303
    assert service.get().proxy == base_settings.proxy
    changed = "socks5://other:fixture-new-password@127.0.0.1:9991"
    assert client.post("/settings/sections/account", data={"proxy": changed}).status_code == 303
    assert service.get().proxy == changed
    invalid = client.post("/settings/sections/account", data={"proxy": changed, "xianyu_search_pages": "6"})
    assert invalid.status_code == 422 and "fixture-new-password" not in invalid.text
    assert client.post("/settings/sections/account", data={"clear_proxy": "1", "confirm_clear": "1"}).status_code == 303
    assert service.get().proxy == ""


def test_browser_media_budget_error_preserves_requested_and_saved_values(session_factory, base_settings):
    app = build_app(base_settings, session_factory, with_scheduler=False)
    client = TestClient(app)
    response = client.post("/settings/media", headers={"Accept": "text/html"}, data={
        "media_form": "1", "media_image_count": "9",
    })
    assert response.status_code == 422
    assert response.headers["content-type"].startswith("text/html")
    assert "费用" in response.text
    assert 'name="media_image_count" type="number" required value="9"' in response.text
    assert app.state.settings_service.get().media_image_count == 8
