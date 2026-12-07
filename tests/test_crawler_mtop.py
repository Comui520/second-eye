import hashlib
import json
from datetime import datetime
from urllib.parse import parse_qs

import httpx
import pytest

from goodprice.crawler.base import CrawlerAuthError

COOKIE = "unb=test-user; cookie2=test-session; _m_h5_tk=oldtoken_999; sgcookie=retain; custom=keep"


def item(item_id="1001", published="1794110340000", **extra):
    return {"data": {"item": {"main": {
        "exContent": {"itemId": item_id, "title": "测试商品", "price": [
            {"text": "¥"}, {"text": "123.50"}], "picUrl": "//img.alicdn.com/bao/uploaded/one.jpg",
            "area": "杭州", "userNickName": "卖家", **extra},
        "clickParam": {"args": {"publishTime": published, "biz_type": "item"}},
        "targetUrl": f"fleamarket://item?id={item_id}",
    }}}}


def payload(items, has_next=False):
    return {"ret": ["SUCCESS::调用成功"], "data": {
        "resultList": items, "resultInfo": {"hasNextPage": has_next}}}


def test_search_response_keeps_the_range_with_a_shared_currency_unit():
    from goodprice.crawler.parser import parse_search_page

    listing = parse_search_page(payload([item(price=[{"text": "1.2"}, {"text": "–1.6 万元"}])])).items[0]
    assert listing.price == 12000
    assert listing.price_label == "¥12,000–¥16,000"


def client(handler, **kwargs):
    from goodprice.crawler.mtop import MtopSearchClient

    return MtopSearchClient(COOKIE, transport=httpx.MockTransport(handler), **kwargs)


def test_http_search_sends_signed_latest_body_and_preserves_all_cookies():
    requests = []
    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=payload([item()]))
    search = client(respond, clock=lambda: 1794110400, request_interval_seconds=0)
    rows = search.search("相机", max_items=20)
    request = requests[0]
    data = parse_qs(request.content.decode())["data"][0]
    body = json.loads(data)
    assert request.url.path == "/h5/mtop.taobao.idlemtopsearch.pc.search/1.0/"
    assert body["sortField"] == "create" and body["sortValue"] == "desc"
    assert body["keyword"] == "相机" and body["rowsPerPage"] == 30
    assert request.url.params["sign"] == hashlib.md5(
        f"oldtoken&1794110400000&34839810&{data}".encode()).hexdigest()
    assert "sgcookie=retain" in request.headers["cookie"] and "custom=keep" in request.headers["cookie"]
    assert rows[0].published_at == datetime(2026, 11, 8, 3, 59)
    assert rows[0].price == 123.5 and rows[0].seller == "卖家" and rows[0].location == "杭州"
    assert rows[0].image_urls == ["https://img.alicdn.com/bao/uploaded/one.jpg"]
    assert search.last_search_info == {"source": "http", "sort": "create_desc", "truncated": False,
                                       "pages": 1, "published_count": 1}


def test_http_pages_are_bounded_deduplicated_and_spaced():
    calls, sleeps = [], []
    current = [100.0]
    def sleep(seconds):
        sleeps.append(seconds)
        current[0] += seconds
    def respond(request):
        body = json.loads(parse_qs(request.content.decode())["data"][0])
        calls.append(body["pageNumber"])
        return httpx.Response(200, json=payload([item("1001"), item(str(1001 + body["pageNumber"]))], True))
    search = client(respond, search_pages=2, request_interval_seconds=10,
                    clock=lambda: current[0], sleep=sleep)
    rows = search.search("相机", max_items=3)
    assert calls == [1, 2] and sleeps == [10]
    assert [row.external_id for row in rows] == ["1001", "1002", "1003"]
    assert search.last_search_info["truncated"] and search.last_search_info["pages"] == 2


def test_http_stops_after_item_budget_without_fetching_extra_page():
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(200, json=payload([item("1"), item("2")], True))
    search = client(respond, request_interval_seconds=0)
    assert len(search.search("相机", max_items=1)) == 1
    assert len(calls) == 1 and search.last_search_info["truncated"]


def test_token_renewal_retries_once_and_reports_guarded_cookie_update():
    calls, updates = [], []
    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(200, json={"ret": ["FAIL_SYS_TOKEN_EXOIRED::令牌过期"]},
                headers=[("set-cookie", "_m_h5_tk=newtoken_1000; Domain=.goofish.com; Path=/"),
                         ("set-cookie", "cookie2=newsession; Domain=.goofish.com; Path=/")])
        return httpx.Response(200, json=payload([item()]))
    search = client(respond, request_interval_seconds=0,
                    cookie_update=lambda expected, new: updates.append((expected, new)))
    assert search.search("相机")[0].external_id == "1001"
    assert len(calls) == 2 and updates[0][0] == COOKIE
    assert "_m_h5_tk=newtoken_1000" in updates[0][1]
    assert "cookie2=newsession" in updates[0][1] and "sgcookie=retain" in updates[0][1]
    assert "_m_h5_tk=newtoken_1000" in calls[1].headers["cookie"]


@pytest.mark.parametrize("code", ["FAIL_SYS_TOKEN_EMPTY", "FAIL_SYS_SESSION_EXPIRED", "FAIL_SYS_USER_VALIDATE", "RGV587_ERROR"])
def test_authentication_and_verification_do_not_spin_or_leak_response(code):
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(200, json={"ret": [code + "::private-response-value"]})
    search = client(respond, request_interval_seconds=0)
    with pytest.raises(CrawlerAuthError) as exc:
        search.search("相机")
    assert len(calls) <= 2 and "private-response-value" not in str(exc.value)
    if "TOKEN" not in code:
        assert len(calls) == 1


def test_concurrent_cookie_replacement_stops_stale_renewal():
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(200, json=payload([item()]),
            headers={"set-cookie": "_m_h5_tk=newtoken_1000; Domain=.goofish.com; Path=/"})
    search = client(respond, request_interval_seconds=0, cookie_update=lambda old, new: False)
    with pytest.raises(CrawlerAuthError):
        search.search("相机")
    assert len(calls) == 1 and search.cookie == COOKIE


def test_no_login_cookie_is_rejected_before_network():
    from goodprice.crawler.mtop import MtopSearchClient
    def unexpected(request):
        raise AssertionError("anonymous request")
    search = MtopSearchClient("_m_h5_tk=anonymous_999; t=anonymous", transport=httpx.MockTransport(unexpected))
    with pytest.raises(CrawlerAuthError):
        search.search("相机")


def test_parser_excludes_recommendations_and_preserves_unknown_times():
    from goodprice.crawler.parser import parse_search_response
    recommendation = item("2")
    recommendation["data"]["item"]["main"]["clickParam"]["args"]["biz_type"] = "recommend"
    rows = parse_search_response(payload([item("1", published="未知"), recommendation, {"data": {"title": "导航"}}]))
    assert [row.external_id for row in rows] == ["1"] and rows[0].published_at is None


@pytest.mark.parametrize("body", [{"ret": ["SUCCESS::ok"], "data": {}}, {"other": []}])
def test_unrecognized_success_structure_is_distinguished_from_empty_results(body):
    from goodprice.crawler.base import CrawlerResponseError
    search = client(lambda request: httpx.Response(200, json=body), request_interval_seconds=0)
    with pytest.raises(CrawlerResponseError):
        search.search("相机")


def test_empty_results_are_valid_without_browser_fallback():
    search = client(lambda request: httpx.Response(200, json=payload([])), request_interval_seconds=0)
    assert search.search("相机") == [] and search.last_search_info["pages"] == 1


def test_nonempty_unknown_result_cards_trigger_fallback():
    from goodprice.crawler.base import CrawlerResponseError

    search = client(lambda request: httpx.Response(200, json=payload([{"itemCardV2": {"id": "1"}}])),
                    request_interval_seconds=0)
    with pytest.raises(CrawlerResponseError):
        search.search("相机")


def test_http_mixed_schema_retains_identified_items_and_marks_coverage_as_partial():
    entries = [item("known"), {"itemCardV2": {"id": "unreadable"}}]
    search = client(lambda request: httpx.Response(200, json=payload(entries)), request_interval_seconds=0)
    assert [row.external_id for row in search.search("相机")] == ["known"]
    assert search.last_search_info["truncated"]


def test_transport_failure_has_no_request_url_or_cookie_in_error():
    def respond(request):
        raise httpx.ReadTimeout("private-host-and-value", request=request)
    search = client(respond, request_interval_seconds=0)
    with pytest.raises(RuntimeError) as exc:
        search.search("相机")
    assert "private-host-and-value" not in str(exc.value) and "test-session" not in str(exc.value)


@pytest.mark.parametrize("response", [
    httpx.Response(302, headers={"location": "https://passport.goofish.com/mini_login.htm"}),
    httpx.Response(200, text="<html>请登录后继续</html>", headers={"content-type": "text/html"}),
    httpx.Response(200, text="<html>请完成人机验证</html>", headers={"content-type": "text/html"}),
])
def test_redirects_and_html_auth_walls_cannot_trigger_schema_fallback(response):
    search = client(lambda request: response, request_interval_seconds=0)
    with pytest.raises(CrawlerAuthError):
        search.search("相机")


def test_mixed_token_and_verification_error_stops_without_retry():
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(200, json={"ret": ["FAIL_SYS_TOKEN_EMPTY", "FAIL_SYS_USER_VALIDATE"]})
    search = client(respond, request_interval_seconds=0)
    with pytest.raises(CrawlerAuthError):
        search.search("相机")
    assert len(calls) == 1


def test_price_object_and_malformed_optional_fields_are_handled_per_card():
    from goodprice.crawler.parser import parse_search_response
    valid = item("1")
    valid["data"]["item"]["main"]["exContent"]["price"] = {"priceText": "¥2,345.60"}
    malformed = item("2")
    malformed["data"]["item"]["main"]["clickParam"] = []
    malformed["data"]["item"]["main"]["exContent"] = "invalid"
    rows = parse_search_response(payload([malformed, valid]))
    assert len(rows) == 1 and rows[0].price == 2345.6


def test_http_price_fragments_preserve_ten_thousand_unit():
    row = item(price=[{"text": "¥"}, {"text": " 1 "}, {"text": " .2"}, {"text": " 万元"}])
    search = client(lambda request: httpx.Response(200, json=payload([row])), request_interval_seconds=0)
    assert search.search("相机")[0].price == 12000


def test_cookie_renewal_accepts_same_origin_and_rejects_foreign_domain():
    updates = []
    def respond(request):
        return httpx.Response(200, json=payload([item()]), headers=[
            ("set-cookie", "custom=replacement; Domain=.goofish.com; Path=/"),
            ("set-cookie", "unb=foreign-user; Domain=example.com; Path=/"),
        ])
    search = client(respond, request_interval_seconds=0,
                    cookie_update=lambda expected, updated: updates.append(updated))
    search.search("相机")
    assert "custom=replacement" in updates[0] and "unb=test-user" in updates[0]
    assert "foreign-user" not in updates[0]
