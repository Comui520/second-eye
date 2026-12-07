import json

import httpx
import pytest
from fastapi.testclient import TestClient

from goodprice.analysis.llm import LLMClient
from goodprice.main import build_app


def test_visual_connection_probe_exercises_image_capability(session_factory, base_settings, monkeypatch):
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "red square"}}]})

    def client(**kwargs):
        return LLMClient(**kwargs, transport=httpx.MockTransport(respond))

    monkeypatch.setattr("goodprice.analysis.llm.LLMClient", client)
    app = build_app(base_settings, session_factory, with_scheduler=False)
    response = TestClient(app).post("/settings/test-vision", json={
        "base_url": "http://127.0.0.1:9999/v1", "api_key": "fixture", "model": "vision-fixture"})
    assert response.json()["ok"] is True
    content = requests[0]["messages"][-1]["content"]
    assert isinstance(content, list)
    assert any(part.get("type") == "image_url" and part["image_url"]["url"].startswith("data:image/png;base64,") for part in content)


def test_text_probe_reports_provider_auth_error_without_exposing_response(session_factory, base_settings, monkeypatch):
    def respond(request):
        return httpx.Response(401, json={"error": "private provider payload"})

    monkeypatch.setattr("goodprice.analysis.llm.LLMClient",
                        lambda **kwargs: LLMClient(**kwargs, transport=httpx.MockTransport(respond)))
    client = TestClient(build_app(base_settings, session_factory, with_scheduler=False))
    response = client.post("/settings/test-llm", json={"base_url": "http://127.0.0.1:9999/v1",
                           "api_key": "fixture", "model": "text-fixture"})
    result = response.json()
    assert result["ok"] is False
    assert "401" in result["msg"] and "密钥" in result["msg"]
    assert "private provider payload" not in str(result)


@pytest.mark.parametrize("target", ["llm", "vision"])
def test_model_listing_uses_corresponding_service_credentials_and_deduplicates(session_factory, base_settings,
                                                                             monkeypatch, target):
    requested = []

    def respond(request):
        requested.append(request)
        return httpx.Response(200, json={"data": [{"id": "zeta"}, {"id": "alpha"}, {"id": "alpha"}, {}, {}]})

    monkeypatch.setattr("goodprice.analysis.llm.LLMClient",
                        lambda **kwargs: LLMClient(**kwargs, transport=httpx.MockTransport(respond)))
    app = build_app(base_settings, session_factory, with_scheduler=False)
    app.state.settings_service.set_many({
        "llm_base_url": "http://127.0.0.1:9999/text/v1", "llm_api_key": "saved-llm",
        "vision_base_url": "http://127.0.0.1:9999/vision/v1", "vision_api_key": "saved-vision",
    })
    response = TestClient(app).post(f"/settings/models/{target}/list", json={})
    assert response.status_code == 200 and response.json()["models"] == ["alpha", "zeta"]
    assert len(requested) == 1 and requested[0].method == "GET"
    assert requested[0].url.path == f"/{'text' if target == 'llm' else 'vision'}/v1/models"
    assert requested[0].headers["authorization"] == f"Bearer saved-{target}"
    assert "saved-" not in response.text


def test_model_discovery_does_not_reuse_a_saved_key_at_a_different_address(session_factory, base_settings,
                                                                       monkeypatch):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"data": [{"id": "other-model"}]})

    monkeypatch.setattr("goodprice.analysis.llm.LLMClient",
                        lambda **kwargs: LLMClient(**kwargs, transport=httpx.MockTransport(respond)))
    app = build_app(base_settings, session_factory, with_scheduler=False)
    app.state.settings_service.set_many({"llm_base_url": "http://127.0.0.1:9999/service-a", "llm_api_key": "service-a-key"})
    client = TestClient(app)
    denied = client.post("/settings/models/llm/list", json={"base_url": "http://127.0.0.1:9999/service-b", "api_key": ""})
    assert denied.json()["ok"] is False and "新地址" in denied.json()["msg"]
    assert not requests
    explicit = client.post("/settings/models/llm/list", json={"base_url": "http://127.0.0.1:9999/service-b", "api_key": "service-b-key"})
    assert explicit.json()["models"] == ["other-model"]
    assert requests[0].headers["authorization"] == "Bearer service-b-key"


def test_test_connection_does_not_use_the_old_model_when_the_form_name_is_cleared(session_factory, base_settings,
                                                                                  monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("A cleared model name must be fixed before making a request")

    monkeypatch.setattr(LLMClient, "complete", unexpected)
    app = build_app(base_settings, session_factory, with_scheduler=False)
    app.state.settings_service.set_many({"llm_base_url": "http://127.0.0.1:9999/v1", "llm_api_key": "test", "llm_model": "old"})
    result = TestClient(app).post("/settings/test-llm", json={"model": ""}).json()
    assert result["ok"] is False and "请先填写模型名称" in result["msg"]


def test_jev_adapter_probes_unsaved_text_model_without_saving_it(session_factory, base_settings, monkeypatch):
    models = []

    def respond(request):
        models.append(json.loads(request.content)["model"])
        verdict = json.dumps({"matched": True, "probability": 0.94, "reason": "fixture"})
        return httpx.Response(200, json={"choices": [{"message": {"content": verdict}}]})

    monkeypatch.setattr("goodprice.analysis.llm.LLMClient",
                        lambda **kwargs: LLMClient(**kwargs, transport=httpx.MockTransport(respond)))
    app = build_app(base_settings, session_factory, with_scheduler=False)
    result = TestClient(app).post("/settings/test-jev", json={"backend": "adapter", "llm": {
        "base_url": "http://127.0.0.1:9999/v1", "api_key": "draft-fixture", "model": "draft-text",
    }}).json()
    assert result["ok"] is True and "0.94" in result["msg"]
    assert models == ["draft-text"]
    assert app.state.settings_service.get().llm_base_url == ""


def test_connection_probe_identifies_missing_api_key(session_factory, base_settings, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("A connection test with a missing key should not call the provider")

    monkeypatch.setattr(LLMClient, "complete", unexpected)
    app = build_app(base_settings, session_factory, with_scheduler=False)
    result = TestClient(app).post("/settings/test-llm", json={
        "base_url": "http://127.0.0.1:9999/v1", "model": "test", "api_key": "",
    }).json()
    assert result["ok"] is False and "API Key" in result["msg"]
