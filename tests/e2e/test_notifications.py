from datetime import datetime

from playwright.sync_api import expect

from goodprice.models import Notification, NotificationDelivery, NotificationEvent, WatchTask


def add_notifications(app):
    with app.state.session_factory() as session:
        session.add_all([
            Notification(channel="log", status="sent", title="本地记录", content="仅写入本地日志"),
            Notification(channel="feishu", status="sent", title="成功发送", content="消息已发送"),
            Notification(
                channel="serverchan", status="failed", title="发送失败的商品",
                content="很长的一行通知内容 " + "fixture" * 60 + "\n第二行信息",
                created_at=datetime(2026, 1, 2, 3, 4),
            ),
        ])
        session.commit()


def test_notification_bulk_selection_reflects_checked_rows_and_deletes_only_those(live_app, browser_page):
    app, url, _ = live_app
    add_notifications(app)
    page = browser_page
    page.goto(url + "/notifications")
    bulk = page.get_by_role("button", name="批量删除")
    select_all = page.locator("#select-all")
    failure = page.get_by_role("checkbox", name="选择通知 发送失败的商品")

    expect(bulk).to_be_disabled()
    failure.check()
    expect(bulk).to_be_enabled()
    expect(select_all).to_have_js_property("indeterminate", True)
    select_all.check()
    expect(page.get_by_text("已选 3 条")).to_be_visible()
    select_all.uncheck()
    failure.check()
    page.once("dialog", lambda dialog: dialog.dismiss())
    bulk.click()
    expect(failure).to_be_checked()
    page.once("dialog", lambda dialog: dialog.accept())
    bulk.click()
    expect(page.get_by_text("发送失败的商品")).to_have_count(0)
    expect(page.get_by_text("成功发送", exact=True)).to_be_visible()
    expect(page.get_by_text("本地记录", exact=True)).to_be_visible()


def test_populated_notifications_keep_actions_visible_on_small_screens(live_app, browser_page):
    app, url, _ = live_app
    add_notifications(app)
    page = browser_page
    page.set_viewport_size({"width": 320, "height": 760})
    page.goto(url + "/notifications")

    buttons = page.locator('form[action^="/notifications/"][action$="/delete"] button')
    expect(buttons).to_have_count(3)
    for button in buttons.all():
        bounds = button.bounding_box()
        assert bounds and 0 <= bounds["x"] and bounds["x"] + bounds["width"] <= 320
    expect(page.get_by_text("已记录", exact=True)).to_be_visible()
    expect(page.get_by_text("Server酱", exact=True)).to_be_visible()


def test_uncertain_retry_requires_acknowledgment_and_explains_a_blocked_retry(live_app, browser_page):
    app, url, task_id = live_app
    with app.state.session_factory() as session:
        task = session.get(WatchTask, task_id)
        event = NotificationEvent(business_key="uncertain-fixture", task_id=task_id,
                                  task_version=task.version, listing_id=1, offer_id=1)
        session.add(event)
        session.flush()
        delivery = NotificationDelivery(event_id=event.id, channel="feishu", state="uncertain")
        session.add(delivery)
        session.flush()
        session.add(Notification(channel="feishu", status="uncertain", title="待核对的通知",
                                 event_context={"delivery_id": delivery.id}))
        session.commit()
        retry_url = f"{url}/notifications/deliveries/{delivery.id}/retry"

    page = browser_page
    page.goto(url + "/notifications")
    retry = page.get_by_role("button", name="核验后重试")
    acknowledgement = page.get_by_role("checkbox", name="已核对，仍要重试")
    retry.click()
    assert acknowledgement.evaluate("input => input.validity.valueMissing")
    expect(page.get_by_text("结果未知", exact=True)).to_be_visible()
    expect(page.get_by_text("重试可能重复发送", exact=False)).to_be_visible()

    acknowledgement.check()
    with page.expect_response(retry_url) as response:
        retry.click()
    assert response.value.status == 409
    expect(page.locator("#toast")).to_contain_text("请检查监控任务")
    expect(page).to_have_url(url + "/notifications")
    expect(retry).to_be_enabled()
