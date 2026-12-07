from playwright.sync_api import expect


def test_load_more_detail_back_and_refresh_keep_context(live_app, browser_page):
    _, url, task_id = live_app
    page = browser_page
    page.goto(f"{url}/listings?task_id={task_id}&show=all&sort=newest")
    expect(page.locator("[data-listing-id]")).to_have_count(100)
    expect(page.locator("#listings-grid")).to_have_css("display", "grid")
    page.evaluate("window.incrementalNavigationMarker = 'preserve'")
    page.locator("#load-more").click()
    expect(page.locator("[data-listing-id]")).to_have_count(200)
    assert page.evaluate("window.incrementalNavigationMarker") == "preserve"
    expect(page).to_have_url(__import__('re').compile(r"loaded=200"))
    page.locator("[data-listing-id] .btn-primary").nth(150).click()
    page.get_by_role("link", name="← 返回命中列表").click()
    expect(page.locator("[data-listing-id]")).to_have_count(200)
    expect(page.locator("select[name=task_id]")).to_have_value(str(task_id))
    expect(page.locator("select[name=show]")).to_have_value("all")
    expect(page.locator("select[name=sort]")).to_have_value("newest")
    page.reload()
    expect(page.locator("[data-listing-id]")).to_have_count(200)
    page.locator("#load-more").click()
    expect(page.locator("[data-listing-id]")).to_have_count(205)
    ids = page.locator("[data-listing-id]").evaluate_all("els => els.map(el => el.dataset.listingId)")
    assert len(ids) == len(set(ids))


def test_native_back_and_block_keep_context(live_app, browser_page):
    _, url, task_id = live_app
    page = browser_page
    page.goto(f"{url}/listings?task_id={task_id}&show=all&sort=price_asc&loaded=200")
    page.locator("[data-listing-id] .btn-primary").first.click()
    page.go_back()
    expect(page.locator("[data-listing-id]")).to_have_count(200)
    page.locator("[data-listing-id] form[action*='/block'] button").first.click()
    expect(page.locator("select[name=show]")).to_have_value("all")
    expect(page.locator("[data-listing-id]")).to_have_count(200)
    page.locator("[data-listing-id] .btn-primary").first.click()
    page.get_by_role("link", name="← 返回命中列表").click()
    expect(page.locator("select[name=show]")).to_have_value("all")
    expect(page.locator("[data-listing-id]")).to_have_count(200)


def test_poll_does_not_clear_selection_or_scroll(live_app, browser_page):
    app, url, task_id = live_app
    app.state.guard.try_start(task_id)
    page = browser_page
    try:
        page.goto(f"{url}/listings?task_id={task_id}&show=all")
        page.locator(".row-check").first.check()
        page.evaluate("window.scrollTo(0, 400)")
        page.evaluate("htmx.ajax('GET', document.getElementById('list-poller').getAttribute('hx-get'), {source: document.getElementById('list-poller'), target:'#listings-grid', swap:'outerHTML'})")
        expect(page.locator("#new-list-results")).to_be_visible()
        expect(page.locator(".row-check").first).to_be_checked()
        assert page.evaluate("window.scrollY") >= 350
    finally:
        app.state.guard.finish(task_id)


def test_core_navigation_works_without_javascript(live_app, browser_page):
    _, url, task_id = live_app
    browser = browser_page.context.browser
    context = browser.new_context(java_script_enabled=False)
    page = context.new_page()
    try:
        page.goto(f"{url}/listings?task_id={task_id}&show=all&sort=newest")
        page.locator("#load-more").click()
        expect(page.locator("[data-listing-id]")).to_have_count(200)
        page.locator("[data-listing-id] .btn-primary").first.click()
        page.get_by_role("link", name="← 返回命中列表").click()
        expect(page.locator("[data-listing-id]")).to_have_count(200)
    finally:
        context.close()


def test_main_pages_fit_narrow_viewport(live_app, browser_page):
    _, url, _ = live_app
    page = browser_page
    page.set_viewport_size({"width": 390, "height": 844})
    for path in ["/", "/tasks", "/listings", "/settings", "/notifications"]:
        page.goto(url + path)
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), path


def test_changing_sort_reorders_pending_cards(live_app, browser_page):
    _, url, _ = live_app
    page = browser_page
    page.goto(url + "/listings?show=all")
    page.locator('select[name="sort"]').select_option("price_asc")
    expect(page.locator("[data-listing-id]").first).to_have_attribute("data-listing-id", "1")
    page.locator('select[name="sort"]').select_option("price_desc")
    expect(page.locator("[data-listing-id]").first).to_have_attribute("data-listing-id", "205")


def test_publication_and_budget_context_survive_client_link_rewriting(live_app, browser_page):
    from datetime import datetime, timedelta, timezone

    from goodprice.models import Listing

    app, url, _ = live_app
    with app.state.session_factory() as session:
        published_at = (datetime.now(timezone.utc) - timedelta(days=2)).replace(tzinfo=None)
        session.query(Listing).update({"published_at": published_at})
        session.commit()
    page = browser_page
    page.goto(url + "/listings?show=all&sort=published&published_within=4320&budget=all")
    page.locator("[data-listing-id] .btn-primary").first.click()
    page.get_by_role("link", name="← 返回命中列表").click()
    expect(page.locator('select[name="sort"]')).to_have_value("published")
    expect(page.locator('select[name="published_within"]')).to_have_value("4320")
    expect(page.locator('select[name="budget"]')).to_have_value("all")


def test_empty_listing_state_keeps_task_and_run_status_during_refresh(live_app, browser_page):
    app, url, task_id = live_app
    page = browser_page
    page_url = f"{url}/listings?task_id={task_id}&price_state=exact"
    assert app.state.guard.try_start(task_id)
    try:
        page.goto(page_url)
        expect(page.get_by_text("监控任务正在运行。", exact=False)).to_be_visible()
        partial = page.request.get(page_url + "&partial=1")
        assert partial.ok and "监控任务正在运行。" in partial.text()
        expect(page.get_by_role("link", name="查看任务运行记录")).to_have_attribute(
            "href", f"/tasks/{task_id}#progress-area"
        )
        page.get_by_role("link", name="查看此任务的全部商品").click()
        expect(page.locator('select[name="task_id"]')).to_have_value(str(task_id))
        expect(page.locator('select[name="price_state"]')).to_have_value("all")
        expect(page.locator("[data-listing-id]")).to_have_count(100)
    finally:
        app.state.guard.finish(task_id)


def test_bulk_actions_show_selection_and_disable_empty_action(live_app, browser_page):
    _, url, task_id = live_app
    page = browser_page
    page.goto(f"{url}/listings?task_id={task_id}&sort=price_desc&toast=fixture")
    expect(page.locator("#bulk-delete")).to_be_disabled()
    first = page.locator(".row-check").first
    listing_id = first.get_attribute("value")
    first.check()
    expect(page.locator("#bulk-delete")).to_be_enabled()
    expect(page.locator("#selection-count")).to_have_text("已选 1 件")
    page.locator("#listings-select-all").check()
    expect(page.locator("#selection-count")).to_have_text("已选 100 件")
    page.locator("#listings-select-all").uncheck()
    first.check()
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator("#bulk-delete").click()
    expect(page.locator(f"#listing-{listing_id}")).to_have_count(0)
    expect(page.locator('select[name="task_id"]')).to_have_value(str(task_id))
    expect(page.locator('select[name="sort"]')).to_have_value("price_desc")


def test_failed_listing_action_keeps_page_and_displays_server_reason(live_app, browser_page):
    _, url, _ = live_app
    page = browser_page
    page.goto(url + "/listings")
    page.route("**/listings/*/block?*", lambda route: route.fulfill(status=409,
        content_type="application/json", body='{"detail":"这件商品所属卖家已拉黑，请先解除卖家拉黑"}'))
    page.locator("[data-listing-id] form[action*='/block'] button").first.click()
    expect(page.locator("#toast")).to_have_text("这件商品所属卖家已拉黑，请先解除卖家拉黑")
    expect(page.locator("[data-listing-id]")).to_have_count(100)
    expect(page.locator("[data-listing-id] form[action*='/block'] button").first).to_be_enabled()


def test_listing_poll_refreshes_pagination_and_stops_after_run(live_app, browser_page):
    from goodprice.models import Listing

    app, url, task_id = live_app
    assert app.state.guard.try_start(task_id)
    page = browser_page
    page.goto(f"{url}/listings?task_id={task_id}")
    expect(page.locator("a#load-more")).to_be_visible()
    with app.state.session_factory() as session:
        session.query(Listing).filter(Listing.id > 100).delete()
        session.commit()
    app.state.guard.finish(task_id)
    page.evaluate("""() => {
        const poller = document.getElementById('list-poller');
        return htmx.ajax('GET', poller.getAttribute('hx-get'), {source: poller, target: '#listings-grid', swap: 'outerHTML'});
    }""")
    expect(page.locator("a#load-more")).to_have_count(0)
    expect(page.locator("#list-poller")).to_have_count(0)
    expect(page.locator("[data-listing-id]")).to_have_count(100)
