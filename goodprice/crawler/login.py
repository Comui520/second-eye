import logging
import os
import sys
import threading
import time
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from goodprice.config import PROJECT_ROOT
from goodprice.crawler.base import (
    CrawlerAuthError,
    CrawlerBrowserError,
    CrawlerNetworkError,
    CrawlerResponseError,
    CrawlerVerificationError,
)
from goodprice.crawler.constants import CHROME_DOWNLOAD_URL, GOOFISH_HOME, NAV_TIMEOUT_MS
from goodprice.execution.verification import verification_url, xianyu_account_key

logger = logging.getLogger(__name__)

LOGIN_PROFILE_DIR = PROJECT_ROOT / "data" / "browser_profile"

# 淘宝系真正的登录态 cookie（未登录时不会出现）；`t`/`cookie2` 匿名访问也会种，不能作为登录依据
LOGIN_COOKIES = ("unb", "sn", "uc1", "lgc")
LOGIN_PROBE_KEYWORD = "闲置"

_CONFIRM_SCRIPT = """
(function () {
  const verification = __VERIFICATION__;
  const host = location.hostname.toLowerCase();
  const goofish = host === 'goofish.com' || host.endsWith('.goofish.com');
  if (window !== window.top || location.protocol !== 'https:' ||
      !(goofish || (verification && host === 'sec.taobao.com'))) return;
  const mode = verification ? 'verification' : 'login';
  const label = verification ? '验证完成，继续监控' : '✔ 登录完成，点这里保存';
  function addBtn() {
    const existing = document.getElementById('se-login-done');
    if (existing) {
      if (!verification || existing.dataset.mode === mode) return;
      existing.closest('#se-login-controls')?.remove();
      existing.remove();
    }
    const controls = document.createElement('div');
    controls.id = 'se-login-controls';
    controls.style.cssText = 'position:fixed;inset-block-start:12px;inset-inline-end:12px;z-index:999999;' +
      'display:grid;justify-items:end;gap:6px;max-inline-size:min(24rem,calc(100vw - 24px));';
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.id = 'se-login-done';
    btn.dataset.mode = mode;
    btn.dataset.label = label;
    btn.textContent = label;
    btn.style.cssText = 'box-sizing:border-box;max-inline-size:100%;overflow-wrap:anywhere;' +
      'background:#16a34a;color:#fff;padding:10px 16px;border-radius:8px;' +
      'font:14px/1.4 sans-serif;cursor:pointer;box-shadow:0 2px 8px rgba(0,0,0,.3);';
    controls.appendChild(btn);
    const feedback = verification ? document.createElement('div') : null;
    if (feedback) {
      feedback.id = 'se-verification-feedback';
      feedback.setAttribute('role', 'status');
      feedback.hidden = true;
      feedback.style.cssText = 'box-sizing:border-box;background:#fff;color:#1c1917;border:1px solid #d6d3d1;' +
        'padding:8px 12px;border-radius:8px;font:14px/1.5 sans-serif;overflow-wrap:anywhere;';
      btn.setAttribute('aria-describedby', feedback.id);
      controls.appendChild(feedback);
    }
    btn.addEventListener('click', function (event) {
      if (!event.isTrusted) return;
      document.documentElement.setAttribute('data-se-login-done', mode);
      btn.textContent = verification ? '正在复查…' : '已确认，正在保存…';
      if (feedback) {
        btn.disabled = true;
        feedback.textContent = '已收到确认，正在复查原来的闲鱼操作。';
        feedback.hidden = false;
      }
    });
    document.documentElement.appendChild(controls);
  }
  if (document.documentElement) addBtn();
  document.addEventListener('DOMContentLoaded', addBtn);
})();
"""
CONFIRM_SCRIPT = _CONFIRM_SCRIPT.replace("__VERIFICATION__", "false")
VERIFICATION_CONFIRM_SCRIPT = _CONFIRM_SCRIPT.replace("__VERIFICATION__", "true")

_TAKE_CONFIRMATION = """mode => {
    const host = location.hostname.toLowerCase();
    const goofish = host === 'goofish.com' || host.endsWith('.goofish.com');
    if (location.protocol !== 'https:' ||
        !(goofish || (mode === 'verification' && host === 'sec.taobao.com'))) return false;
    const button = document.getElementById('se-login-done');
    if (button?.dataset.mode !== mode ||
        document.documentElement.getAttribute('data-se-login-done') !== mode) return false;
    document.documentElement.removeAttribute('data-se-login-done');
    if (mode === 'login') button.textContent = button.dataset.label;
    return true;
}"""

_SHOW_VERIFICATION_FEEDBACK = """message => {
    const button = document.getElementById('se-login-done');
    const feedback = document.getElementById('se-verification-feedback');
    if (button?.dataset.mode !== 'verification' || !feedback) return;
    button.disabled = false;
    button.textContent = '再次复查';
    feedback.textContent = message;
    feedback.hidden = false;
}"""


class LoginSession:
    """在持久化浏览器窗口中登录闲鱼或处理平台要求的人工验证。"""

    def __init__(
        self,
        settings_service,
        profile_dir: Path = LOGIN_PROFILE_DIR,
        timeout_seconds: float = 300.0,
        poll_interval: float = 3.0,
        playwright_factory: Optional[Callable] = None,
        runtime_mode: str = "local",
        novnc_enabled: bool = False,
        *,
        verification_store=None,
        wake: Optional[Callable[[], None]] = None,
    ):
        self._settings_service = settings_service
        self._profile_dir = Path(profile_dir)
        self._timeout_seconds = timeout_seconds
        self._poll_interval = poll_interval
        self._playwright_factory = playwright_factory or sync_playwright
        self._runtime_mode = runtime_mode
        self._novnc_enabled = novnc_enabled
        self._verification_store = verification_store
        self._wake = wake
        self._verification_status = False
        self._browser_name: str | None = None
        self._status = "idle"
        self._message = ""
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None

    @property
    def is_remote_browser(self) -> bool:
        return self._runtime_mode.lower() in {"docker", "container", "remote"}

    @property
    def browser_accessible(self) -> bool:
        return not self.is_remote_browser or self._novnc_enabled

    @property
    def chrome_download_url(self) -> str:
        return CHROME_DOWNLOAD_URL if sys.platform == "win32" and not self.is_remote_browser else ""

    def unavailable_reason(self) -> str:
        if self.is_remote_browser and not self._novnc_enabled:
            return (
                "当前运行在 Docker 容器中，noVNC 未启用，无法在宿主机显示浏览器。"
                "请在 .env 设置 ENABLE_NOVNC=1 并重启容器，或改用本地 uv/Conda 启动。"
            )
        return ""

    def status(self) -> tuple[str, str]:
        with self._lock:
            return self._status, self._message

    @property
    def verification_status(self) -> bool:
        with self._lock:
            return self._verification_status

    @property
    def browser_name(self) -> str:
        with self._lock:
            launched = self._browser_name
        return launched or ("Chrome" if self._system_chrome_available() else "Chromium")

    def _set_status(self, status: str, message: str, *, verification: bool | None = None) -> None:
        with self._lock:
            self._status = status
            self._message = message
            if verification is not None:
                self._verification_status = verification

    def start(self) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._verification_status = False
            self._browser_name = None
            if not self.browser_accessible:
                self._status = "error"
                self._message = self.unavailable_reason()
                return False
            self._status = "running"
            self._message = (
                "正在启动容器浏览器，请通过 noVNC 查看…"
                if self.is_remote_browser
                else "正在打开本机浏览器窗口…"
            )
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, daemon=True, name="goofish-login")
            self._thread.start()
            return True

    def stop(self) -> None:
        with self._lock:
            self._stop.set()
            thread = self._thread
        if thread and thread is not threading.current_thread():
            thread.join(timeout=5)

    def _platform_lock(self):
        store = self._verification_store
        return store.platform_lock if store is not None else nullcontext()

    def _pending_verification(self):
        store = self._verification_store
        return store.verification() if store is not None else None

    @staticmethod
    def _adapter(cookie, settings, playwright):
        from goodprice.crawler.xianyu import XianyuAdapter

        return XianyuAdapter(
            cookie, proxy=settings.proxy, search_pages=1,
            search_backend=settings.xianyu_search_backend,
            request_interval_seconds=settings.execution_platform_interval_seconds,
            playwright_factory=lambda: nullcontext(playwright),
        )

    def _verify_cookie(self, cookie: str, playwright) -> str:
        adapter = self._adapter(cookie, self._settings_service.get(), playwright)
        adapter.search(LOGIN_PROBE_KEYWORD, max_items=1, attempts=1)
        return adapter.cookie

    @staticmethod
    def _system_chrome_available() -> bool:
        if sys.platform.startswith("linux"):
            return os.access("/opt/google/chrome/chrome", os.X_OK)
        if sys.platform == "darwin":
            return os.access("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", os.X_OK)
        if sys.platform != "win32":
            return False
        roots = (os.environ.get(name) for name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "LOCALAPPDATA"))
        return any(root and (Path(root) / "Google/Chrome/Application/chrome.exe").is_file() for root in roots)

    def _launch_interactive_context(self, playwright, *, headless: bool = False):
        options = {"headless": headless, "no_viewport": True}
        if not headless and not self.is_remote_browser:
            options["args"] = ["--start-maximized"]
        if self._verification_store is not None and (proxy := self._settings_service.get().proxy):
            options["proxy"] = {"server": proxy}
        if self._system_chrome_available():
            profile = self._profile_dir.with_name(f"{self._profile_dir.name}_chrome")
            try:
                context = playwright.chromium.launch_persistent_context(str(profile), channel="chrome", **options)
            except PlaywrightError as exc:
                logger.warning("Chrome 验证窗口启动失败 (%s)，使用 Chromium", type(exc).__name__)
            else:
                with self._lock:
                    self._browser_name = "Chrome"
                return context

        if os.environ.get("SECOND_EYE_BUNDLED_BROWSER") == "1":
            options["channel"] = "chromium"
        self._clear_profile_locks(self._profile_dir)
        context = playwright.chromium.launch_persistent_context(str(self._profile_dir), **options)
        with self._lock:
            self._browser_name = "Chromium"
        return context

    def _run(self) -> None:
        try:
            with self._platform_lock():
                incident = self._pending_verification()
            if incident is not None:
                self._set_status(
                    "running", "正在启动容器验证窗口，请通过 noVNC 查看…" if self.is_remote_browser
                    else f"正在打开 {self.browser_name} 闲鱼验证窗口…",
                    verification=True,
                )
            closed = threading.Event()
            if self._interrupted(closed):
                return
            with self._playwright_factory() as p:
                context = self._launch_interactive_context(p)
                context.on("close", lambda: closed.set())
                try:
                    page = context.new_page()
                    page.on("close", lambda: closed.set())
                    if incident is None:
                        context.add_init_script(CONFIRM_SCRIPT)
                        incident = self._wait_for_login(context, page, p, closed)
                    if incident is not None and not self._interrupted(closed):
                        self._wait_for_verification(incident, context, page, p, closed)
                except Exception:
                    if not self._interrupted(closed):
                        raise
                finally:
                    try:
                        context.close()
                    except Exception:
                        pass
        except Exception as exc:
            logger.warning("闲鱼一键登录失败 (%s)", type(exc).__name__)
            self._set_status("error", "无法启动浏览器或打开闲鱼。请检查浏览器安装、网络和代理设置")

    def _interrupted(self, closed) -> bool:
        action = "验证" if self.verification_status else "登录"
        if self._stop.is_set():
            self._set_status("error", f"{action}已取消")
        elif closed.is_set():
            self._set_status("error", f"浏览器窗口已关闭，未完成{action}")
        else:
            return False
        return True

    def _wait_for_login(self, context, page, playwright, closed):
        page.goto(GOOFISH_HOME, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
        self._set_status(
            "running", "容器浏览器已启动，请在 noVNC 中扫码或登录，完成后会自动保存"
            if self.is_remote_browser else "浏览器窗口已打开，请扫码或登录，完成后会自动保存",
        )
        deadline = time.monotonic() + self._timeout_seconds
        checked_cookie = None
        while time.monotonic() < deadline:
            if self._interrupted(closed):
                return None
            cookies = context.cookies()
            confirmed = self._take_confirmation(page)
            cookie = self._serialize(cookies) if self._has_login_cookie(cookies) else None
            with self._platform_lock():
                incident = self._pending_verification()
                if incident is not None:
                    return incident
                if self._interrupted(closed):
                    return None
                if cookie and (cookie != checked_cookie or confirmed):
                    checked_cookie = cookie
                    incident, finished = self._try_login(cookie, playwright, closed)
                    if incident is not None or finished:
                        return incident
                elif confirmed and cookie is None:
                    self._set_status("running", "尚未捕获闲鱼登录态，请在闲鱼页面完成登录后等待保存")
            self._stop.wait(self._poll_interval)
        self._set_status("error", "登录超时，请重新点击登录并尽快完成")
        return None

    def _try_login(self, cookie, playwright, closed):
        store = self._verification_store
        expected = self._settings_service.get().xianyu_cookie if store is not None else None
        self._set_status("running", "正在验证闲鱼接口登录状态，请保留当前窗口…")
        try:
            verified = self._verify_cookie(cookie, playwright)
        except CrawlerVerificationError:
            if store is not None:
                return store.pause_for_verification(
                    datetime.now(timezone.utc), "search", LOGIN_PROBE_KEYWORD,
                    account_key=xianyu_account_key(cookie),
                ), False
            self._set_status("running", "闲鱼要求人工验证。请在当前窗口搜索一个商品，按页面提示处理后点绿色保存按钮")
        except CrawlerAuthError:
            self._set_status("running", "登录信息未通过接口验证，请在当前窗口重新登录或完成安全验证，完成后点绿色保存按钮")
        except (CrawlerResponseError, CrawlerNetworkError, CrawlerBrowserError):
            self._set_status("running", "当前搜索方式暂时无法验证登录。请确认闲鱼页面能搜索，再点绿色保存按钮")
        except Exception as exc:
            logger.warning("闲鱼登录验证失败 (%s)", type(exc).__name__)
            self._set_status("running", "暂时无法验证闲鱼登录，请查看运行日志或在当前窗口再次确认")
        else:
            if self._interrupted(closed):
                return None, True
            incident = self._pending_verification()
            if incident is not None:
                return incident, False
            if store is None:
                self._settings_service.set_many({"xianyu_cookie": verified})
            elif not self._settings_service.replace_cookie(expected, verified):
                self._set_status("running", "验证期间闲鱼登录设置已更新，请确认当前账号后再点绿色保存按钮")
                return None, False
            logger.info("闲鱼接口登录验证通过，Cookie 已保存")
            self._set_status("success", "闲鱼接口登录验证通过，Cookie 已保存")
            return None, True
        return None, False

    def _wait_for_verification(self, incident, context, page, playwright, closed):
        self._set_status("running", "正在打开待验证的闲鱼页面…", verification=True)
        try:
            target_url = verification_url(incident)
        except ValueError:
            self._set_status("error", "无法识别待验证的闲鱼页面，监控仍暂停")
            return
        if not self._has_login_cookie(context.cookies()):
            if not self._wait_for_verification_login(incident, context, page, closed):
                return
        context.add_init_script(VERIFICATION_CONFIRM_SCRIPT)
        page.goto(target_url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
        guidance = "请在闲鱼页面完成验证，再点「验证完成，继续监控」"
        if self.is_remote_browser:
            guidance = "请通过 noVNC 打开验证窗口。" + guidance
        self._set_status("running", guidance)
        deadline = time.monotonic() + self._timeout_seconds
        while time.monotonic() < deadline:
            if self._interrupted(closed):
                return
            if self._take_confirmation(page, verification=True):
                cookies = context.cookies()
                if not self._has_login_cookie(cookies):
                    self._set_status("running", "请在闲鱼页面登录触发验证的账号，然后再次确认")
                elif self._try_verification(incident, target_url, self._serialize(cookies), page, playwright, closed):
                    return
                try:
                    page.evaluate(_SHOW_VERIFICATION_FEEDBACK, self.status()[1])
                except PlaywrightError:
                    pass
            self._stop.wait(self._poll_interval)
        self._set_status("error", "验证窗口超时，请从设置重新打开")

    def _wait_for_verification_login(self, incident, context, page, closed) -> bool:
        self._set_status("running", "请先登录触发验证的闲鱼账号，程序会打开原来的待验证页面。")
        page.goto(GOOFISH_HOME, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
        deadline = time.monotonic() + self._timeout_seconds
        while time.monotonic() < deadline:
            if self._interrupted(closed):
                return False
            cookies = context.cookies()
            if self._has_login_cookie(cookies) and (
                incident.account_key is None or xianyu_account_key(self._serialize(cookies)) == incident.account_key
            ):
                return True
            self._stop.wait(self._poll_interval)
        self._set_status("error", "登录等待超时，任务仍暂停。请从设置重新打开验证窗口。")
        return False

    def _try_verification(self, incident, target_url, cookie, page, playwright, closed) -> bool:
        account = xianyu_account_key(cookie)
        if incident.account_key is not None and account != incident.account_key:
            self._set_status("running", "请切换到触发验证的闲鱼账号，然后再次确认")
            return False
        with self._verification_store.platform_lock:
            if self._interrupted(closed):
                return True
            current = self._pending_verification()
            if current is None or current.token != incident.token:
                self._set_status("error", "待验证请求已变化，请从设置重新打开验证窗口")
                return True
            settings = self._settings_service.get()
            self._set_status("running", "正在重新检查原先受阻的闲鱼操作，请保留当前窗口…")
            try:
                verified = self._verify_recovery(incident, target_url, cookie, settings, playwright)
                if not verified or (account is not None and xianyu_account_key(verified) != account):
                    raise CrawlerAuthError("闲鱼账号已变化")
                # A synchronous Playwright operation receives window-close events after the probe.
                page.evaluate("true")
            except CrawlerVerificationError:
                self._set_status("running", "已收到确认。后台复查时，闲鱼仍要求人工验证，监控继续暂停。")
            except CrawlerAuthError:
                self._set_status("running", "闲鱼登录未通过。请登录触发验证的账号，然后再次确认")
            except (CrawlerResponseError, CrawlerNetworkError, CrawlerBrowserError, PlaywrightError):
                self._set_status("running", "原先受阻的闲鱼操作仍未通过，请确认页面可以打开后再次确认")
            except Exception as exc:
                logger.warning("闲鱼验证检查失败 (%s)", type(exc).__name__)
                self._set_status("running", "暂时无法检查闲鱼验证结果，请稍后再次确认")
            else:
                return self._finish_verification(incident, settings, verified, closed)
        return self._interrupted(closed)

    def _verify_recovery(self, incident, target_url, cookie, settings, playwright) -> str:
        adapter = self._adapter(cookie, settings, playwright)
        if incident.stage == "search":
            adapter.search(incident.target, max_items=1, attempts=1)
        elif incident.stage == "detail":
            adapter.fetch_detail(target_url)
        elif incident.stage == "seller":
            seller = adapter.fetch_seller(incident.target)
            if seller.seller_uid != incident.target or not (
                seller.nickname.strip() or seller.positive_count is not None or seller.total_count is not None or seller.tags
            ):
                raise CrawlerResponseError("闲鱼卖家页面未返回有效资料")
        else:
            raise CrawlerResponseError("无法识别待验证操作")
        return adapter.cookie

    def _finish_verification(self, incident, settings, verified, closed) -> bool:
        def apply(session):
            if not self._settings_service.replace_cookie(settings.xianyu_cookie, verified, session=session):
                return False
            current = self._settings_service.get(session=session)
            return (
                not closed.is_set()
                and current.proxy == settings.proxy
                and current.xianyu_search_backend == settings.xianyu_search_backend
                and current.execution_platform_interval_seconds == settings.execution_platform_interval_seconds
            )

        try:
            with self._lock:
                resumed = not self._stop.is_set() and not closed.is_set() and self._verification_store.resume_verification(
                    incident.token, datetime.now(timezone.utc), apply=apply,
                    platform_interval=settings.execution_platform_interval_seconds,
                )
        except Exception as exc:
            logger.warning("保存闲鱼验证结果失败 (%s)", type(exc).__name__)
            self._set_status("running", "暂时无法保存闲鱼验证结果，请稍后再次确认")
            return self._interrupted(closed)
        if not resumed:
            if self._interrupted(closed):
                return True
            self._set_status("running", "验证期间闲鱼设置或待验证请求已更新，请确认后再试")
            return False
        if self._wake is not None:
            try:
                self._wake()
            except Exception as exc:
                logger.warning("恢复闲鱼监控后唤醒调度失败 (%s)", type(exc).__name__)
        self._set_status("success", "闲鱼验证通过，已恢复监控")
        return True

    @staticmethod
    def _clear_profile_locks(profile_dir: Path) -> None:
        """清理容器重启后残留的 Chromium Profile 锁。"""
        for name in ("SingletonCookie", "SingletonLock", "SingletonSocket"):
            lock = profile_dir / name
            try:
                if lock.is_symlink() or lock.exists():
                    lock.unlink()
            except OSError as exc:
                logger.warning("清理浏览器 Profile 锁失败 %s: %s", lock, exc)

    @staticmethod
    def _has_login_cookie(cookies) -> bool:
        return any(
            c.get("name") in LOGIN_COOKIES and c.get("value")
            and LoginSession._is_goofish_domain(c.get("domain", "")) for c in cookies
        )

    @staticmethod
    def _is_goofish_domain(domain) -> bool:
        domain = domain.lower().lstrip(".")
        return domain == "goofish.com" or domain.endswith(".goofish.com")

    @staticmethod
    def _take_confirmation(page, *, verification: bool = False) -> bool:
        try:
            # Poll the browser after redirects so Playwright can deliver page-close events.
            return page.evaluate(_TAKE_CONFIRMATION, "verification" if verification else "login") is True
        except PlaywrightError:
            return False

    @staticmethod
    def _serialize(cookies) -> str:
        parts = []
        for c in cookies:
            domain = c.get("domain", "")
            if LoginSession._is_goofish_domain(domain) and c.get("value"):
                parts.append(f"{c['name']}={c['value']}")
        return "; ".join(parts)
