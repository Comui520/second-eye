import json
import os
import threading
from contextlib import ExitStack, contextmanager
from typing import Callable, Optional
from urllib.parse import parse_qs, quote

from playwright.sync_api import sync_playwright

from goodprice.crawler import selectors as sel
from goodprice.crawler.base import (
    CrawlerAuthError,
    CrawlerResponseError,
    ListingData,
    ListingDetail,
    SellerData,
)
from goodprice.crawler.constants import (
    GOOFISH_ORIGIN,
    NAV_TIMEOUT_MS,
    RENDER_SETTLE_MS,
    SELECTOR_TIMEOUT_MS,
    SELLER_DETAIL_SETTLE_MS,
    SELLER_SETTLE_MS,
    USER_AGENT,
)
from goodprice.crawler.mtop import SEARCH_API, MtopSearchClient, check_search_response, parse_cookie
from goodprice.crawler.parser import (
    parse_detail_html,
    parse_search_html,
    parse_search_response,
    parse_seller_html,
)

SEARCH_URL = f"{GOOFISH_ORIGIN}/search?q={{keyword}}&spm=a21ybx.search.searchInput.0"
SEARCH_ATTEMPTS = 3
SEARCH_ATTEMPT_GAP_MS = 5000


class XianyuAdapter:
    platform = "xianyu"

    def __init__(
        self,
        cookie: str = "",
        proxy: str = "",
        headless: bool = True,
        playwright_factory: Optional[Callable] = None,
        search_backend: str = "browser",
        search_pages: int = 2,
        request_interval_seconds: float = 10,
        cookie_update: Optional[Callable] = None,
    ):
        if search_backend not in {"browser", "http", "auto"}:
            raise ValueError("不支持的搜索后端")
        self.cookie = cookie
        self.proxy = proxy
        self.headless = headless
        self._playwright_factory = playwright_factory or sync_playwright
        self._browser = None
        self._owner = None
        self._session_lock = threading.Lock()
        self._stack = None
        self.search_backend = search_backend
        self._cookie_update = cookie_update
        self._http = MtopSearchClient(cookie, proxy, search_pages, request_interval_seconds, self._update_cookie)
        self.last_search_info = {}

    def _cookies(self) -> dict[str, str]:
        return parse_cookie(self.cookie or "")

    def _update_cookie(self, expected, updated):
        if self.cookie != expected:
            return False
        if self._cookie_update and self._cookie_update(expected, updated) is False:
            return False
        self.cookie = updated
        return True

    @contextmanager
    def session(self):
        if not self._session_lock.acquire(blocking=False):
            raise RuntimeError("Browser session already has an owning thread")
        try:
            with self._session():
                yield self
        finally:
            self._session_lock.release()

    @contextmanager
    def _session(self):
        if self._owner is not None:
            raise RuntimeError("Browser session already has an owning thread")
        with ExitStack() as stack:
            self._owner = threading.get_ident()
            self._stack = stack
            try:
                if self.search_backend == "browser":
                    self._ensure_browser()
                yield self
            finally:
                try:
                    stack.close()
                finally:
                    self._browser, self._owner, self._stack = None, None, None

    def _ensure_browser(self):
        if self._browser is not None:
            return
        playwright = self._stack.enter_context(self._playwright_factory())
        options = {"headless": self.headless, "proxy": {"server": self.proxy} if self.proxy else None}
        if os.environ.get("SECOND_EYE_BUNDLED_BROWSER") == "1":
            options["channel"] = "chromium"
        self._browser = playwright.chromium.launch(**options)
        self._stack.callback(self._browser.close)

    @contextmanager
    def _open_page(self):
        if self._owner is None:
            with self.session(), self._open_page() as page:
                yield page
            return
        if self._owner != threading.get_ident():
            raise RuntimeError("Browser must be used by its owning thread")
        self._ensure_browser()
        context = self._browser.new_context(user_agent=USER_AGENT)
        try:
            context.add_cookies([
                {"name": k, "value": v, "domain": ".goofish.com", "path": "/"}
                for k, v in self._cookies().items()])
            yield context.new_page()
        finally:
            context.close()

    def search(
        self, keyword: str, max_items: int = 30, attempts: int = SEARCH_ATTEMPTS
    ) -> list[ListingData]:
        if self._owner is not None and self._owner != threading.get_ident():
            raise RuntimeError("Crawler session must be used by its owning thread")
        if self.search_backend != "browser":
            self._http.cookie = self.cookie
            try:
                return self._http.search(keyword, max_items)
            except CrawlerResponseError:
                if self.search_backend != "auto":
                    raise
            finally:
                self.last_search_info = dict(self._http.last_search_info)
        return self._search_browser(keyword, max_items, attempts)

    @staticmethod
    def _latest_search_response(response, keyword):
        if f"/h5/{SEARCH_API}/" not in response.url or response.request.method != "POST":
            return False
        try:
            body = json.loads(parse_qs(response.request.post_data or "").get("data", [""])[0])
        except (ValueError, TypeError):
            return False
        return (isinstance(body, dict) and body.get("keyword") == keyword
                and body.get("sortField") == "create" and body.get("sortValue") == "desc")

    def _latest_browser_rows(self, page, keyword):
        trigger = page.get_by_text("新发布", exact=True)
        try:
            trigger.first.wait_for(state="visible", timeout=SELECTOR_TIMEOUT_MS)
        except Exception:
            trigger = page.get_by_text("最新发布", exact=True)
            try:
                trigger.first.wait_for(state="visible", timeout=SELECTOR_TIMEOUT_MS)
            except Exception:
                raise CrawlerResponseError("未找到最新发布筛选入口，无法确认搜索排序") from None
        try:
            trigger.first.click(timeout=SELECTOR_TIMEOUT_MS)
            with page.expect_response(lambda response: self._latest_search_response(response, keyword),
                                      timeout=SELECTOR_TIMEOUT_MS) as pending:
                page.get_by_text("最新", exact=True).first.click(timeout=SELECTOR_TIMEOUT_MS)
            response = pending.value
        except Exception:
            raise CrawlerResponseError("未收到最新发布时间排序的搜索响应") from None
        try:
            payload = response.json()
        except ValueError:
            return None, True
        check_search_response(payload)
        try:
            rows = parse_search_response(payload)
        except CrawlerResponseError:
            return None, True
        info = payload["data"].get("resultInfo") or {}
        has_next = info.get("hasNextPage", len(payload["data"]["resultList"]) >= 30) if isinstance(info, dict) else True
        return rows, has_next is True or str(has_next).lower() == "true"

    @staticmethod
    def _browser_dom_rows(page):
        card_selector = sel.RESULT_CARD
        try:
            page.wait_for_selector(card_selector, timeout=SELECTOR_TIMEOUT_MS)
        except Exception:
            if page.locator(sel.RESULT_CARD_FALLBACK).count() > 0:
                card_selector = sel.RESULT_CARD_FALLBACK
            else:
                try:
                    body_text = page.inner_text("body")[:300]
                except Exception:
                    body_text = ""
                if "加载中" in body_text:
                    raise CrawlerAuthError("搜索结果一直显示加载中，请检查登录态后重试") from None
                raise CrawlerResponseError("未找到商品卡片，请检查页面或人工验证状态") from None
        page.wait_for_timeout(RENDER_SETTLE_MS)
        return parse_search_html(page.content(), card_selector=card_selector)

    def _search_browser(self, keyword, max_items, attempts):
        """Use latest-sorted responses, retaining DOM as a schema compatibility fallback."""
        self.last_search_info = {"source": "browser", "sort": "unverified", "truncated": False,
                                 "pages": 0, "published_count": 0}
        if max_items <= 0:
            return []
        seen: dict[str, ListingData] = {}
        with self._open_page() as page:
            url = SEARCH_URL.format(keyword=quote(keyword))
            for attempt in range(max(1, attempts)):
                if attempt:
                    page.wait_for_timeout(SEARCH_ATTEMPT_GAP_MS)
                page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
                if "login" in (page.url or ""):
                    raise CrawlerAuthError("闲鱼 Cookie 已失效或未登录，请重新获取")
                rows, has_next = self._latest_browser_rows(page, keyword)
                self.last_search_info["sort"] = "create_desc"
                self.last_search_info["pages"] = 1
                self.last_search_info["truncated"] = has_next
                if rows is None:
                    rows = self._browser_dom_rows(page)
                for item in rows:
                    seen.setdefault(item.external_id, item)
                if len(seen) >= max_items:
                    break
            rows = list(seen.values())[:max_items]
            self.last_search_info["truncated"] |= len(seen) > max_items
            self.last_search_info["published_count"] = sum(row.published_at is not None for row in rows)
            return rows

    def fetch_detail(self, url: str) -> ListingDetail:
        with self._open_page() as page:
            page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            if "login" in (page.url or ""):
                raise CrawlerAuthError("闲鱼 Cookie 已失效或未登录，请重新获取")
            try:
                page.wait_for_selector(sel.DETAIL_DESC, timeout=SELECTOR_TIMEOUT_MS)
            except Exception:
                pass  # 描述缺失时仍解析
            return parse_detail_html(page.content())

    def fetch_seller(self, user_id: str) -> SellerData:
        with self._open_page() as page:
            url = f"{GOOFISH_ORIGIN}/personal?userId={quote(user_id)}"
            page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            if "login" in (page.url or ""):
                raise CrawlerAuthError("闲鱼 Cookie 已失效或未登录，请重新获取")
            page.wait_for_timeout(SELLER_SETTLE_MS)
            page.evaluate(
                "() => { const re = /信用及评价/; "
                "const el = [...document.querySelectorAll('*')].find(e => e.children.length === 0 && re.test(e.textContent)); "
                "if (el) { el.click(); return true; } return false; }"
            )
            page.wait_for_timeout(SELLER_DETAIL_SETTLE_MS)
            return parse_seller_html(page.content(), user_id)
