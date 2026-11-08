import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from goodprice.crawler import selectors as sel
from goodprice.crawler.base import CrawlerAuthError
from goodprice.crawler.xianyu import XianyuAdapter

FIXTURE = Path(__file__).parent / "fixtures" / "xianyu_search.html"
DETAIL_FIXTURE = Path(__file__).parent / "fixtures" / "xianyu_detail.html"
SELLER_FIXTURE = Path(__file__).parent / "fixtures" / "xianyu_seller.html"


class FakePage:
    def __init__(
        self,
        html,
        url="https://www.goofish.com/search?q=test",
        wait_ok=True,
        body_text="",
        fallback_count=0,
        htmls=None,
    ):
        self._html = html
        self._htmls = htmls or [html]
        self._idx = 0
        self.url = url
        self._wait_ok = wait_ok
        self._body_text = body_text
        self._fallback_count = fallback_count
        self.wait_calls = 0
        self._goto_count = 0
        self.clicks = []
        self.keyword = ""
        self.latest_sort_field = "create"
        self.latest_payload = None

    def goto(self, *args, **kwargs):
        self.keyword = parse_qs(urlsplit(args[0]).query).get("q", [""])[0]
        self._idx = min(self._goto_count, len(self._htmls) - 1)
        self._goto_count += 1

    def wait_for_selector(self, *args, **kwargs):
        if not self._wait_ok:
            raise TimeoutError("Timeout 30000ms exceeded")

    def wait_for_timeout(self, *args, **kwargs):
        self.wait_calls += 1

    def evaluate(self, *args, **kwargs):
        return True

    def content(self):
        return self._htmls[self._idx]

    def inner_text(self, selector):
        return self._body_text

    def locator(self, selector):
        count = self._fallback_count if selector == sel.RESULT_CARD_FALLBACK else 0
        return FakeLocator(count)

    def get_by_text(self, text, exact=False):
        return FakeTextLocator(self, text)

    def expect_response(self, predicate, **kwargs):
        page = self
        class Pending:
            def __enter__(self):
                self.value = SimpleNamespace(
                    url="https://h5api.m.goofish.com/h5/mtop.taobao.idlemtopsearch.pc.search/1.0/",
                    request=SimpleNamespace(method="POST", post_data="data=" + json.dumps({
                        "keyword": page.keyword, "sortField": page.latest_sort_field, "sortValue": "desc"})),
                    json=lambda: page.latest_payload or {"ret": ["SUCCESS::调用成功"], "data": {}},
                )
                return self
            def __exit__(self, *args):
                if not predicate(self.value):
                    raise TimeoutError("latest search response did not match")
        return Pending()


class FakeTextLocator:
    def __init__(self, page, text):
        self.page, self.text = page, text
        self.first = self

    def count(self):
        return 1

    def click(self, **kwargs):
        self.page.clicks.append(self.text)

    def wait_for(self, **kwargs):
        pass


class FakeLocator:
    def __init__(self, count):
        self._count = count

    def count(self):
        return self._count


class FakeContext:
    def __init__(self, page):
        self._page = page
        self.cookies = None

    def add_cookies(self, cookies):
        self.cookies = cookies

    def new_page(self):
        return self._page

    def close(self):
        pass


class FakeBrowser:
    def __init__(self, page):
        self._page = page
        self.context = None

    def new_context(self, **kwargs):
        self.context = FakeContext(self._page)
        return self.context

    def close(self):
        pass


class FakeChromium:
    def __init__(self, page, playwright=None):
        self._page = page
        self._playwright = playwright

    def launch(self, **kwargs):
        browser = FakeBrowser(self._page)
        if self._playwright:
            self._playwright.browser = browser
        return browser


class FakePlaywright:
    def __init__(self, page):
        self._page = page
        self.browser = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    @property
    def chromium(self):
        return FakeChromium(self._page, self)


def _adapter(page, cookie="a=1; b=2"):
    playwright = FakePlaywright(page)
    adapter = XianyuAdapter(cookie=cookie, playwright_factory=lambda: playwright)
    return adapter, playwright


def test_search_parses_and_sets_cookies():
    html = FIXTURE.read_text(encoding="utf-8")
    adapter, playwright = _adapter(FakePage(html))
    items = adapter.search("iPhone")
    assert len(items) == 2
    assert items[0].external_id == "1001"
    cookie_names = {c["name"] for c in playwright.browser.context.cookies}
    assert cookie_names == {"a", "b"}
    assert all(c["domain"] == ".goofish.com" for c in playwright.browser.context.cookies)


def test_search_raises_on_login_redirect():
    html = "<html><body></body></html>"
    page = FakePage(html, url="https://www.goofish.com/login?redirect=search")
    adapter, _ = _adapter(page)
    with pytest.raises(CrawlerAuthError):
        adapter.search("iPhone")


def test_cookie_parsing():
    adapter = XianyuAdapter(cookie="a=1; b=2")
    assert adapter._cookies() == {"a": "1", "b": "2"}
    assert XianyuAdapter(cookie="")._cookies() == {}


def test_search_raises_auth_error_when_results_stuck_loading():
    html = "<html><body>加载中...</body></html>"
    page = FakePage(html, wait_ok=False, body_text="搜索 | 加载中... | 综合")
    adapter, _ = _adapter(page)
    with pytest.raises(CrawlerAuthError, match="加载中"):
        adapter.search("iPhone")


def test_search_uses_fallback_selector_when_primary_times_out():
    html = FIXTURE.read_text(encoding="utf-8")
    page = FakePage(html, wait_ok=False, fallback_count=4)
    adapter, _ = _adapter(page)
    items = adapter.search("iPhone")
    assert len(items) == 2
    assert items[0].external_id == "1001"


def test_search_unions_multiple_attempts():
    fixture = FIXTURE.read_text(encoding="utf-8")
    junk = fixture.replace("1001", "9001").replace("1002", "9002")
    lens = fixture.replace("1001", "9003").replace("1002", "9001")
    page = FakePage(html=junk, htmls=[junk, lens])
    adapter, _ = _adapter(page)
    items = adapter.search("尼康1685")
    assert [i.external_id for i in items] == ["9001", "9002", "9003"]
    assert page.wait_calls >= 1  # 两次尝试之间有等待


def test_fetch_detail_parses_page():
    html = DETAIL_FIXTURE.read_text(encoding="utf-8")
    adapter, playwright = _adapter(FakePage(html))
    detail = adapter.fetch_detail("https://www.goofish.com/item?id=1001")
    assert "屏幕完好" in detail.description
    assert len(detail.image_urls) == 2
    assert playwright.browser.context.cookies


def test_fetch_seller_parses_page():
    html = SELLER_FIXTURE.read_text(encoding="utf-8")
    adapter, _ = _adapter(FakePage(html))
    data = adapter.fetch_seller("2672367114")
    assert data.positive_count == 133
    assert data.total_count == 194


def test_browser_latest_is_confirmed_from_actual_search_request():
    page = FakePage(FIXTURE.read_text(encoding="utf-8"))
    adapter, _ = _adapter(page)
    rows = adapter.search("相机", attempts=1)
    assert len(rows) == 2 and page.clicks == ["新发布", "最新"]
    assert adapter.last_search_info["sort"] == "create_desc"


def test_browser_does_not_claim_latest_when_sort_request_is_wrong():
    page = FakePage(FIXTURE.read_text(encoding="utf-8"))
    page.latest_sort_field = "modify"
    adapter, _ = _adapter(page)
    with pytest.raises(RuntimeError):
        adapter.search("相机", attempts=1)


def test_browser_structured_response_supplies_actual_publication_time():
    from datetime import datetime

    from test_crawler_mtop import item, payload
    page = FakePage(FIXTURE.read_text(encoding="utf-8"))
    page.latest_payload = payload([item("9001")])
    adapter, _ = _adapter(page)
    rows = adapter.search("相机", attempts=1)
    assert [row.external_id for row in rows] == ["9001"]
    assert rows[0].published_at == datetime(2026, 11, 8, 3, 59)
    assert adapter.last_search_info["published_count"] == 1


@pytest.mark.parametrize("items, expected_ids", [([], []), (["9001"], ["9001"])])
def test_browser_uses_latest_response_even_without_initial_dom_cards(items, expected_ids):
    from test_crawler_mtop import item, payload

    page = FakePage("", wait_ok=False)
    page.latest_payload = payload([item(item_id) for item_id in items])
    adapter, _ = _adapter(page)
    assert [row.external_id for row in adapter.search("相机", attempts=1)] == expected_ids


def test_browser_failure_does_not_expose_page_body():
    page = FakePage("", wait_ok=False, body_text="private-browser-content")
    adapter, _ = _adapter(page)
    with pytest.raises(RuntimeError) as exc:
        adapter.search("相机", attempts=1)
    assert "private-browser-content" not in str(exc.value)


@pytest.mark.parametrize("backend", ["auto", "http"])
def test_auto_http_session_never_starts_playwright(monkeypatch, backend):
    import httpx
    from test_crawler_mtop import COOKIE, item, payload

    from goodprice.crawler import mtop
    real_client = httpx.Client
    monkeypatch.setattr(mtop.httpx, "Client", lambda **kwargs: real_client(
        **{**kwargs, "transport": httpx.MockTransport(lambda request: httpx.Response(200, json=payload([item()])))}))
    def unexpected():
        raise AssertionError("HTTP search must not start Playwright")
    adapter = XianyuAdapter(COOKIE, search_backend=backend, playwright_factory=unexpected)
    with adapter.session():
        assert adapter.search("相机")[0].external_id == "1001"
    assert adapter.last_search_info["source"] == "http"


@pytest.mark.parametrize("code", ["FAIL_SYS_SESSION_EXPIRED", "FAIL_SYS_USER_VALIDATE"])
def test_auto_does_not_fallback_on_authentication_or_verification(monkeypatch, code):
    import httpx
    from test_crawler_mtop import COOKIE

    from goodprice.crawler import mtop
    real_client = httpx.Client
    monkeypatch.setattr(mtop.httpx, "Client", lambda **kwargs: real_client(
        **{**kwargs, "transport": httpx.MockTransport(lambda request: httpx.Response(200, json={"ret": [code]}))}))
    def unexpected():
        raise AssertionError("must not launch browser on auth failure")
    adapter = XianyuAdapter(COOKIE, search_backend="auto", playwright_factory=unexpected)
    with pytest.raises(CrawlerAuthError), adapter.session():
        adapter.search("相机")


def test_auto_unrecognized_http_response_falls_back_to_verified_browser(monkeypatch):
    import httpx
    from test_crawler_mtop import COOKIE

    from goodprice.crawler import mtop
    real_client = httpx.Client
    monkeypatch.setattr(mtop.httpx, "Client", lambda **kwargs: real_client(
        **{**kwargs, "transport": httpx.MockTransport(lambda request: httpx.Response(200, json={"ret": ["SUCCESS::ok"], "data": {}}))}))
    page = FakePage(FIXTURE.read_text(encoding="utf-8"))
    adapter = XianyuAdapter(COOKIE, search_backend="auto", playwright_factory=lambda: FakePlaywright(page))
    with adapter.session():
        assert len(adapter.search("相机", attempts=1)) == 2
    assert page.clicks == ["新发布", "最新"] and adapter.last_search_info["source"] == "browser"


def test_bundled_chromium_uses_installed_full_browser_channel(monkeypatch):
    calls = []
    class Driver(FakePlaywright):
        @property
        def chromium(self):
            class Chromium:
                def launch(self, **kwargs):
                    calls.append(kwargs)
                    return FakeBrowser(FakePage(FIXTURE.read_text(encoding="utf-8")))
            return Chromium()
    monkeypatch.setenv("SECOND_EYE_BUNDLED_BROWSER", "1")
    adapter = XianyuAdapter(playwright_factory=lambda: Driver(None))
    with adapter.session():
        adapter.search("相机", attempts=1)
    assert calls[0]["channel"] == "chromium"


def test_session_owner_is_released_even_when_browser_close_fails():
    page = FakePage(FIXTURE.read_text(encoding="utf-8"))
    driver = FakePlaywright(page)
    adapter = XianyuAdapter(playwright_factory=lambda: driver)
    with pytest.raises(RuntimeError, match="close failed"), adapter.session():
        def broken_close():
            raise RuntimeError("close failed")
        # The lifecycle callback invokes the bound close method selected at launch.
        adapter._stack.callback(broken_close)
    assert adapter._owner is None and adapter._browser is None
