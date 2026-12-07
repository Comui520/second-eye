import json
import os
import re
import threading
import time
from collections import deque
from contextlib import ExitStack, contextmanager
from typing import Callable, Optional
from urllib.parse import parse_qs, quote, urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

from goodprice.crawler import selectors as sel
from goodprice.crawler.base import (
    CrawlerAuthError,
    CrawlerBrowserError,
    CrawlerNetworkError,
    CrawlerResponseError,
    CrawlerVerificationError,
    ListingData,
    ListingDetail,
    SellerData,
)
from goodprice.crawler.constants import (
    GOOFISH_ORIGIN,
    NAV_TIMEOUT_MS,
    SELECTOR_TIMEOUT_MS,
    SELLER_DETAIL_SETTLE_MS,
    SELLER_SETTLE_MS,
    USER_AGENT,
)
from goodprice.crawler.mtop import SEARCH_API, MtopSearchClient, check_search_response, parse_cookie
from goodprice.crawler.offers import parse_pc_detail_offers
from goodprice.crawler.parser import (
    extract_id,
    parse_detail_html,
    parse_search_html,
    parse_search_page,
    parse_seller_html,
)
from goodprice.crawler.publication import THREE_DAYS_MINUTES

SEARCH_URL = f"{GOOFISH_ORIGIN}/search?q={{keyword}}&spm=a21ybx.search.searchInput.0"
SEARCH_ATTEMPTS = 3
SEARCH_ATTEMPT_GAP_MS = 5000
DETAIL_RESPONSE_PATH = "/h5/mtop.taobao.idle.pc.detail/"
DETAIL_RESPONSE_VERSION = re.compile(r"\d+(?:\.\d+)*/?")
FILTER_TIMEOUT_MS = 8000
RELEASE_FILTER = re.compile(r"^(?:新发布|最新发布)$")
RECENT_LABEL = r"(?:近\s*)?[3三]\s*天内(?:发布)?"
RELEASE_OPTIONS = re.compile(rf"^(?:最新|{RECENT_LABEL})$")
RELEASE_CONTROLS = re.compile(rf"^(?:新发布|最新发布|最新|{RECENT_LABEL})$")
RECENT_FILTER = re.compile(rf"^{RECENT_LABEL}$")
LOGIN_FRAME = "iframe[src*='passport.goofish.com/mini_login']"
VERIFY_FRAME = "iframe[src*='sec.taobao.com'], iframe[src*='punish'], iframe[src*='captcha']"
ACCESS_NOTICES = "[role='dialog'], [role='alert'], .baxia-dialog"
VERIFY_MARKERS = ("安全验证", "滑动验证", "人机验证", "访问被拒绝", "访问频繁")
LOGIN_MARKERS = ("请先登录", "请登录后", "扫码登录", "登录后查看", "登录后继续")
EMPTY_MARKERS = ("小闲鱼没有找到你想要的宝贝", "没有找到相关商品", "未找到相关商品")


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
        try:
            self._browser = playwright.chromium.launch(**options)
        except PlaywrightError:
            raise CrawlerBrowserError("内置浏览器启动失败，请检查安装") from None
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
    def _matches_browser_search(response, keyword, latest, clicked_at):
        if f"/h5/{SEARCH_API}/" not in response.url or response.request.method != "POST":
            return False
        try:
            body = json.loads(parse_qs(response.request.post_data or "").get("data", [""])[0])
        except (ValueError, TypeError):
            return False
        if not isinstance(body, dict) or body.get("keyword") != keyword:
            return False
        if latest:
            return body.get("sortField") == "create" and body.get("sortValue") == "desc"
        return (response.request.timing["startTime"] >= clicked_at
                and (body.get("fromFilter") is True or body.get("fromFilter") == "true"))

    @staticmethod
    def _check_search_access(page, status=None):
        address = urlsplit(page.url or "")
        if (status in (403, 429) or address.hostname == "sec.taobao.com"
                or page.locator(VERIFY_FRAME).filter(visible=True).count()):
            raise CrawlerVerificationError("闲鱼要求人工验证或暂时拒绝访问")
        if (status == 401 or "login" in address.path.lower() or address.hostname == "passport.goofish.com"
                or page.locator(LOGIN_FRAME).filter(visible=True).count()):
            raise CrawlerAuthError("闲鱼登录已失效，请重新登录")
        if status and status >= 400:
            raise CrawlerNetworkError("闲鱼搜索页暂时不可用")
        try:
            body_text = page.inner_text("body", timeout=2000)[:4000]
        except (PlaywrightError, TimeoutError):
            body_text = ""
        notices = page.locator(ACCESS_NOTICES).filter(visible=True).all_inner_texts()
        has_cards = (page.locator(sel.RESULT_CARD).filter(visible=True).count()
                     or page.locator(sel.RESULT_CARD_FALLBACK).filter(visible=True).count())
        access_text = "\n".join(notices) if has_cards else body_text
        if any(marker in access_text for marker in VERIFY_MARKERS):
            raise CrawlerVerificationError("闲鱼要求人工验证或暂时拒绝访问")
        if any(marker in access_text for marker in LOGIN_MARKERS):
            raise CrawlerAuthError("闲鱼提示登录后搜索")
        return body_text

    def _filtered_browser_rows(self, page, keyword):
        try:
            page.get_by_text(RELEASE_CONTROLS).filter(visible=True).first.wait_for(timeout=FILTER_TIMEOUT_MS)
            trigger = page.get_by_text(RELEASE_FILTER).filter(visible=True).first
            if trigger.is_visible():
                trigger.click(timeout=FILTER_TIMEOUT_MS)
            page.get_by_text(RELEASE_OPTIONS).filter(visible=True).first.wait_for(timeout=FILTER_TIMEOUT_MS)
        except (PlaywrightTimeout, TimeoutError):
            # A page without either release control can still supply ordinary search results.
            return None, True
        latest = page.get_by_text("最新", exact=True).filter(visible=True).first
        use_latest = latest.is_visible()
        option = latest if use_latest else page.get_by_text(RECENT_FILTER).filter(visible=True).first
        clicked_at = int(time.time() * 1000)
        try:
            with page.expect_response(lambda response: self._matches_browser_search(response, keyword, use_latest, clicked_at),
                                      timeout=FILTER_TIMEOUT_MS) as pending:
                option.click(timeout=FILTER_TIMEOUT_MS)
            response = pending.value
        except (PlaywrightTimeout, TimeoutError):
            self._check_search_access(page)
            if use_latest:
                raise CrawlerResponseError("未收到最新发布时间排序的搜索响应") from None
            return None, True
        self._check_search_access(page, getattr(response, "status", None))
        try:
            payload = response.json()
            check_search_response(payload)
            result = parse_search_page(payload)
        except (ValueError, CrawlerResponseError):
            return None, True
        if use_latest:
            self.last_search_info["sort"] = "create_desc"
        else:
            self.last_search_info["window_minutes"] = THREE_DAYS_MINUTES
        return result.items, result.has_next or result.incomplete

    def _browser_dom_rows(self, page):
        self._check_search_access(page)
        card_selector = sel.RESULT_CARD
        try:
            page.wait_for_selector(card_selector, timeout=SELECTOR_TIMEOUT_MS)
        except (PlaywrightTimeout, TimeoutError):
            body_text = self._check_search_access(page)
            if page.locator(sel.RESULT_CARD_FALLBACK).count() > 0:
                card_selector = sel.RESULT_CARD_FALLBACK
            elif any(marker in body_text for marker in EMPTY_MARKERS):
                return []
            elif "加载中" in body_text:
                raise CrawlerResponseError("闲鱼搜索页一直显示加载中") from None
            else:
                raise CrawlerResponseError("闲鱼搜索页未显示可识别的商品或空结果") from None
        self._check_search_access(page)
        rows = parse_search_html(page.content(), card_selector=card_selector)
        if not rows:
            raise CrawlerResponseError("闲鱼商品卡片格式无法识别")
        return rows

    def _search_browser(self, keyword, max_items, attempts):
        """Read the results of the release controls that the current page exposes."""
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
                try:
                    response = page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
                except PlaywrightError:
                    self._check_search_access(page)
                    raise CrawlerNetworkError("打开闲鱼搜索页失败") from None
                self._check_search_access(page, getattr(response, "status", None))
                rows, has_next = self._filtered_browser_rows(page, keyword)
                self.last_search_info["pages"] = 1
                self.last_search_info["truncated"] |= has_next
                if rows is None:
                    rows = self._browser_dom_rows(page)
                for item in rows:
                    seen.setdefault(item.external_id, item)
                if len(seen) >= max_items or not rows:
                    break
            rows = list(seen.values())[:max_items]
            self.last_search_info["truncated"] |= len(seen) > max_items
            self.last_search_info["published_count"] = sum(row.published_at is not None for row in rows)
            return rows

    def fetch_detail(self, url: str) -> ListingDetail:
        with self._open_page() as page:
            responses = deque(maxlen=4)

            def observe_detail(response):
                address = urlsplit(response.url)
                if (address.scheme == "https" and address.hostname == "h5api.m.goofish.com"
                        and address.path.startswith(DETAIL_RESPONSE_PATH)
                        and DETAIL_RESPONSE_VERSION.fullmatch(address.path[len(DETAIL_RESPONSE_PATH):])):
                    responses.append(response)

            page.on("response", observe_detail)
            try:
                document = page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            except PlaywrightError:
                self._check_detail_access(page)
                raise CrawlerNetworkError("打开闲鱼商品详情失败") from None
            self._check_detail_access(page, getattr(document, "status", None))
            try:
                page.wait_for_selector(f"{sel.DETAIL_DESC}, {LOGIN_FRAME}, {VERIFY_FRAME}", timeout=SELECTOR_TIMEOUT_MS)
            except (PlaywrightTimeout, TimeoutError):
                pass  # 缺少描述时仍可使用结构化规格或已有页面证据。
            self._check_detail_access(page)
            detail = parse_detail_html(page.content())
            item_id = extract_id(url)
            if item_id:
                for response in reversed(tuple(responses)):
                    if response.status in (403, 429):
                        raise CrawlerVerificationError("闲鱼要求人工验证或暂时拒绝访问商品详情")
                    if response.status == 401:
                        raise CrawlerAuthError("闲鱼商品详情要求重新登录")
                    try:
                        payload = response.json()
                        check_search_response(payload)
                    except CrawlerAuthError:
                        raise
                    except (PlaywrightError, ValueError, RuntimeError):
                        continue
                    offers = parse_pc_detail_offers(payload, item_id, detail.offers)
                    if offers:
                        detail.offers = offers
                        return detail
            if not (detail.description or detail.image_urls or detail.seller_uid or detail.variants or
                    any(claim.kind != "unknown" for offer in detail.offers for claim in offer.claims)):
                raise CrawlerResponseError("闲鱼商品详情未加载成功，或页面格式已变化")
            return detail

    @staticmethod
    def _check_detail_access(page, status=None):
        address = urlsplit(page.url or "")
        notices = "\n".join(page.locator(ACCESS_NOTICES).filter(visible=True).all_inner_texts())
        if (status in (403, 429) or address.hostname == "sec.taobao.com"
                or page.locator(VERIFY_FRAME).filter(visible=True).count()
                or any(marker in notices for marker in VERIFY_MARKERS)):
            raise CrawlerVerificationError("闲鱼要求人工验证或暂时拒绝访问商品详情")
        if (status == 401 or "login" in address.path.lower() or address.hostname == "passport.goofish.com"
                or page.locator(LOGIN_FRAME).filter(visible=True).count()
                or any(marker in notices for marker in LOGIN_MARKERS)):
            raise CrawlerAuthError("闲鱼商品详情要求重新登录")
        if status and status >= 400:
            raise CrawlerNetworkError("闲鱼商品详情页暂时不可用")

    def fetch_seller(self, user_id: str) -> SellerData:
        with self._open_page() as page:
            url = f"{GOOFISH_ORIGIN}/personal?userId={quote(user_id)}"
            document = page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            self._check_detail_access(page, getattr(document, "status", None))
            page.wait_for_timeout(SELLER_SETTLE_MS)
            self._check_detail_access(page)
            page.evaluate(
                "() => { const re = /信用及评价/; "
                "const el = [...document.querySelectorAll('*')].find(e => e.children.length === 0 && re.test(e.textContent)); "
                "if (el) { el.click(); return true; } return false; }"
            )
            page.wait_for_timeout(SELLER_DETAIL_SETTLE_MS)
            self._check_detail_access(page)
            return parse_seller_html(page.content(), user_id)
