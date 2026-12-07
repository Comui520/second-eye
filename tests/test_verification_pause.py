from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from time import sleep

from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from goodprice.crawler.base import CrawlerVerificationError, ListingData, ListingDetail, SellerData
from goodprice.execution.pipeline import build_pipeline
from goodprice.execution.store import ExecutionStore
from goodprice.execution.types import Stage
from goodprice.main import build_app
from goodprice.models import Listing, TaskRun, WorkItem
from goodprice.offers.types import OfferCandidate, PriceClaim
from goodprice.services.offer_pipeline import OfferPipeline
from goodprice.services.settings_service import SettingsService
from goodprice.services.task_service import TaskService

FIXTURE_ITEM_ID = "900000000001"
FIXTURE_ITEM_URL = f"https://www.goofish.com/item?id={FIXTURE_ITEM_ID}"


def _pump(controller, clock, steps=35):
    for _ in range(steps):
        controller.tick()
        sleep(.01)
        clock[0] += 5


class ChallengedAdapter:
    def __init__(self, operation):
        self.operation = operation
        self.calls = []

    def _visit(self, stage, target):
        self.calls.append((stage, target))
        if stage == self.operation and self.calls.count((stage, target)) == 1:
            raise CrawlerVerificationError("fixture challenge")

    def search(self, keyword, **_):
        self._visit("search", keyword)
        return [ListingData(FIXTURE_ITEM_ID, "相机", 20, FIXTURE_ITEM_URL)]

    def fetch_detail(self, url):
        self._visit("detail", url)
        return ListingDetail(description="可以正常打开商品", seller_uid="fixture-25" if self.operation == "seller" else None)

    def fetch_seller(self, uid):
        self._visit("seller", uid)
        return SellerData(uid, "卖家")


def test_detail_challenge_keeps_observations_and_blocks_the_full_durable_queue(session_factory, base_settings):
    tasks = TaskService(session_factory)
    primary = tasks.create_task({"keyword": "喜茶"})
    scheduled = tasks.create_task({"keyword": "相机"})
    settings = SettingsService(session_factory, base=base_settings.model_copy(update={"xianyu_cookie": "unb=account-fixture"}))
    now = datetime.now(timezone.utc)
    clock = [now.timestamp()]
    with session_factory() as session:
        listing = Listing(platform="xianyu", external_id=FIXTURE_ITEM_ID, task_id=primary.id,
                          title="商品套餐", price=11.5, url=FIXTURE_ITEM_URL)
        session.add(listing)
        session.commit()
    OfferPipeline(session_factory).evaluate_listing(listing.id, primary.id, [OfferCandidate(
        "sku:1", {"套餐": "标准"}, claims=(PriceClaim("sku", "exact", "11.50", now, "pc-detail:sku:1", amount_cents=1150),)
    )], now)

    adapter = ChallengedAdapter("detail")

    def make_controller():
        return build_pipeline(session_factory, settings, adapter_factory=lambda: nullcontext(adapter),
                              notifier_factory=lambda: {}, clock=lambda: clock[0])

    controller = make_controller()
    run_id = controller.submit_reanalysis(listing.id)
    try:
        _pump(controller, clock, steps=12)
        with session_factory() as session:
            run = session.get(TaskRun, run_id)
            work = session.query(WorkItem).filter_by(run_id=run_id, stage="detail").one()
            assert work.state == "pending"
            assert run.state == "active"
            deadline = run.deadline_at
            detail_id = work.id
        assert adapter.calls == [("detail", listing.url)]
        stop = controller.store.verification()
        assert stop.stage == "detail" and stop.target == listing.external_id
        assert stop.listing_id == listing.id and stop.task_id == primary.id and stop.account_key
        assert controller.running_ids() == set() and primary.id in controller.queued_ids()
        queued_id = controller.submit(scheduled.id)
        assert controller.submit(scheduled.id) == queued_id
        assert controller.submit_reanalysis(listing.id) == run_id
        clock[0] += 60 * 90
        saved = OfferPipeline(session_factory).snapshot(listing.id, now)
        assert saved[0]["sku_listing"]["amount_cents"] == 1150
    finally:
        controller.stop(2)

    controller = make_controller()
    try:
        controller.store.recover(datetime.fromtimestamp(clock[0], timezone.utc), startup=True)
        _pump(controller, clock, steps=12)
        assert controller.store.verification().token == stop.token
        assert adapter.calls == [("detail", listing.url)]
        resumed_at = datetime.fromtimestamp(clock[0], timezone.utc)
        assert not controller.store.resume_verification("stale", resumed_at)
        assert not controller.store.resume_verification(stop.token, resumed_at, apply=lambda session: False)
        assert controller.store.verification().token == stop.token
        with session_factory() as session:
            assert session.get(TaskRun, run_id).deadline_at == deadline
            assert session.get(WorkItem, detail_id).state == "pending"
        adapter.operation = ""
        assert controller.store.resume_verification(stop.token, resumed_at, apply=lambda session: True)
        assert not controller.store.resume_verification(stop.token, resumed_at)
        _pump(controller, clock)
        assert adapter.calls.count(("detail", listing.url)) >= 2 and ("search", "相机") in adapter.calls
        with session_factory() as session:
            run = session.get(TaskRun, run_id)
            assert run.state == "completed" and run.deadline_at >= deadline + timedelta(minutes=90)
            assert session.get(WorkItem, detail_id).state == "done"
    finally:
        controller.stop(2)


def test_search_challenge_enters_the_same_hold_before_the_next_task_calls_the_platform(session_factory, base_settings):
    tasks = TaskService(session_factory)
    task = tasks.create_task({"keyword": "触发验证"})
    second = tasks.create_task({"keyword": "后一轮"})
    adapter = ChallengedAdapter("search")
    clock = [datetime.now(timezone.utc).timestamp()]
    controller = build_pipeline(session_factory, SettingsService(session_factory, base=base_settings),
        adapter_factory=lambda: nullcontext(adapter), notifier_factory=lambda: {}, clock=lambda: clock[0])
    try:
        run_id = controller.submit(task.id)
        controller.submit(second.id)
        _pump(controller, clock)
        assert adapter.calls == [("search", "触发验证")]
        with session_factory() as session:
            assert session.get(TaskRun, run_id).state == "active"
        stop = controller.store.verification()
        assert (stop.stage, stop.target) == ("search", "触发验证")
    finally:
        controller.stop(2)


def test_seller_challenge_enters_hold_even_though_ordinary_seller_errors_are_optional(session_factory, base_settings):
    task = TaskService(session_factory).create_task({"keyword": "相机"})
    adapter = ChallengedAdapter("seller")
    clock = [datetime.now(timezone.utc).timestamp()]
    controller = build_pipeline(session_factory, SettingsService(session_factory, base=base_settings),
        adapter_factory=lambda: nullcontext(adapter), notifier_factory=lambda: {}, clock=lambda: clock[0])
    try:
        run_id = controller.submit(task.id)
        _pump(controller, clock)
        with session_factory() as session:
            assert session.get(TaskRun, run_id).state == "active"
            assert session.query(Listing).count() == 1
        stop = controller.store.verification()
        assert (stop.stage, stop.target) == ("seller", "fixture-25")
    finally:
        controller.stop(2)


def test_preclaimed_access_is_held_and_unverified_resume_preserves_pause(session_factory):
    task = TaskService(session_factory).create_task({"keyword": "相机"})
    store = ExecutionStore(session_factory)
    now = datetime.now(timezone.utc)
    store.submit(task.id)
    work = store.claim(Stage.SEARCH, now)
    assert work is not None
    stop = store.pause_for_verification(now, "search", task.keyword)
    assert not store.admit(work, now, gate="platform", interval=10)
    assert not store.resume_verification(stop.token, now)
    assert store.verification().token == stop.token
    assert store.claim(Stage.SEARCH, now + timedelta(hours=1)) is None


def test_challenge_still_blocks_the_next_request_if_the_first_pause_write_fails(session_factory, base_settings):
    attempts = []

    def transient_write_failure(session, *_):
        if any(row.__tablename__ == "xianyu_verification" for row in session.new):
            attempts.append(1)
            if len(attempts) == 1:
                raise OperationalError("write pause", {}, RuntimeError("fixture database busy"))

    tasks = TaskService(session_factory)
    first = tasks.create_task({"keyword": "先触发"})
    second = tasks.create_task({"keyword": "待执行"})
    adapter = ChallengedAdapter("search")
    clock = [datetime.now(timezone.utc).timestamp()]
    controller = build_pipeline(session_factory, SettingsService(session_factory, base=base_settings),
        adapter_factory=lambda: nullcontext(adapter), notifier_factory=lambda: {}, clock=lambda: clock[0])
    event.listen(session_factory, "before_flush", transient_write_failure)
    try:
        first_run = controller.submit(first.id)
        controller.submit(second.id)
        _pump(controller, clock)
        assert adapter.calls == [("search", "先触发")]
        assert len(attempts) == 2
        assert ExecutionStore(session_factory).verification().task_id == first.id
        with session_factory() as session:
            assert session.query(WorkItem).filter_by(run_id=first_run).one().state == "pending"
    finally:
        event.remove(session_factory, "before_flush", transient_write_failure)
        controller.stop(2)


def test_application_resumes_original_reanalysis_only_after_the_verification_window_passes(
    session_factory, base_settings, monkeypatch,
):
    from test_login import FakeBrowser, FakePlaywright, _wait_until

    adapter = ChallengedAdapter("detail")
    current = [datetime.now(timezone.utc).timestamp()]

    def execution_factory(factory, settings):
        return build_pipeline(factory, settings, adapter_factory=lambda: nullcontext(adapter),
                              notifier_factory=lambda: {}, clock=lambda: current[0])

    seeded = base_settings.model_copy(update={"xianyu_cookie": "unb=account-fixture"})
    app = build_app(seeded, session_factory, with_scheduler=False, execution_factory=execution_factory)
    primary = app.state.task_service.create_task({"keyword": "当前商品"})
    scheduled = app.state.task_service.create_task({"keyword": "待定时搜索"})
    with session_factory() as session:
        listing = Listing(platform="xianyu", external_id=FIXTURE_ITEM_ID, title="此前收录的商品", price=11.5,
                          task_id=primary.id, url=FIXTURE_ITEM_URL)
        session.add(listing)
        session.commit()

    browser = FakeBrowser([[{"name": "unb", "value": "account-fixture", "domain": ".goofish.com"}]])
    login = app.state.login_session
    monkeypatch.setattr(login, "_playwright_factory", lambda: FakePlaywright(browser))
    monkeypatch.setattr(login, "_poll_interval", .02)
    checks = []

    def check_original(incident, target_url, cookie, settings, playwright):
        checks.append((incident.stage, target_url))
        if len(checks) == 1:
            raise CrawlerVerificationError("fixture still needs approval")
        return "unb=account-fixture; refreshed=fixture"

    monkeypatch.setattr(login, "_verify_recovery", check_original)
    store = app.state.xianyu_verification_store
    with TestClient(app) as client:
        assert client.post(f"/listings/{listing.id}/reanalyze", follow_redirects=False).status_code == 303
        assert _wait_until(lambda: store.verification() is not None)
        assert 'data-ui-state="waiting_verification"' in client.get(f"/listings/{listing.id}/analysis-status").text
        with session_factory() as session:
            original = session.query(TaskRun).filter_by(task_id=primary.id).one().id
        app.state.run_job(scheduled.id)
        assert client.post("/settings/login", follow_redirects=False).status_code == 303
        assert _wait_until(lambda: "请在闲鱼页面完成验证" in login.status()[1])
        assert checks == [] and adapter.calls == [("detail", listing.url)]
        browser.last_context.page.confirmed = True
        assert _wait_until(lambda: "仍要求人工验证" in login.status()[1])
        assert store.verification() is not None and adapter.calls == [("detail", listing.url)]
        browser.last_context.page.confirmed = True
        assert _wait_until(lambda: login.status()[0] == "success")
        assert store.verification() is None
        assert checks == [("detail", listing.url), ("detail", listing.url)]
        assert app.state.settings_service.get().xianyu_cookie.endswith("refreshed=fixture")

        def original_completed():
            current[0] += 5
            app.state.coordinator.wake()
            with session_factory() as session:
                return session.get(TaskRun, original).state == "completed"

        assert _wait_until(original_completed)
        assert adapter.calls.count(("detail", listing.url)) >= 2
