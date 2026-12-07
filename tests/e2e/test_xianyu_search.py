from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from goodprice.crawler.xianyu import XianyuAdapter


def test_recent_only_search_control_works_in_chromium(monkeypatch):
    adapter = XianyuAdapter(headless=True)
    page_html = """<!doctype html><html lang="zh-CN"><body>
      <button type="button" hidden>最新</button>
      <button type="button" id="release">新发布</button>
      <button type="button" id="recent" hidden>3天内发布</button>
      <script>
        const recent = document.getElementById('recent')
        document.getElementById('release').onclick = () => { recent.hidden = false }
        recent.onclick = () => fetch('/h5/mtop.taobao.idlemtopsearch.pc.search/1.0/', {
          method: 'POST',
          body: new URLSearchParams({data: JSON.stringify({keyword: '相机', fromFilter: true})})
        })
      </script></body></html>"""
    item = {"data": {"item": {"main": {"exContent": {
        "itemId": "recent-1", "title": "最近发布的相机", "price": "800", "publishTime": "1796419200000"
    }}}}}

    def fulfill(route):
        path = urlsplit(route.request.url).path
        if path == "/search":
            route.fulfill(content_type="text/html; charset=utf-8", body=page_html)
        elif route.request.method == "POST" and path.startswith("/h5/"):
            route.fulfill(json={"ret": ["SUCCESS"], "data": {"resultList": [item]}})
        else:
            route.abort()

    from contextlib import contextmanager

    @contextmanager
    def offline_page():
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                page = browser.new_page()
                page.route("**/*", fulfill)
                yield page
            finally:
                browser.close()

    monkeypatch.setattr(adapter, "_open_page", offline_page)
    rows = adapter.search("相机", max_items=5, attempts=1)
    assert [row.external_id for row in rows] == ["recent-1"]
    assert rows[0].published_at is not None
    assert adapter.last_search_info["window_minutes"] == 4320
    assert adapter.last_search_info["sort"] == "unverified"
