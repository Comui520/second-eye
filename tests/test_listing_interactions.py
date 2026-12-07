from datetime import datetime, timedelta, timezone

from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from goodprice.crawler.parser import parse_search_html
from goodprice.main import build_app
from goodprice.models import Listing, TaskRun, WorkItem
from goodprice.offers.types import OfferCandidate, PriceClaim
from goodprice.services.offer_pipeline import OfferPipeline
from goodprice.services.task_service import TaskService


def test_price_sort_orders_pending_observations_instead_of_treating_them_as_ties(session_factory, base_settings):
    with session_factory() as session:
        session.add_all([Listing(platform="fixture", external_id=str(price), title=str(price), price=price,
            url="https://example.invalid", first_seen_at=datetime(2026, 1, 1)) for price in [450, 10, 130]])
        session.commit()
    client = TestClient(build_app(base_settings, session_factory, with_scheduler=False))
    assert [r["price"] for r in client.get("/api/listings?sort=price_asc").json()] == [10, 130, 450]
    assert [r["price"] for r in client.get("/api/listings?sort=price_desc").json()] == [450, 130, 10]


def test_newest_does_not_put_old_verified_listing_before_new_pending_listing(session_factory, base_settings):
    task = TaskService(session_factory).create_task({"keyword": "fixture"})
    now = datetime.now(timezone.utc)
    with session_factory() as session:
        old = Listing(platform="fixture", external_id="old", title="old", price=100, url="x", task_id=task.id,
            first_seen_at=(now - timedelta(days=1)).replace(tzinfo=None), offer_price_cents=10000,
            offer_verified_until=(now + timedelta(minutes=5)).replace(tzinfo=None), offer_task_version=task.version)
        new = Listing(platform="fixture", external_id="new", title="new", price=100, url="x", task_id=task.id,
            first_seen_at=now.replace(tzinfo=None))
        session.add_all([old, new])
        session.commit()
    client = TestClient(build_app(base_settings, session_factory, with_scheduler=False))
    assert [r["external_id"] for r in client.get("/api/listings?sort=newest").json()] == ["new", "old"]


def test_task_budget_view_hides_verified_outside_prices_but_retains_unknowns(session_factory, base_settings):
    task = TaskService(session_factory).create_task({"keyword": "fixture", "min_price": 10, "max_price": 100})
    now = datetime.now(timezone.utc)
    with session_factory() as session:
        rows = [Listing(platform="fixture", external_id=str(i), title=f"budget {i}", price=price,
            url="x", task_id=task.id) for i, price in enumerate([10, 100, 450, 130, 1])]
        session.add_all(rows)
        session.commit()
    pipeline = OfferPipeline(session_factory)
    for listing, amount in zip(rows[:4], [10, 100, 450, 130], strict=True):
        pipeline.evaluate_listing(listing.id, task.id, [OfferCandidate("default", {}, claims=(
            PriceClaim("dom", "exact", str(amount), now, "price", amount_cents=amount * 100),))], now)
    client = TestClient(build_app(base_settings, session_factory, with_scheduler=False))
    assert {r["id"] for r in client.get("/api/listings?budget=within").json()} == {rows[i].id for i in [0, 1, 4]}
    assert {r["id"] for r in client.get("/api/listings?budget=outside").json()} == {rows[i].id for i in [2, 3]}
    assert len(client.get("/api/listings?budget=all").json()) == 5
    page = client.get("/listings?budget=within").text
    assert 'data-listing-id="' + str(rows[2].id) + '"' not in page


def test_search_price_range_survives_storage_and_updates_after_single_price(session_factory, base_settings):
    task = TaskService(session_factory).create_task({"keyword": "相机"})
    client = TestClient(build_app(base_settings, session_factory, with_scheduler=False))
    upserter = client.app.state.coordinator.pipeline.upserter
    html = '''<div data-spm="searchFeedList"><a href="/item?id=1">
      <span class="main-title--x">相机</span><span class="price-wrap--x">{}</span>
    </a></div>'''
    item = parse_search_html(html.format("1.2–1.6万元"))[0]
    with session_factory() as session:
        listing, _ = upserter._upsert_listing(session, task, item)
        session.commit()
    for path in ("/", "/listings", f"/listings/{listing.id}"):
        assert "¥12,000–¥16,000" in client.get(path).text
    item = parse_search_html(html.format("1234567.89"))[0]
    with session_factory() as session:
        upserter._upsert_listing(session, task, item)
        session.commit()
    assert "¥1,234,567.89" in client.get("/listings").text
    assert "¥12,000–¥16,000" not in client.get("/listings").text


def test_reanalysis_shows_pending_and_actionable_detail_failure(session_factory, base_settings):
    task = TaskService(session_factory).create_task({"keyword": "相机"})
    client = TestClient(build_app(base_settings, session_factory, with_scheduler=False))
    with session_factory() as session:
        listing = Listing(platform="xianyu", external_id="1", task_id=task.id, title="相机", price=100, url="x")
        session.add(listing)
        session.commit()
    path = f"/listings/{listing.id}"
    progress = f"{path}/analysis-status"
    received = client.post(f"{path}/reanalyze", follow_redirects=True)
    pending = BeautifulSoup(received.text, "html.parser").select_one("#reanalysis-status")
    assert pending["data-ui-state"] == "queued" and pending["hx-get"].startswith(progress)
    with session_factory() as session:
        run = session.query(TaskRun).filter_by(kind="reanalyze", target_id=listing.id).one()
        run.state = "failed"
        session.add(WorkItem(run_id=run.id, task_id=task.id, stage="detail", input_fingerprint="audit",
                             state="failed", output={"error": {"code": "xianyu-login"}}))
        session.commit()
    failed = BeautifulSoup(client.get(progress).text, "html.parser").select_one("#reanalysis-status")
    assert "闲鱼的登录凭据缺失或已失效" in failed.get_text() and not failed.has_attr("hx-get")
    assert failed.select_one('a[href="/settings#account"]')


def test_seller_block_can_be_undone_from_the_item_which_shows_the_reason(session_factory, base_settings):
    client = TestClient(build_app(base_settings, session_factory, with_scheduler=False))
    with session_factory() as session:
        rows = [Listing(platform="xianyu", external_id=str(i), title=f"商品 {i}", price=10,
                        seller_uid="shop1", url="x") for i in range(2)]
        session.add_all(rows)
        session.commit()
    page = f"/listings/{rows[0].id}"
    independently_blocked = f"/listings/{rows[1].id}"
    assert client.post(f"{independently_blocked}/block", follow_redirects=False).status_code == 303
    assert client.post(f"{page}/block-seller", follow_redirects=False).status_code == 303
    listing = client.get(page).text
    assert "卖家已拉黑" in listing and f'action="{page}/unblock-seller?' in listing
    assert f'action="{page}/unblock?' not in listing
    client.post(f"{page}/unblock-seller", follow_redirects=False)
    assert [row['id'] for row in client.get("/api/listings?show=blocked").json()] == [rows[1].id]


def test_missing_listing_has_a_page_and_keeps_the_return_filters(session_factory, base_settings):
    client = TestClient(build_app(base_settings, session_factory, with_scheduler=False))
    response = client.get("/listings/999", params={"return_to": "/listings?show=all&budget=all"})
    assert response.status_code == 404
    page = BeautifulSoup(response.text, "html.parser")
    assert page.h1.get_text() == "商品记录不存在"
    assert page.select_one('#main-content a[href="/listings?show=all&budget=all"]')


def test_unknown_browser_page_uses_the_same_navigation_and_api_remains_json(session_factory, base_settings):
    client = TestClient(build_app(base_settings, session_factory, with_scheduler=False))
    headers = {"accept": "text/html,application/xhtml+xml"}
    response = client.get("/missing-page", headers=headers)
    assert response.status_code == 404
    assert "页面不存在" in response.text and 'aria-label="主导航"' in response.text
    assert client.get("/api/missing-page", headers=headers).json()["detail"] == "Not Found"
