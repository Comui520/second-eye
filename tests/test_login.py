import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Error as PlaywrightError

from goodprice.crawler import xianyu
from goodprice.crawler.base import CrawlerVerificationError, ListingDetail, SellerData
from goodprice.crawler.login import LoginSession
from goodprice.execution.store import ExecutionStore
from goodprice.services.settings_service import SettingsService


class FakePage:
    def goto(self, url, **kwargs):
        self.url = url
        self.confirmed = False

    def __init__(self):
        self.confirmed = False
        self.confirmation_checks = 0
        self.verification_feedback = []
        self.url = "about:blank"
        self._close_handlers = []

    def evaluate(self, expr, arg=None):
        if "se-verification-feedback" in expr:
            self.verification_feedback.append(arg)
            return None
        if "removeAttribute('data-se-login-done')" in expr:
            if arg is not None:
                self.confirmation_checks += 1
            confirmed = self.confirmed
            self.confirmed = False
            return confirmed
        if "data-se-login-done" in expr:
            self.confirmation_checks += 1
            return self.confirmed
        return None

    def on(self, event, handler):
        if event == "close":
            self._close_handlers.append(handler)

    def close(self):
        for handler in self._close_handlers:
            handler()


class FakeContext:
    def __init__(self, sequences):
        self._seq = list(sequences)
        self.closed = False
        self._close_handlers = []

    def new_page(self):
        self.page = FakePage()
        return self.page

    def add_init_script(self, script):
        self.init_script = script

    def on(self, event, handler):
        if event == "close":
            self._close_handlers.append(handler)

    def cookies(self):
        if len(self._seq) > 1:
            return self._seq.pop(0)
        return self._seq[0] if self._seq else []

    def close(self):
        self.closed = True
        for handler in self._close_handlers:
            handler()


class FakeBrowser:
    def __init__(self, sequences):
        self.sequences = sequences
        self.launch_count = 0

    def launch_persistent_context(self, user_data_dir, **kwargs):
        self.launch_count += 1
        self.launch_profile = user_data_dir
        self.launch_options = kwargs
        self.last_context = FakeContext(self.sequences)
        return self.last_context


class FakePlaywright:
    def __init__(self, browser):
        self.chromium = browser

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _wait_status(login, expected, timeout=4.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if login.status()[0] == expected:
            return True
        time.sleep(0.02)
    return False


def _wait_until(predicate, timeout=4.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class OfflineLogin(LoginSession):
    def _verify_cookie(self, cookie, playwright=None):
        return cookie


def _login(settings_service, sequences, tmp_path, **kwargs):
    browser = FakeBrowser(sequences)
    kwargs.setdefault("timeout_seconds", 5)
    kwargs.setdefault("poll_interval", 0.05)
    login_class = kwargs.pop("login_class", OfflineLogin)
    login = login_class(
        settings_service,
        profile_dir=tmp_path / "profile",
        playwright_factory=lambda: FakePlaywright(browser),
        **kwargs,
    )
    return login, browser


def test_rejected_login_cookie_keeps_window_open_and_waits_for_changed_session(session_factory, base_settings, tmp_path):
    from goodprice.crawler.base import CrawlerAuthError

    calls = []

    class VerifiedLogin(LoginSession):
        def _verify_cookie(self, cookie, playwright=None):
            calls.append(cookie)
            if "stale" in cookie:
                raise CrawlerAuthError("登录态已失效")
            return cookie + "; renewed=valid"

    settings_service = SettingsService(session_factory, base=base_settings)
    stale = [{"name": "unb", "value": "stale", "domain": ".goofish.com"}]
    fresh = [{"name": "unb", "value": "fresh", "domain": ".goofish.com"}]
    login, browser = _login(settings_service, [stale], tmp_path, login_class=VerifiedLogin)
    try:
        login.start()
        assert _wait_until(lambda: "接口验证" in login.status()[1])
        assert login.status()[0] == "running"
        assert not browser.last_context.closed
        assert settings_service.get().xianyu_cookie == ""
        assert calls == ["unb=stale"]
        browser.last_context._seq = [fresh]
        assert _wait_status(login, "success")
        assert settings_service.get().xianyu_cookie == "unb=fresh; renewed=valid"
    finally:
        login.stop()


def test_repeated_manual_confirmation_retries_unchanged_cookie(session_factory, base_settings, tmp_path):
    from goodprice.crawler.base import CrawlerAuthError

    calls = []

    class RetryLogin(LoginSession):
        def _verify_cookie(self, cookie, playwright=None):
            calls.append(cookie)
            if len(calls) < 3:
                raise CrawlerAuthError("暂时不可用")
            return cookie

    settings = SettingsService(session_factory, base=base_settings)
    login, browser = _login(settings, [[{"name": "unb", "value": "same", "domain": ".goofish.com"}]],
        tmp_path, login_class=RetryLogin)
    try:
        login.start()
        assert _wait_until(lambda: len(calls) == 1)
        browser.last_context.page.confirmed = True
        assert _wait_until(lambda: len(calls) == 2)
        browser.last_context.page.confirmed = True
        assert _wait_status(login, "success")
        assert len(calls) == 3
    finally:
        login.stop()


def test_login_success_saves_goofish_cookie(session_factory, base_settings, tmp_path):
    settings_service = SettingsService(session_factory, base=base_settings)
    sequences = [
        [],
        [
            {"name": "t", "value": "abc", "domain": ".goofish.com"},
            {"name": "unb", "value": "user", "domain": ".goofish.com"},
            {"name": "unb", "value": "dXNlcg==", "domain": ".taobao.com"},
            {"name": "ck", "value": "x", "domain": ".taobao.com"},
        ],
    ]
    login, browser = _login(settings_service, sequences, tmp_path)
    login.start()
    assert _wait_status(login, "success")
    assert browser.launch_count == 1
    assert settings_service.get().xianyu_cookie == "t=abc; unb=user"


def test_login_checks_the_configured_browser_search_backend(session_factory, base_settings, tmp_path, monkeypatch):
    from goodprice.crawler import xianyu

    checked = []

    class Adapter:
        def __init__(self, cookie, **kwargs):
            checked.append(kwargs["search_backend"])
            self.cookie = cookie

        def search(self, keyword, **kwargs):
            checked.append(kwargs)
            return []

    monkeypatch.setattr(xianyu, "XianyuAdapter", Adapter)
    settings = SettingsService(session_factory, base_settings)
    settings.set_many({"xianyu_search_backend": "browser"})
    login, _ = _login(settings, [[{"name": "unb", "value": "fixture", "domain": ".goofish.com"}]],
        tmp_path, login_class=LoginSession)
    try:
        login.start()
        assert _wait_status(login, "success")
        assert checked == ["browser", {"max_items": 1, "attempts": 1}]
        assert settings.get().xianyu_cookie == "unb=fixture"
    finally:
        login.stop()


def test_anonymous_cookies_do_not_trigger_success(session_factory, base_settings, tmp_path):
    """回归：未登录时闲鱼也会种 t/cookie2/_tb_token_，绝不能误判成功。"""
    settings_service = SettingsService(session_factory, base=base_settings)
    anonymous = [
        {"name": "t", "value": "anon", "domain": ".goofish.com"},
        {"name": "cookie2", "value": "anon", "domain": ".goofish.com"},
        {"name": "_tb_token_", "value": "anon", "domain": ".goofish.com"},
    ]
    login, _ = _login(settings_service, [anonymous], tmp_path, timeout_seconds=0.3)
    login.start()
    assert _wait_status(login, "error")
    assert "登录超时" in login.status()[1]
    assert settings_service.get().xianyu_cookie == ""


def test_manual_confirm_cannot_save_anonymous_cookie(session_factory, base_settings, tmp_path):
    settings_service = SettingsService(session_factory, base=base_settings)
    sequences = [
        [
            {"name": "t", "value": "auth", "domain": ".goofish.com"},
        ]
    ]
    login, browser = _login(settings_service, sequences, tmp_path, timeout_seconds=0.3)
    login.start()
    assert _wait_status(login, "running")
    assert _wait_until(lambda: hasattr(browser, "last_context"))
    browser.last_context.page.confirmed = True  # 用户点击了窗口里的"登录完成"按钮
    assert _wait_status(login, "error")
    assert settings_service.get().xianyu_cookie == ""


def test_taobao_login_and_similar_domain_do_not_count(session_factory, base_settings, tmp_path):
    settings_service = SettingsService(session_factory, base=base_settings)
    cookies = [
        {"name": "unb", "value": "user", "domain": ".taobao.com"},
        {"name": "unb", "value": "user", "domain": "evilgoofish.com"},
        {"name": "t", "value": "anonymous", "domain": ".goofish.com"},
    ]
    login, _ = _login(settings_service, [cookies], tmp_path, timeout_seconds=0.3)
    login.start()
    assert _wait_status(login, "error")
    assert settings_service.get().xianyu_cookie == ""
    assert LoginSession._serialize(cookies) == "t=anonymous"


def test_login_error_surfaces_message(session_factory, base_settings, tmp_path):
    settings_service = SettingsService(session_factory, base=base_settings)

    def boom():
        raise RuntimeError("无法启动浏览器")

    login = LoginSession(
        settings_service,
        profile_dir=tmp_path / "profile",
        playwright_factory=boom,
    )
    login.start()
    assert _wait_status(login, "error")
    assert "无法启动浏览器" in login.status()[1]


def test_login_timeout_reports_error(session_factory, base_settings, tmp_path):
    settings_service = SettingsService(session_factory, base=base_settings)
    login, _ = _login(settings_service, [[]], tmp_path, timeout_seconds=0.3)
    login.start()
    assert _wait_status(login, "error")
    assert "登录超时" in login.status()[1]


def test_login_ignores_duplicate_start(session_factory, base_settings, tmp_path, monkeypatch):
    settings_service = SettingsService(session_factory, base=base_settings)
    login, browser = _login(settings_service, [[]], tmp_path, timeout_seconds=5)
    starting = threading.Event()
    release = threading.Event()
    other_started = threading.Event()
    results = []
    start = threading.Thread.start

    def delayed_start(thread):
        if thread.name == "goofish-login":
            if starting.is_set():
                other_started.set()
            else:
                starting.set()
                assert release.wait(4)
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", delayed_start)
    first, second = [threading.Thread(target=lambda: results.append(login.start())) for _ in range(2)]
    first.start()
    assert starting.wait(4)
    second.start()
    try:
        assert not other_started.wait(0.25)
    finally:
        release.set()
        first.join(timeout=4)
        second.join(timeout=4)
        login.stop()
    assert sorted(results) == [False, True]
    assert browser.launch_count <= 1


def test_login_status_exposed(session_factory, base_settings, tmp_path):
    settings_service = SettingsService(session_factory, base=base_settings)
    login, _ = _login(settings_service, [[]], tmp_path, timeout_seconds=5)
    assert login.status() == ("idle", "")
    login.start()
    assert login.status()[0] == "running"
    login.stop()


def test_docker_login_requires_novnc(session_factory, base_settings, tmp_path):
    settings_service = SettingsService(session_factory, base=base_settings)
    login, browser = _login(
        settings_service,
        [[]],
        tmp_path,
        runtime_mode="docker",
        novnc_enabled=False,
    )
    assert login.browser_accessible is False
    assert login.start() is False
    assert browser.launch_count == 0
    status, message = login.status()
    assert status == "error"
    assert "ENABLE_NOVNC=1" in message


@pytest.fixture
def verification_login(session_factory, base_settings, tmp_path, monkeypatch):
    settings = SettingsService(session_factory, base_settings)
    settings.set_many({"xianyu_cookie": "unb=fixture; t=old", "xianyu_search_backend": "browser",
                       "proxy": "http://fixture.invalid:1234"})
    store = ExecutionStore(session_factory)
    checked = []
    woken = []

    class Adapter:
        def __init__(self, cookie, **kwargs):
            self.cookie = cookie
            checked.append(("adapter", kwargs["search_backend"], kwargs["search_pages"], kwargs["proxy"]))

        def search(self, keyword, *, max_items, attempts):
            checked.append(("search", keyword, max_items, attempts))
            return []

        def fetch_detail(self, url):
            checked.append(("detail", url))
            return ListingDetail(description="fixture")

        def fetch_seller(self, user_id):
            checked.append(("seller", user_id))
            return SellerData(user_id, total_count=0)

    monkeypatch.setattr(xianyu, "XianyuAdapter", Adapter)
    candidate = [{"name": "unb", "value": "fixture", "domain": ".goofish.com"},
                 {"name": "t", "value": "fresh", "domain": ".goofish.com"}]
    login, browser = _login(settings, [candidate], tmp_path, login_class=LoginSession,
                            verification_store=store, wake=lambda: woken.append(store.verification()))
    try:
        yield settings, store, login, browser, checked, woken
    finally:
        login.stop()


def _pause(store, stage="search", target="fixture camera", account="fixture"):
    from goodprice.execution.verification import xianyu_account_key

    return store.pause_for_verification(datetime.now(timezone.utc), stage, target,
                                        account_key=xianyu_account_key(f"unb={account}"))


def _opened_page(browser):
    assert _wait_until(lambda: getattr(getattr(browser, "last_context", None), "page", None) is not None)
    page = browser.last_context.page
    assert _wait_until(lambda: page.confirmation_checks >= 2)
    return page


def test_verification_window_uses_native_browser_settings(verification_login):
    _, store, login, browser, _, _ = verification_login
    _pause(store, "detail", "12345")
    assert login.start()
    _opened_page(browser)

    assert browser.launch_options.get("no_viewport") is True
    assert "viewport" not in browser.launch_options
    assert "user_agent" not in browser.launch_options
    assert "--start-maximized" in browser.launch_options.get("args", [])


def test_verification_uses_installed_chrome_with_an_app_managed_profile(verification_login, monkeypatch):
    _, store, login, browser, checked, _ = verification_login
    monkeypatch.setattr(login, "_system_chrome_available", lambda: True, raising=False)
    monkeypatch.setenv("SECOND_EYE_BUNDLED_BROWSER", "1")
    incident = _pause(store, "detail", "12345")
    assert login.start()
    _opened_page(browser)

    assert browser.launch_options.get("channel") == "chrome"
    assert browser.launch_profile == str(login._profile_dir.with_name("profile_chrome"))
    assert browser.launch_options["headless"] is False
    assert checked == [] and store.verification().token == incident.token


def test_first_chrome_verification_waits_for_sign_in_before_opening_protected_detail(verification_login, monkeypatch):
    _, store, login, browser, checked, _ = verification_login
    monkeypatch.setattr(login, "_system_chrome_available", lambda: True, raising=False)
    browser.sequences = [[]]
    incident = _pause(store, "detail", "12345")
    assert login.start()
    assert _wait_until(lambda: "先登录" in login.status()[1])
    page = browser.last_context.page
    assert urlsplit(page.url).path == "/"
    assert checked == [] and store.verification().token == incident.token

    browser.last_context._seq = [[{"name": "unb", "value": "fixture", "domain": ".goofish.com"}]]
    assert _wait_until(lambda: page.url == "https://www.goofish.com/item?id=12345")
    assert checked == [] and store.verification().token == incident.token


def test_without_system_chrome_verification_keeps_the_existing_bundled_profile(verification_login, monkeypatch):
    _, store, login, browser, _, _ = verification_login
    monkeypatch.setattr(login, "_system_chrome_available", lambda: False, raising=False)
    monkeypatch.setenv("SECOND_EYE_BUNDLED_BROWSER", "1")
    _pause(store, "detail", "12345")
    assert login.start()
    _opened_page(browser)

    assert browser.launch_options.get("channel") == "chromium"
    assert browser.launch_profile == str(login._profile_dir)


def test_docker_verification_uses_installed_chrome_through_novnc(verification_login, monkeypatch):
    from goodprice.crawler import login as login_module

    _, store, login, browser, _, _ = verification_login
    login._runtime_mode = "docker"
    login._novnc_enabled = True
    monkeypatch.setattr(login_module, "sys", SimpleNamespace(platform="linux"), raising=False)
    real_access = login_module.os.access
    monkeypatch.setattr(login_module.os, "access",
                        lambda path, mode: path == "/opt/google/chrome/chrome" or real_access(path, mode))
    _pause(store, "detail", "12345")
    assert login.start()
    _opened_page(browser)

    assert browser.launch_options.get("channel") == "chrome"
    assert "--start-maximized" not in browser.launch_options.get("args", [])
    assert browser.launch_profile == str(login._profile_dir.with_name("profile_chrome"))


def test_chrome_launch_failure_uses_the_existing_chromium_profile(verification_login, monkeypatch):
    _, store, login, browser, checked, _ = verification_login
    monkeypatch.setattr(login, "_system_chrome_available", lambda: True)
    monkeypatch.setenv("SECOND_EYE_BUNDLED_BROWSER", "1")
    real_launch = browser.launch_persistent_context
    attempted = []

    def launch(profile_dir, **options):
        attempted.append((profile_dir, options["channel"]))
        if options["channel"] == "chrome":
            raise PlaywrightError("fixture Chrome launch failure")
        return real_launch(profile_dir, **options)

    monkeypatch.setattr(browser, "launch_persistent_context", launch)
    incident = _pause(store, "detail", "12345")
    assert login.start()
    _opened_page(browser)

    assert attempted == [(str(login._profile_dir.with_name("profile_chrome")), "chrome"),
                         (str(login._profile_dir), "chromium")]
    assert login.browser_name == "Chromium"
    assert checked == [] and store.verification().token == incident.token


@pytest.mark.parametrize(("stage", "target", "path", "key", "expected"), [
    ("search", "fixture camera", "/search", "q", ("search", "fixture camera", 1, 1)),
    ("detail", "12345", "/item", "id", ("detail", "https://www.goofish.com/item?id=12345")),
    ("seller", "67890", "/personal", "userId", ("seller", "67890")),
])
def test_human_verification_rechecks_only_the_blocked_stage(verification_login, stage, target, path, key, expected):
    settings, store, login, browser, checked, woken = verification_login
    incident = _pause(store, stage, target)
    assert login.start()
    page = _opened_page(browser)
    address = urlsplit(page.url)
    assert (address.scheme, address.hostname, address.path) == ("https", "www.goofish.com", path)
    assert parse_qs(address.query)[key] == [target]
    assert store.verification().token == incident.token
    assert settings.get().xianyu_cookie == "unb=fixture; t=old"
    assert checked == []

    page.confirmed = True

    assert _wait_status(login, "success")
    assert login.verification_status
    assert checked == [("adapter", "browser", 1, "http://fixture.invalid:1234"), expected]
    assert store.verification() is None
    assert settings.get().xianyu_cookie == "unb=fixture; t=fresh"
    assert woken == [None]


def test_human_verification_does_not_probe_a_different_account(verification_login):
    settings, store, login, browser, checked, woken = verification_login
    incident = _pause(store, account="different")
    assert login.start()
    page = _opened_page(browser)
    page.confirmed = True

    assert _wait_until(lambda: "账号" in login.status()[1])
    assert checked == []
    assert woken == []
    assert store.verification().token == incident.token
    assert settings.get().xianyu_cookie == "unb=fixture; t=old"


def test_failed_verification_requires_another_confirmation(verification_login, monkeypatch):
    settings, store, login, browser, checked, woken = verification_login
    incident = _pause(store)
    search = xianyu.XianyuAdapter.search

    def challenged(adapter, keyword, **kwargs):
        search(adapter, keyword, **kwargs)
        raise CrawlerVerificationError("fixture response should not reach the UI")

    monkeypatch.setattr(xianyu.XianyuAdapter, "search", challenged)
    assert login.start()
    page = _opened_page(browser)
    page.confirmed = True
    assert _wait_until(lambda: checked.count(("search", "fixture camera", 1, 1)) == 1)
    checks_at_failure = page.confirmation_checks
    assert _wait_until(lambda: page.confirmation_checks >= checks_at_failure + 2)
    assert login.status()[0] == "running"
    assert "已收到确认" in login.status()[1] and "后台复查" in login.status()[1]
    assert page.verification_feedback == [login.status()[1]]
    assert checked.count(("search", "fixture camera", 1, 1)) == 1
    assert store.verification().token == incident.token
    assert settings.get().xianyu_cookie == "unb=fixture; t=old"
    assert woken == []

    monkeypatch.setattr(xianyu.XianyuAdapter, "search", search)
    page.confirmed = True
    assert _wait_status(login, "success")
    assert checked.count(("search", "fixture camera", 1, 1)) == 2


def test_normal_login_challenge_pauses_and_waits_for_confirmation(verification_login, monkeypatch):
    settings, store, login, browser, checked, woken = verification_login
    settings.set_many({"xianyu_cookie": ""})
    search = xianyu.XianyuAdapter.search

    def challenged(adapter, keyword, **kwargs):
        search(adapter, keyword, **kwargs)
        raise CrawlerVerificationError("fixture challenge")

    monkeypatch.setattr(xianyu.XianyuAdapter, "search", challenged)
    assert login.start()
    assert _wait_until(lambda: store.verification() is not None)
    assert store.verification().target == "闲置"
    page = _opened_page(browser)
    assert _wait_until(lambda: urlsplit(page.url).path == "/search")
    assert login.verification_status
    assert checked.count(("search", "闲置", 1, 1)) == 1
    assert settings.get().xianyu_cookie == ""

    monkeypatch.setattr(xianyu.XianyuAdapter, "search", search)
    page.confirmed = True
    assert _wait_status(login, "success")
    assert checked.count(("search", "闲置", 1, 1)) == 2
    assert settings.get().xianyu_cookie == "unb=fixture; t=fresh"
    assert woken == [None]


def test_empty_seller_profile_cannot_clear_verification(verification_login, monkeypatch):
    settings, store, login, browser, _, woken = verification_login
    incident = _pause(store, "seller", "67890")
    monkeypatch.setattr(xianyu.XianyuAdapter, "fetch_seller", lambda adapter, target: SellerData(target))
    assert login.start()
    page = _opened_page(browser)
    page.confirmed = True

    assert _wait_until(lambda: "仍未通过" in login.status()[1])
    assert store.verification().token == incident.token
    assert settings.get().xianyu_cookie == "unb=fixture; t=old"
    assert woken == []


@pytest.mark.parametrize("change", ["cookie", "backend", "closed", "cancelled"])
def test_verification_cannot_resume_if_the_attempt_changes_during_probe(verification_login, monkeypatch, change):
    settings, store, login, browser, _, woken = verification_login
    incident = _pause(store)
    probing = threading.Event()
    unblocked = threading.Event()

    def blocked_search(adapter, keyword, **kwargs):
        probing.set()
        assert unblocked.wait(timeout=4)
        return []

    monkeypatch.setattr(xianyu.XianyuAdapter, "search", blocked_search)
    assert login.start()
    page = _opened_page(browser)
    page.confirmed = True
    try:
        assert probing.wait(timeout=4)
        if change == "cookie":
            settings.set_many({"xianyu_cookie": "unb=new-login"})
        elif change == "backend":
            settings.set_many({"xianyu_search_backend": "http"})
        elif change == "closed":
            page.close()
        else:
            cancel = threading.Thread(target=login.stop)
            cancel.start()
            assert _wait_until(login._stop.is_set)
    finally:
        unblocked.set()

    message = {"cookie": "设置", "backend": "设置", "closed": "关闭", "cancelled": "取消"}
    assert _wait_until(lambda: message[change] in login.status()[1])
    assert store.verification().token == incident.token
    assert settings.get().xianyu_cookie == ("unb=new-login" if change == "cookie" else "unb=fixture; t=old")
    assert woken == []
