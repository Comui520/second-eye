from goodprice.config import Settings


def test_settings_env_overrides(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "gpt-4o-mini")
    monkeypatch.setenv("XIANYU_COOKIE", "abc=1")
    settings = Settings(_env_file=None)
    assert settings.llm_model == "gpt-4o-mini"
    assert settings.xianyu_cookie == "abc=1"
    assert settings.llm_base_url == ""


def test_settings_defaults():
    settings = Settings(_env_file=None)
    assert settings.app_name == "闲鱼盯价助手"
    assert settings.default_crawl_interval_minutes == 5
    assert settings.default_crawl_jitter_minutes == 0
    assert settings.xianyu_search_backend == "auto"
    assert settings.xianyu_search_pages == 2


def test_llm_and_vision_defaults():
    settings = Settings(_env_file=None)
    assert settings.llm_model == "glm-4.7-flash"
    assert settings.vision_model == "glm-4.6v-flash"
    assert settings.vision_api_format == "chat_completions"
    assert settings.vision_base_url == ""
    assert settings.serverchan_enabled is True
    assert settings.wecom_robot_enabled is True
    assert settings.vision_enabled is True


def test_vision_env_overrides(monkeypatch):
    monkeypatch.setenv("VISION_ENABLED", "false")
    monkeypatch.setenv("VISION_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
    settings = Settings(_env_file=None)
    assert settings.vision_enabled is False
    assert settings.vision_base_url == "https://dashscope.aliyuncs.com/compatible-mode/v1"


def test_vision_api_format_env_override(monkeypatch):
    monkeypatch.setenv("VISION_API_FORMAT", "responses")
    assert Settings(_env_file=None).vision_api_format == "responses"


def test_saved_and_environment_model_fields_trim_pasted_whitespace(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "  saved-example  ")
    settings = Settings(_env_file=None, llm_base_url="  https://provider.invalid/v1  ",
                        llm_model=" text-example ", vision_api_key=" image-example ")
    assert settings.llm_api_key == "saved-example"
    assert settings.llm_base_url == "https://provider.invalid/v1"
    assert settings.llm_model == "text-example"
    assert settings.vision_api_key == "image-example"


def test_wecom_webhook_setting(monkeypatch):
    monkeypatch.setenv("WECOM_WEBHOOK", "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc")
    assert Settings(_env_file=None).wecom_webhook == "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc"
