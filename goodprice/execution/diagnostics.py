import re
from dataclasses import dataclass

import httpx

from goodprice.crawler.base import (
    CrawlerAuthError,
    CrawlerBrowserError,
    CrawlerLoginRequiredError,
    CrawlerNetworkError,
    CrawlerResponseError,
    CrawlerVerificationError,
)


@dataclass(frozen=True)
class Advice:
    reason: str
    recovery: str
    area: str = ""


_ADVICE = {
    "xianyu-login-required": Advice("还没有保存可用的闲鱼登录凭据",
                                    "在「账号与抓取」打开闲鱼窗口扫码。看到登录验证通过后，再执行任务", "account"),
    "xianyu-login": Advice("闲鱼的登录凭据缺失或已失效",
                           "在「账号与抓取」打开闲鱼窗口扫码，重新登录。看到登录验证通过后，再执行任务", "account"),
    "xianyu-verification": Advice("闲鱼要求人工验证，或暂时限制了本次访问",
                                  "打开闲鱼登录窗口，按页面提示验证。验证通过后再执行任务", "account"),
    "browser-unavailable": Advice("本机的 Chromium 浏览器未能启动",
                                  "Windows 便携版请完整解压并保留 _internal 目录。源码运行请检查 Playwright 的 Chromium 是否已安装"),
    "xianyu-format": Advice("已连接闲鱼，但程序无法识别这次返回的搜索结果",
                            "先在闲鱼网页搜索相同关键词。网页正常时，可以到「账号与抓取」试用浏览器兼容模式，再查看是否有新版", "account"),
    "xianyu-network": Advice("程序没有及时收到闲鱼的有效响应",
                             "先确认本机能打开闲鱼。需要代理时检查代理地址和连接状态，再执行任务", "account"),
    "model-credentials": Advice("模型服务拒绝了认证或当前密钥没有模型权限",
                                "检查服务地址、密钥和模型名称是否对应，确认密钥有调用该模型的权限，再测试连接", "models"),
    "model-not-found": Advice("模型服务找不到请求路径或指定模型",
                              "对照服务商文档检查 Base URL、模型名称和 API 协议格式，再测试连接", "models"),
    "model-rate-limit": Advice("模型服务限制了请求频率或额度",
                               "在服务商控制台检查剩余额度和限流状态，等限制解除后再测试", "models"),
    "model-request": Advice("模型服务拒绝了当前请求格式",
                            "检查 API 协议与模型名称。测试图片时，请确认选的模型支持图片输入", "models"),
    "model-unavailable": Advice("模型服务暂时无法处理请求",
                                "确认服务商运行状态，服务恢复后再测试连接", "models"),
    "model-network": Advice("模型服务连接失败或响应超时",
                            "检查 Base URL、网络和代理，再到模型设置重新测试连接", "models"),
    "model-format": Advice("模型响应没有返回可用的内容或格式与设置不匹配",
                           "确认服务商支持所选协议。在模型设置先测试连接，再重试分析", "models"),
    "expired-run": Advice("本轮执行达到运行时限，待处理的内容还没有完成",
                          "可再次执行任务。经常延后时，在「运行资源」检查每轮工作量与超时设置", "resources"),
    "deferred-work": Advice("本轮仍有待处理项目，程序保留了进度",
                             "可再次执行任务，或等待下一轮定时运行", "resources"),
    "configuration-changed": Advice("运行期间模型设置发生变化，剩余分析需要使用新配置",
                                    "确认模型设置已保存并能通过测试连接，再次执行任务", "models"),
    "search-error": Advice("本轮搜索没有完成，现有记录缺少更具体的原因",
                           "先确认闲鱼网页能登录和搜索，再执行一次。仍失败时，查看运行日志中的对应时间", "account"),
    "step-error": Advice("本轮有一步没有完成，现有记录缺少更具体的原因",
                         "稍后执行一次。重复失败时，查看同一时间的运行日志"),
}

_CRAWLER_TYPES = {
    CrawlerVerificationError: "xianyu-verification",
    CrawlerLoginRequiredError: "xianyu-login-required",
    CrawlerAuthError: "xianyu-login",
    CrawlerBrowserError: "browser-unavailable",
    CrawlerResponseError: "xianyu-format",
    CrawlerNetworkError: "xianyu-network",
}
_DETAIL_ADVICE = {
    "xianyu-verification": Advice("闲鱼要求人工验证，暂时无法更新商品规格",
                                  "在已登录的浏览器打开这件商品，按闲鱼页面完成验证后再重新分析", "account"),
    "xianyu-format": Advice("网页打开了，但未获取到可识别的商品详情",
                            "在闲鱼打开这件商品，确认详情仍可访问，再重新分析。持续失败时检查是否有新版"),
}
_LEGACY_TYPES = {kind.__name__: code for kind, code in _CRAWLER_TYPES.items()}
_LEGACY_TYPES["_TokenExpired"] = "xianyu-login"
_ACTIONS = {
    "account": ("账号与抓取", "/settings#account"),
    "models": ("模型设置", "/settings#models"),
    "resources": ("运行资源", "/settings#resources"),
}


def _model_http_code(status):
    if status in (401, 403):
        return "model-credentials"
    if status == 404:
        return "model-not-found"
    if status == 429:
        return "model-rate-limit"
    return "model-unavailable" if status >= 500 else "model-request"


def explain_failure(error, stage=""):
    """Explain new and legacy work records using public messages and local links."""
    error = error or {}
    kind = error.get("type")
    status = error.get("http_status")
    if type(status) is not int or not 400 <= status <= 599:
        status = None
    code = error.get("code") or _LEGACY_TYPES.get(kind)
    if not code and kind == "HTTPStatusError":
        old_status = re.search(r"HTTP ([45][0-9]{2})\b", str(error.get("message", "")))
        status = int(old_status[1]) if old_status else status
        code = _model_http_code(status) if status else "model-request"
    if not code:
        code = {"search": "search-error", "analyze": "model-format"}.get(stage, "step-error")
    advice = _ADVICE.get(code, _ADVICE["step-error"])
    if stage == "detail":
        advice = _DETAIL_ADVICE.get(code, advice)
    reason = f"{advice.reason}（HTTP {status}）" if status else advice.reason
    label, url = _ACTIONS.get(advice.area, ("", ""))
    return {"code": code, "reason": reason, "recovery": advice.recovery, "action": label, "url": url}


def public_failure(exc, stage=""):
    """Describe failures without including response bodies, URLs or credentials."""
    kind = type(exc).__name__
    code = next((key for error, key in _CRAWLER_TYPES.items() if isinstance(exc, error)), None)
    result = {"type": kind}
    if isinstance(exc, httpx.HTTPStatusError):
        result["http_status"] = exc.response.status_code
        code = _model_http_code(exc.response.status_code)
    elif not code and isinstance(exc, (TimeoutError, httpx.RequestError)):
        code = "model-network" if stage == "analyze" else "xianyu-network" if stage == "search" else "step-error"
    if code:
        result["code"] = code
    advice = explain_failure(result, stage)
    return {**result, "code": advice["code"], "message": f"{advice['reason']}。{advice['recovery']}"}
