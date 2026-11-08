import logging
import os
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from playwright.sync_api import sync_playwright

from goodprice.config import PROJECT_ROOT
from goodprice.crawler.constants import GOOFISH_HOME, USER_AGENT

logger = logging.getLogger(__name__)

LOGIN_PROFILE_DIR = PROJECT_ROOT / "data" / "browser_profile"

# 淘宝系真正的登录态 cookie（未登录时不会出现）；`t`/`cookie2` 匿名访问也会种，不能作为登录依据
LOGIN_COOKIES = ("unb", "sn", "uc1", "lgc")

CONFIRM_SCRIPT = r"""
(function () {
  function addBtn() {
    if (document.getElementById('se-login-done')) return;
    var btn = document.createElement('div');
    btn.id = 'se-login-done';
    btn.textContent = '\u2714 登录完成，点这里保存';
    btn.style.cssText = 'position:fixed;top:16px;right:16px;z-index:999999;' +
      'background:#16a34a;color:#fff;padding:10px 16px;border-radius:8px;' +
      'font:14px/1.4 sans-serif;cursor:pointer;box-shadow:0 2px 8px rgba(0,0,0,.3);';
    btn.addEventListener('click', function () {
      document.documentElement.setAttribute('data-se-login-done', '1');
      btn.textContent = '\u5df2\u786e\u8ba4\uff0c\u6b63\u5728\u4fdd\u5b58...';
    });
    document.documentElement.appendChild(btn);
  }
  addBtn();
  document.addEventListener('DOMContentLoaded', addBtn);
})();
"""


class LoginSession:
    """一键登录：弹出真实浏览器窗口让用户自己完成登录（密码不经过本程序），
    登录成功后自动抓取闲鱼 Cookie 存入设置。使用持久化 profile，下次可免登录。"""

    def __init__(
        self,
        settings_service,
        profile_dir: Path = LOGIN_PROFILE_DIR,
        timeout_seconds: float = 300.0,
        poll_interval: float = 3.0,
        playwright_factory: Optional[Callable] = None,
        runtime_mode: str = "local",
        novnc_enabled: bool = False,
    ):
        self._settings_service = settings_service
        self._profile_dir = Path(profile_dir)
        self._timeout_seconds = timeout_seconds
        self._poll_interval = poll_interval
        self._playwright_factory = playwright_factory or sync_playwright
        self._runtime_mode = runtime_mode
        self._novnc_enabled = novnc_enabled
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

    def _set_status(self, status: str, message: str) -> None:
        with self._lock:
            self._status = status
            self._message = message

    def start(self) -> bool:
        with self._lock:
            if self._status == "running":
                return False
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
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)

    def _run(self) -> None:
        try:
            self._clear_profile_locks()
            with self._playwright_factory() as p:
                context = p.chromium.launch_persistent_context(
                    str(self._profile_dir),
                    headless=False,
                    user_agent=USER_AGENT,
                    viewport={"width": 1280, "height": 900},
                    **({"channel": "chromium"} if os.environ.get("SECOND_EYE_BUNDLED_BROWSER") == "1" else {}),
                )
                context.add_init_script(CONFIRM_SCRIPT)
                closed = threading.Event()
                context.on("close", lambda: closed.set())
                try:
                    page = context.new_page()
                    page.goto(GOOFISH_HOME, wait_until="domcontentloaded", timeout=45000)
                    self._set_status(
                        "running",
                        "容器浏览器已启动，请在 noVNC 中扫码或登录，完成后会自动保存"
                        if self.is_remote_browser
                        else "浏览器窗口已打开，请扫码或登录，完成后会自动保存",
                    )
                    deadline = time.time() + self._timeout_seconds
                    while time.time() < deadline:
                        if self._stop.is_set():
                            self._set_status("error", "登录已取消")
                            return
                        if closed.is_set():
                            self._set_status("error", "浏览器窗口已关闭，未完成登录")
                            return
                        cookies = context.cookies()
                        if self._has_login_cookie(cookies):
                            cookie_str = self._serialize(cookies)
                            self._settings_service.set_many({"xianyu_cookie": cookie_str})
                            logger.info(
                                "闲鱼一键登录成功，Cookie 已保存（%s 个字段）",
                                len(cookie_str.split("; ")) if cookie_str else 0,
                            )
                            self._set_status("success", "已捕获闲鱼登录 Cookie，运行任务可验证接口登录状态")
                            return
                        if self._confirmed(page):
                            self._set_status("running", "尚未捕获闲鱼登录态，请在闲鱼页面完成登录后等待保存")
                        self._stop.wait(self._poll_interval)
                    self._set_status("error", "登录超时，请重新点击登录并尽快完成")
                finally:
                    try:
                        context.close()
                    except Exception:
                        pass
        except Exception as exc:
            logger.exception("闲鱼一键登录失败")
            self._set_status("error", f"登录失败：{exc}"[:200])

    def _clear_profile_locks(self) -> None:
        """清理容器重启后残留的 Chromium Profile 锁。"""
        for name in ("SingletonCookie", "SingletonLock", "SingletonSocket"):
            lock = self._profile_dir / name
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
    def _confirmed(page) -> bool:
        try:
            return (
                page.evaluate(
                    "document.documentElement.getAttribute('data-se-login-done') === '1'"
                )
                is True
            )
        except Exception:
            return False

    @staticmethod
    def _serialize(cookies) -> str:
        parts = []
        for c in cookies:
            domain = c.get("domain", "")
            if LoginSession._is_goofish_domain(domain) and c.get("value"):
                parts.append(f"{c['name']}={c['value']}")
        return "; ".join(parts)
