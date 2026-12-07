from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from pydantic import ValidationError

from goodprice.config import SECRET_FIELDS, Settings

router = APIRouter()
SECTIONS = {
    "account": frozenset({"xianyu_cookie", "xianyu_search_backend", "xianyu_search_pages", "proxy",
        "default_crawl_interval_minutes", "default_crawl_jitter_minutes"}),
    "models": frozenset({"llm_base_url", "llm_api_key", "llm_model", "llm_api_format", "vision_base_url", "vision_api_key",
        "vision_model", "vision_api_format", "vision_enabled", "jev_enabled", "jev_auto_threshold", "jev_backend", "jev_api_key"}),
    "notifications": frozenset({"serverchan_sendkey", "serverchan_enabled", "wecom_webhook", "wecom_robot_enabled",
        "feishu_webhook", "feishu_secret", "feishu_enabled", "gotify_url", "gotify_token", "gotify_priority", "gotify_enabled"}),
    "deployment_readonly": frozenset(),
    "resources": frozenset({name for name in Settings.model_fields if name.startswith("execution_")}),
}

FIELD_LABELS = {
    "xianyu_search_backend": "闲鱼搜索方式",
    "xianyu_search_pages": "HTTP 搜索页数",
    "default_crawl_interval_minutes": "默认抓取间隔",
    "default_crawl_jitter_minutes": "抓取间隔随机延迟",
    "jev_auto_threshold": "置信度回落阈值",
    "jev_backend": "Jev 后端",
    "gotify_priority": "Gotify 通知优先级",
}

SECRET_LABELS = {
    "xianyu_cookie": "闲鱼登录凭据",
    "proxy": "网络代理",
    "llm_api_key": "文本模型 API Key",
    "vision_api_key": "视觉模型 API Key",
    "jev_api_key": "TypeSafe API Key",
    "serverchan_sendkey": "Server 酱 SendKey",
    "wecom_webhook": "企业微信群机器人 Webhook",
    "feishu_webhook": "飞书 Webhook",
    "feishu_secret": "飞书签名密钥",
    "gotify_token": "Gotify 应用 Token",
}


def checked(value):
    return str(value).lower() in {"1", "true", "on", "yes"}


def saved_settings(section, message):
    return RedirectResponse(f"/settings?{urlencode({'toast': message})}#{section}", status_code=303)


def render_section_error(request, section, message, form, values, *, action="save"):
    from goodprice.web.routes import render_settings

    overrides = {name: value for name, value in values.items() if name not in SECRET_FIELDS}
    flags = {name for name, value in form.items() if value == "1"
             and (name.startswith("clear_") or name in {"confirm_clear", "confirm_cost", "confirm_resources", "confirm"})}
    return render_settings(request, overrides=overrides, feedback={
        "section": section, "message": message, "action": action, "flags": flags,
        "reenter_secrets": any(str(form.get(name, "")).strip() for name in SECRET_FIELDS),
        "profile": form.get("name") if form.get("name") in {"low", "balanced"} else None,
    }, status_code=422)


def settings_error_message(exc):
    if not isinstance(exc, ValidationError):
        return str(exc)
    from goodprice.web.media_routes import MEDIA_LABELS
    from goodprice.web.resource_routes import RESOURCE_LABELS

    error = exc.errors(include_url=False, include_input=False)[0]
    if not error["loc"]:
        message = str(error.get("ctx", {}).get("error", ""))
        if message.startswith(("视觉输入总上限", "媒体缓存不足")):
            return message + "。"
        return "这些设置无法同时生效。请检查本分类的输入后再保存。"
    field = error["loc"][0]
    label = FIELD_LABELS.get(field) or RESOURCE_LABELS.get(field) or MEDIA_LABELS.get(field) or "此字段"
    kind = error["type"]
    bounds = error.get("ctx", {})
    advice = {"int_parsing": "请填写整数", "float_parsing": "请填写数字",
              "greater_than_equal": f"请输入不小于 {bounds.get('ge', '')} 的数字",
              "less_than_equal": f"请输入不大于 {bounds.get('le', '')} 的数字",
              "literal_error": "请从下拉选项中选择"}.get(kind, "请检查填写格式")
    return f"{label}填写有误。{advice}，然后再次保存。"


def _section_values(fields, form):
    values = {name: str(value) for name, value in form.items()
              if name in fields and (name not in SECRET_FIELDS or str(value).strip())}
    for name in fields:
        if name.endswith("_enabled"):
            values[name] = checked(form.get(name))
    return values


def save_section(service, section, form):
    fields = SECTIONS.get(section)
    if not fields:
        raise ValueError("此分类为只读。请在可编辑的分类中保存设置。")
    extras = {f"clear_{name}" for name in fields & SECRET_FIELDS} | {"confirm_clear", "confirm_resources"}
    if set(form) - fields - extras:
        raise ValueError("表单包含当前分类之外的字段。请刷新设置页后重试。")
    clear = {name for name in fields & SECRET_FIELDS if form.get(f"clear_{name}") == "1"}
    if clear and form.get("confirm_clear") != "1":
        raise ValueError("请勾选确认清除的复选框，然后再次提交。")
    values = _section_values(fields, form)
    if clear.intersection(values):
        raise ValueError("同一项请只选择替换或清除。要使用新值，请取消勾选清除并重新填写。")
    if section == "resources":
        before = service.get()
        proposed = Settings(_env_file=None, **(before.model_dump() | values))
        increase = any(getattr(proposed, k) > getattr(before, k) for k in fields
                       if k != "execution_platform_interval_seconds")
        increase |= proposed.execution_platform_interval_seconds < before.execution_platform_interval_seconds
        if increase and form.get("confirm_resources") != "1":
            raise ValueError("提高资源上限或访问频率前，请确认费用、设备负载和账号风险，然后再次保存。")
    return service.set_many({name: str(value) for name, value in values.items()}, clear_keys=clear)


@router.post("/settings/sections/{section}")
async def save_settings_section(request: Request, section: str):
    form = await request.form()
    fields = SECTIONS.get(section, frozenset())
    clear_cookie = section == "account" and form.get("clear_xianyu_cookie") == "1" and not (set(form) & fields)
    try:
        save_section(request.app.state.settings_service, section, form)
    except ValueError as exc:
        values = _section_values(fields, form)
        target = section if fields else "page"
        return render_section_error(request, target, settings_error_message(exc), form, values,
                                    action="clear-cookie" if clear_cookie else "save")
    return saved_settings(section, "闲鱼登录凭据已清除" if clear_cookie else "设置已保存")
