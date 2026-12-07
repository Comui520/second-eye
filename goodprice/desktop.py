"""Windows desktop controller and its supervised local web-server process."""

import argparse
import ctypes
import hmac
import json
import logging
import os
import queue
import secrets
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import webbrowser
from contextlib import closing
from pathlib import Path
from urllib.request import Request, urlopen

APP_MUTEX = r"Local\SecondEye"
INSTANCE_FILE = "desktop-instance.json"


def default_data_dir() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    return (Path(local) if local else Path.home() / "AppData" / "Local") / "SecondEye"


def configure_bundle_environment(data_dir: Path | None = None) -> None:
    media_directories = []
    if data_dir is not None:
        media_directories.append(data_dir / "media-tools" / "bin")
    if getattr(sys, "frozen", False):
        bundle = Path(sys._MEIPASS)
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(bundle / "browser")
        os.environ["SECOND_EYE_BUNDLED_BROWSER"] = "1"
        media_directories.append(bundle / "media-tools" / "bin")
    media_paths = [str(path) for path in media_directories if path.is_dir()]
    if media_paths:
        existing = os.environ.get("PATH", "").split(os.pathsep)
        os.environ["PATH"] = os.pathsep.join(dict.fromkeys([*media_paths, *existing]))


def desktop_settings(data_dir: Path):
    from goodprice.config import Settings

    data_dir = data_dir.expanduser().resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    return Settings(
        _env_file=data_dir / ".env",
        data_root=data_dir,
        database_url=f"sqlite:///{(data_dir / 'goodprice.db').as_posix()}",
        runtime_mode="local",
        enable_novnc=False,
    )


class InstanceLock:
    """OS-held lock survives stale metadata and is shared across login sessions."""

    def __init__(self, data_dir: Path):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / "desktop.lock"
        self._file = None

    def acquire(self) -> bool:
        if self._file is not None:
            return True
        stream = self.path.open("a+b")
        stream.seek(0, os.SEEK_END)
        if not stream.tell():
            stream.write(b"\0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            stream.close()
            return False
        self._file = stream
        return True

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None


class WindowsJob:
    """Own a worker tree without affecting the user's default web browser."""

    def __init__(self):
        self.handle = None
        self.mutex = None
        if os.name != "nt":
            return
        from ctypes import wintypes

        class BasicLimits(ctypes.Structure):
            _fields_ = [
                ("process_time", ctypes.c_longlong),
                ("job_time", ctypes.c_longlong),
                ("flags", wintypes.DWORD),
                ("min_working_set", ctypes.c_size_t),
                ("max_working_set", ctypes.c_size_t),
                ("active_processes", wintypes.DWORD),
                ("affinity", ctypes.c_size_t),
                ("priority", wintypes.DWORD),
                ("scheduling", wintypes.DWORD),
            ]

        class IOCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in (
                "read_ops", "write_ops", "other_ops", "read_bytes", "write_bytes", "other_bytes")]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [
                ("basic", BasicLimits), ("io", IOCounters),
                ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t),
            ]

        self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        self._kernel.CreateJobObjectW.restype = wintypes.HANDLE
        self._kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        self._kernel.SetInformationJobObject.restype = wintypes.BOOL
        self._kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self._kernel.AssignProcessToJobObject.restype = wintypes.BOOL
        self._kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self._kernel.CloseHandle.restype = wintypes.BOOL
        self._kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        self._kernel.CreateMutexW.restype = wintypes.HANDLE
        self.handle = self._kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self._kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error
        self.mutex = self._kernel.CreateMutexW(None, False, APP_MUTEX)
        if not self.mutex:
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def assign(self, process: subprocess.Popen) -> None:
        if self.handle and not self._kernel.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self) -> None:
        if self.handle:
            self._kernel.CloseHandle(self.handle)
            self.handle = None
        if self.mutex:
            self._kernel.CloseHandle(self.mutex)
            self.mutex = None


def _request_json(url: str, timeout: float = 1):
    with urlopen(url, timeout=timeout) as response:
        return json.load(response)


def read_running_instance(data_dir: Path, timeout: float = 30):
    deadline = time.monotonic() + timeout
    while True:
        try:
            record = json.loads((data_dir / INSTANCE_FILE).read_text(encoding="utf-8"))
            url = record["url"]
            # An old file must never redirect a new launch to an unrelated server.
            if url.startswith("http://127.0.0.1:"):
                status = _request_json(url + "/_desktop/status", timeout=.5)
                if hmac.compare_digest(status["token"], record["token"]):
                    return record
        except (OSError, ValueError, KeyError, TypeError):
            pass
        if time.monotonic() >= deadline:
            return None
        time.sleep(.1)


def _send_message(stream, message) -> None:
    stream.write(json.dumps(message).encode("utf-8") + b"\n")
    stream.flush()


def _read_message(stream):
    line = stream.readline(16_384)
    if not line:
        raise EOFError("Desktop controller connection closed")
    return json.loads(line)


class AlreadyRunning(RuntimeError):
    def __init__(self, record):
        self.record = record
        super().__init__("此数据目录已有启动器正在运行，请等待启动完成后再次打开。")


class ServerProcess:
    def __init__(self, data_dir: Path, *, with_scheduler=True, verify_tools=False):
        self.data_dir = data_dir.expanduser().resolve()
        self.lock = InstanceLock(self.data_dir)
        self.with_scheduler = with_scheduler
        self.verify_tools = verify_tools
        self.process = None
        self.job = None
        self.url = None
        self.tools = {}
        self._connection = self._stream = self._log = None
        self._owns_lock = False
        self._lifecycle_lock = threading.RLock()
        self._closing = threading.Event()
        self.token = secrets.token_hex(24)

    def start(self, timeout=60):
        with self._lifecycle_lock:
            return self._start_exclusive(timeout)

    def _start_exclusive(self, timeout):
        if not self.lock.acquire():
            raise AlreadyRunning(read_running_instance(self.data_dir, timeout=timeout))
        self._owns_lock = True
        try:
            return self._start(timeout)
        except BaseException:
            self.stop()
            raise

    def _start(self, timeout):
        if self._closing.is_set():
            raise RuntimeError("启动已取消")
        deadline = time.monotonic() + timeout
        # Clear stale metadata while exclusively holding the lock.
        (self.data_dir / INSTANCE_FILE).unlink(missing_ok=True)
        logs = self.data_dir / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        self._log = (logs / "desktop.log").open("ab", buffering=0)
        self.job = WindowsJob()
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(.2)
            options = ["--server-worker", "--data-dir", str(self.data_dir),
                       "--ipc-port", str(listener.getsockname()[1]), "--ipc-token", self.token]
            if not self.with_scheduler:
                options.append("--without-scheduler")
            if self.verify_tools:
                options.append("--verify-tools")
            command = [sys.executable, *options] if getattr(sys, "frozen", False) else [
                sys.executable, "-m", "goodprice.desktop", *options]
            env = os.environ.copy()
            if not getattr(sys, "frozen", False):
                root = str(Path(__file__).resolve().parent.parent)
                env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
            self.process = subprocess.Popen(
                command, stdout=self._log, stderr=self._log, stdin=subprocess.DEVNULL,
                env=env, close_fds=True,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            self.job.assign(self.process)
            while True:
                self._check_startup(deadline)
                try:
                    self._connection, _ = listener.accept()
                    break
                except socket.timeout:
                    continue
        self._connection.settimeout(5)
        self._stream = self._connection.makefile("rwb")
        hello = self._await_message(deadline)
        if not hmac.compare_digest(hello.get("token", ""), self.token):
            raise RuntimeError("启动器连接验证失败")
        # Worker cannot create descendants before being assigned to our Job Object.
        _send_message(self._stream, {"action": "start"})
        ready = self._await_message(deadline)
        if "error" in ready:
            raise RuntimeError(ready["error"])
        self.url = f"http://127.0.0.1:{int(ready['port'])}"
        self.tools = ready.get("tools", {})
        self._connection.settimeout(None)
        while True:
            self._check_startup(deadline)
            try:
                status = _request_json(self.url + "/_desktop/status", timeout=.5)
                if hmac.compare_digest(status["token"], self.token):
                    break
            except (OSError, ValueError, KeyError):
                pass
            time.sleep(.05)
        record = {"pid": os.getpid(), "url": self.url, "token": self.token}
        temporary = self.data_dir / (INSTANCE_FILE + ".tmp")
        temporary.write_text(json.dumps(record), encoding="utf-8")
        temporary.replace(self.data_dir / INSTANCE_FILE)
        return self.url

    def _await_message(self, deadline):
        while True:
            self._check_startup(deadline)
            readable, _, _ = select.select([self._connection], [], [], .1)
            if readable:
                return _read_message(self._stream)

    def _check_startup(self, deadline):
        if self._closing.is_set():
            raise RuntimeError("启动已取消")
        if self.process.poll() is not None:
            raise RuntimeError("本地服务启动失败，请查看数据目录中的 logs/desktop.log")
        if time.monotonic() >= deadline:
            raise TimeoutError("本地服务启动超时，请查看数据目录中的日志")

    def stop(self, timeout=25):
        self._closing.set()
        with self._lifecycle_lock:
            self._stop_exclusive(timeout)

    def _stop_exclusive(self, timeout):
        if self._stream:
            try:
                _send_message(self._stream, {"action": "stop"})
            except (OSError, ValueError):
                pass
        if self.process and self.process.poll() is None:
            try:
                self.process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                if self.job:
                    self.job.close()
                if self.process.poll() is None:
                    self.process.kill()
                self.process.wait(timeout=5)
        if self.job:
            self.job.close()
        for resource in (self._stream, self._connection, self._log):
            if resource:
                resource.close()
        self._stream = self._connection = self._log = None
        if self._owns_lock:
            (self.data_dir / INSTANCE_FILE).unlink(missing_ok=True)
            self.lock.close()
            self._owns_lock = False


def _verify_tools(data_dir: Path):
    from playwright.sync_api import sync_playwright

    from goodprice.crawler.login import LoginSession
    from goodprice.media.frames import extract_frames

    tools = {name: shutil.which(name) for name in ("ffmpeg", "ffprobe")}
    media_available = all(tools.values())
    with sync_playwright() as playwright:
        for headless in (True, False):
            with playwright.chromium.launch(channel="chromium", headless=headless) as browser:
                page = browser.new_page()
                page.set_content("<title>SecondEye bundle check</title>")
                if page.title() != "SecondEye bundle check":
                    raise RuntimeError("Chromium 页面验收失败")
        login = LoginSession(None, profile_dir=data_dir / "smoke-login-profile")
        with login._launch_interactive_context(playwright, headless=True) as context:
            page = context.new_page()
            page.set_content("<title>SecondEye verification browser check</title>")
            if page.title() != "SecondEye verification browser check":
                raise RuntimeError("人工验证浏览器页面验收失败")
    result = {"chromium_headless": True, "chromium_headed": True,
              "verification_browser": login.browser_name,
              "ffmpeg": media_available, "ffprobe": media_available}
    if not media_available:
        return result
    for binary in tools.values():
        subprocess.run([binary, "-version"], check=True, timeout=15,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    fixture = data_dir / "smoke-video.mp4"
    subprocess.run(
        [tools["ffmpeg"], "-v", "error", "-y", "-f", "lavfi", "-i",
         "testsrc2=size=160x120:rate=4", "-t", "1", "-c:v", "mpeg4", str(fixture)],
        check=True, timeout=20, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    frames = extract_frames(fixture, 2, data_dir / "smoke-frames", 20, 1)
    if not frames:
        raise RuntimeError("FFmpeg 抽帧验收失败")
    return result


def _server_worker(args):
    import uvicorn

    from goodprice.main import build_app

    with socket.create_connection(("127.0.0.1", args.ipc_port), timeout=30) as connection:
        connection.settimeout(None)
        with connection.makefile("rwb") as stream:
            _send_message(stream, {"token": args.ipc_token})
            if _read_message(stream) != {"action": "start"}:
                return 1
            try:
                settings = desktop_settings(args.data_dir)
                tools = _verify_tools(settings.data_root) if args.verify_tools else {}
                app = build_app(settings, with_scheduler=not args.without_scheduler)

                @app.get("/_desktop/status", include_in_schema=False)
                def desktop_status():
                    return {"token": args.ipc_token}

                config = uvicorn.Config(app, host="127.0.0.1", port=0, workers=1,
                                        loop="asyncio", http="h11", ws="none", log_config=None,
                                        access_log=False, timeout_graceful_shutdown=15)
                server = uvicorn.Server(config)
                with socket.socket() as service_socket:
                    service_socket.bind(("127.0.0.1", 0))
                    service_socket.listen(128)
                    _send_message(stream, {"port": service_socket.getsockname()[1], "tools": tools})

                    def watch_controller():
                        try:
                            _read_message(stream)
                        except (OSError, ValueError, EOFError):
                            pass
                        server.should_exit = True

                    threading.Thread(target=watch_controller, daemon=True,
                                     name="desktop-shutdown").start()
                    server.run(sockets=[service_socket])
                return 0
            except Exception as exc:
                logging.getLogger(__name__).exception("Desktop worker failed")
                try:
                    _send_message(stream, {"error": str(exc)})
                except OSError:
                    pass
                return 1


def smoke_test(data_dir: Path) -> int:
    """Exercise the frozen runtime without opening the control window or live accounts."""
    import sqlite3

    data_dir.mkdir(parents=True, exist_ok=True)
    result = {"ok": False}
    try:
        with tempfile.TemporaryDirectory(prefix="smoke 用户 ", dir=data_dir) as temporary:
            isolated = Path(temporary)
            server = ServerProcess(isolated, with_scheduler=False, verify_tools=True)
            try:
                url = server.start(timeout=120)
                for path in ("/healthz", "/", "/tasks", "/listings", "/settings", "/static/htmx.min.js",
                             "/static/app.css", "/static/workspace.css", "/static/tasks.css", "/static/guide.css"):
                    with urlopen(url + path, timeout=10) as response:
                        if response.status != 200 or not response.read():
                            raise RuntimeError(f"HTTP 验收失败 {path}")
                capabilities = _request_json(url + "/api/media/capabilities")
                if capabilities["ffmpeg_available"] != server.tools["ffmpeg"]:
                    raise RuntimeError("FFmpeg 验收结果与应用能力检测不一致")
                result["ffmpeg_available"] = capabilities["ffmpeg_available"]
                with urlopen(Request(url + "/settings", data=b"default_crawl_interval_minutes=7"), timeout=10):
                    pass
                try:
                    ServerProcess(isolated, with_scheduler=False).start(timeout=5)
                except AlreadyRunning as duplicate:
                    if not duplicate.record or duplicate.record["url"] != url:
                        raise RuntimeError("重复启动未找到现有实例") from None
                else:
                    raise RuntimeError("重复启动创建了第二个服务")
                result.update(server.tools)
            finally:
                server.stop()
            restarted = ServerProcess(isolated, with_scheduler=False)
            try:
                restarted.start(timeout=60)
                with closing(sqlite3.connect(isolated / "goodprice.db")) as database:
                    row = database.execute("SELECT value FROM app_settings WHERE key = ?",
                                           ("default_crawl_interval_minutes",)).fetchone()
                if row != ("7",):
                    raise RuntimeError("重启后设置未保留")
            finally:
                restarted.stop()
            result.update(ok=True, http=True, static_assets=True, persistence=True,
                          single_instance=True, shutdown=True)
    except Exception:
        result["ok"] = False
        result["error"] = traceback.format_exc()
    (data_dir / "smoke-result.json").write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    return 0 if result["ok"] else 1


def _control_window(args):
    import tkinter as tk
    from tkinter import messagebox, ttk

    from goodprice.crawler.constants import CHROME_DOWNLOAD_URL

    server = ServerProcess(args.data_dir)
    updates = queue.Queue()
    window = tk.Tk()
    window.title("SecondEye 闲鱼盯价助手")
    window.minsize(430, 220)
    window.resizable(False, False)
    frame = ttk.Frame(window, padding=22)
    frame.pack(fill="both", expand=True)
    status = tk.StringVar(value="正在启动本地服务…")
    ttk.Label(frame, text="SecondEye", font=("Segoe UI", 18, "bold")).pack(anchor="w")
    ttk.Label(frame, textvariable=status, wraplength=380).pack(anchor="w", pady=(10, 16))
    actions = ttk.Frame(frame)
    actions.pack(fill="x")
    open_button = ttk.Button(actions, text="打开管理界面", state="disabled",
                             command=lambda: webbrowser.open(server.url))
    open_button.pack(side="left")

    def open_logs():
        logs = server.data_dir / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        os.startfile(logs)

    ttk.Button(actions, text="打开日志目录", command=open_logs).pack(side="left", padx=8)
    closing = False

    def close_window():
        nonlocal closing
        if closing:
            return
        closing = True
        status.set("正在关闭任务与浏览器…")
        open_button.configure(state="disabled")

        def stop():
            server.stop()
            updates.put(("stopped", None))

        threading.Thread(target=stop, daemon=True, name="desktop-stop").start()

    ttk.Button(actions, text="退出", command=close_window).pack(side="right")
    browser_help = ttk.Frame(frame)
    browser_help.pack(fill="x", pady=(14, 0))
    ttk.Label(browser_help, text="推荐搭配 Google Chrome 使用").pack(side="left")
    ttk.Button(browser_help, text="Chrome 官方下载",
               command=lambda: webbrowser.open(CHROME_DOWNLOAD_URL)).pack(side="left", padx=(8, 0))
    window.protocol("WM_DELETE_WINDOW", close_window)

    def start():
        try:
            updates.put(("ready", server.start()))
        except AlreadyRunning as exc:
            updates.put(("duplicate", exc))
        except Exception as exc:
            updates.put(("error", exc))

    def poll():
        try:
            event, value = updates.get_nowait()
        except queue.Empty:
            if server.process and server.url and server.process.poll() is not None and not closing:
                status.set("本地服务已停止，请退出后重新启动。")
                open_button.configure(state="disabled")
            window.after(100, poll)
            return
        if event == "stopped":
            window.destroy()
            return
        if event == "duplicate":
            if value.record:
                if not args.no_browser:
                    webbrowser.open(value.record["url"])
            else:
                messagebox.showinfo("SecondEye", str(value), parent=window)
            window.destroy()
            return
        if event == "ready":
            status.set(f"本地服务运行中 {value}")
            if not closing:
                open_button.configure(state="normal")
                if not args.no_browser:
                    webbrowser.open(value)
        elif event == "error" and not closing:
            status.set("启动失败，可打开日志目录查看详情。")
            messagebox.showerror("SecondEye 启动失败", str(value), parent=window)
        window.after(100, poll)

    threading.Thread(target=start, daemon=True, name="desktop-start").start()
    window.after(100, poll)
    try:
        window.mainloop()
    finally:
        server.stop()
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="SecondEye Windows desktop launcher")
    parser.add_argument("--data-dir", type=Path, default=default_data_dir())
    parser.add_argument("--no-browser", action="store_true", help="Keep the control window without opening the default browser")
    parser.add_argument("--smoke-test", action="store_true", help="Validate the runtime and write smoke-result.json")
    parser.add_argument("--server-worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--ipc-port", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--ipc-token", help=argparse.SUPPRESS)
    parser.add_argument("--without-scheduler", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--verify-tools", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    configure_bundle_environment(args.data_dir.expanduser().resolve())
    if args.server_worker:
        if not args.ipc_port or not args.ipc_token:
            parser.error("server-worker requires its controller connection")
        return _server_worker(args)
    if args.smoke_test:
        return smoke_test(args.data_dir.expanduser().resolve())
    return _control_window(args)


if __name__ == "__main__":
    raise SystemExit(main())
