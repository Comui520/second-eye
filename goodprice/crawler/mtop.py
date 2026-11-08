"""Authenticated, bounded PC search using the marketplace's H5 Mtop protocol."""
import hashlib
import json
import threading
import time
from datetime import datetime, timezone
from http.cookies import SimpleCookie

import httpx

from goodprice.crawler.base import CrawlerAuthError, CrawlerResponseError, CrawlerVerificationError
from goodprice.crawler.constants import GOOFISH_ORIGIN, USER_AGENT
from goodprice.crawler.parser import parse_search_response

SEARCH_API = "mtop.taobao.idlemtopsearch.pc.search"
SEARCH_ENDPOINT = f"https://h5api.m.goofish.com/h5/{SEARCH_API}/1.0/"
APP_KEY = "34839810"
LOGIN_COOKIES = ("unb", "sn", "uc1", "lgc")


class _TokenExpired(CrawlerAuthError):
    """A token handshake can be renewed once without retrying a denied request."""


def parse_cookie(cookie: str) -> dict[str, str]:
    values = {}
    for part in cookie.split(";"):
        name, separator, value = part.strip().partition("=")
        if separator and name:
            values[name] = value
    return values


def response_code(payload) -> str:
    if not isinstance(payload, dict):
        return ""
    ret = payload.get("ret", [])
    return " ".join(str(value) for value in ret).upper() if isinstance(ret, list) else str(ret).upper()


def check_search_response(payload):
    """Never include server bodies, request URLs or credentials in public errors."""
    code = response_code(payload)
    data = payload.get("data") if isinstance(payload, dict) else None
    redirect = str(data.get("url", "")) if isinstance(data, dict) else ""
    if any(marker in code for marker in ("VALIDATE", "RGV587", "ILLEGAL_ACCESS", "ACCESS_DENIED", "验证", "被挤爆")):
        raise CrawlerVerificationError("闲鱼要求人工验证或拒绝访问，请在浏览器处理后重试")
    if any(marker in code for marker in ("SESSION", "LOGIN", "登录")) or "login" in redirect.lower():
        raise CrawlerAuthError("闲鱼登录态或令牌已失效，请重新登录")
    if "FAIL_SYS_TOKEN" in code:
        raise _TokenExpired("闲鱼令牌失效，自动续期未成功，请重新登录")
    if not code.startswith("SUCCESS"):
        if code:
            raise RuntimeError("闲鱼搜索接口返回错误，本轮已停止")
        raise CrawlerResponseError("闲鱼搜索响应结构无法识别")


class MtopSearchClient:
    def __init__(self, cookie, proxy="", search_pages=2, request_interval_seconds=10,
                 cookie_update=None, transport=None, clock=time.time, sleep=time.sleep):
        self.cookie, self.proxy = cookie, proxy
        self.search_pages = max(1, min(10, int(search_pages)))
        self.request_interval_seconds = max(0, float(request_interval_seconds))
        self.cookie_update, self.transport = cookie_update, transport
        self.clock, self.sleep = clock, sleep
        self._last_request_at = None
        self._lock = threading.Lock()
        self.last_search_info = {}

    def _absorb_cookies(self, response):
        values = parse_cookie(self.cookie)
        before = dict(values)
        for header in response.headers.get_list("set-cookie"):
            parsed = SimpleCookie()
            try:
                parsed.load(header)
            except Exception:
                continue
            for name, morsel in parsed.items():
                domain = morsel["domain"].lower().lstrip(".")
                if domain and domain != "goofish.com" and not domain.endswith(".goofish.com"):
                    continue
                # Retain user and risk cookies. Empty server values are not a login reset.
                if morsel.value:
                    values[name] = morsel.value
        if values == before:
            return
        updated = "; ".join(f"{name}={value}" for name, value in values.items())
        if self.cookie_update and self.cookie_update(self.cookie, updated) is False:
            raise CrawlerAuthError("登录凭据已被更新，本轮旧会话已停止")
        self.cookie = updated

    def _request(self, client, body):
        if self._last_request_at is not None:
            wait = self._last_request_at + self.request_interval_seconds - self.clock()
            if wait > 0:
                self.sleep(wait)
        self._last_request_at = self.clock()
        timestamp = str(int(self.clock() * 1000))
        token = parse_cookie(self.cookie).get("_m_h5_tk", "").split("_", 1)[0]
        data = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        sign = hashlib.md5(f"{token}&{timestamp}&{APP_KEY}&{data}".encode()).hexdigest()
        try:
            response = client.post(SEARCH_ENDPOINT, params={
                "jsv": "2.7.2", "appKey": APP_KEY, "t": timestamp, "sign": sign,
                "api": SEARCH_API, "v": "1.0", "type": "originaljson", "dataType": "json",
                "timeout": "20000", "sessionOption": "AutoLoginOnly", "accountSite": "xianyu",
            }, data={"data": data}, headers={
                "User-Agent": USER_AGENT, "Referer": GOOFISH_ORIGIN + "/", "Origin": GOOFISH_ORIGIN,
                "Cookie": self.cookie,
            })
        except httpx.HTTPError:
            raise RuntimeError("闲鱼搜索网络请求失败，请稍后重试") from None
        self._absorb_cookies(response)
        if response.status_code == 401:
            raise CrawlerAuthError("闲鱼要求重新登录")
        if response.status_code in (403, 429):
            raise CrawlerVerificationError("闲鱼拒绝访问或要求验证，请稍后在浏览器处理")
        location = response.headers.get("location", "").lower()
        if "login" in location or "passport.goofish.com" in location:
            raise CrawlerAuthError("闲鱼要求重新登录")
        if any(marker in location for marker in ("sec.taobao.com", "punish", "captcha")):
            raise CrawlerVerificationError("闲鱼要求人工验证，请在浏览器处理")
        if 300 <= response.status_code < 400:
            raise RuntimeError("闲鱼搜索请求被重定向，本轮已停止")
        if response.status_code >= 400:
            raise RuntimeError("闲鱼搜索服务暂时不可用")
        try:
            return response.json()
        except ValueError:
            text = response.text[:10000]
            if any(marker in text for marker in ("人机验证", "滑动验证", "安全验证", "验证码", "访问被拒绝")):
                raise CrawlerVerificationError("闲鱼要求人工验证，请在浏览器处理") from None
            if any(marker in text for marker in ("请登录", "扫码登录", "mini_login")):
                raise CrawlerAuthError("闲鱼要求重新登录") from None
            raise CrawlerResponseError("闲鱼搜索响应结构无法识别") from None

    def search(self, keyword, max_items=30):
        with self._lock:
            return self._search(keyword, max(0, int(max_items)))

    def _search(self, keyword, max_items):
        self.last_search_info = {"source": "http", "sort": "create_desc", "truncated": False,
                                 "pages": 0, "published_count": 0}
        cookies = parse_cookie(self.cookie)
        if not any(cookies.get(name) for name in LOGIN_COOKIES):
            raise CrawlerAuthError("尚未配置闲鱼登录凭据，请先登录")
        if not max_items:
            return []
        items, renewed, has_next = {}, False, False
        with httpx.Client(proxy=self.proxy or None, timeout=20, transport=self.transport,
                          trust_env=False, follow_redirects=False) as client:
            for page_number in range(1, self.search_pages + 1):
                body = {"pageNumber": page_number, "keyword": keyword, "fromFilter": True, "rowsPerPage": 30,
                        "sortField": "create", "sortValue": "desc", "searchReqFromPage": "pcSearch",
                        "customDistance": "", "gps": "", "customGps": "", "propValueStr": {"searchFilter": ""},
                        "extraFilterValue": "{}", "userPositionJson": "{}"}
                payload = self._request(client, body)
                try:
                    check_search_response(payload)
                except _TokenExpired:
                    if renewed:
                        raise
                    renewed = True
                    payload = self._request(client, body)
                check_search_response(payload)
                rows = parse_search_response(payload, datetime.fromtimestamp(self.clock(), timezone.utc))
                raw_rows = payload["data"]["resultList"]
                info = payload["data"].get("resultInfo") or {}
                has_next = info.get("hasNextPage") if isinstance(info, dict) else None
                if has_next is None:
                    has_next = len(raw_rows) >= 30
                has_next = has_next is True or str(has_next).lower() == "true"
                for row in rows:
                    items.setdefault(row.external_id, row)
                self.last_search_info["pages"] = page_number
                self.last_search_info["truncated"] = len(items) > max_items or has_next
                if len(items) >= max_items or not has_next or not raw_rows:
                    break
        rows = list(items.values())[:max_items]
        self.last_search_info["published_count"] = sum(row.published_at is not None for row in rows)
        return rows
