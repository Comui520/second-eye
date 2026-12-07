import json
import os
import subprocess
import sys
import threading
import time
from urllib.request import Request, urlopen

import pytest

from goodprice import desktop


def test_desktop_settings_keep_database_and_environment_in_selected_data_directory(tmp_path, monkeypatch):
    data = tmp_path / "用户 数据"
    data.mkdir()
    (data / ".env").write_text("APP_NAME=desktop-test\n", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / ".env").write_text("APP_NAME=wrong-directory\n", encoding="utf-8")
    monkeypatch.chdir(elsewhere)
    settings = desktop.desktop_settings(data)
    assert settings.app_name == "desktop-test"
    assert settings.data_root == data.resolve()
    assert settings.database_url == f"sqlite:///{data.resolve().as_posix()}/goodprice.db"
    assert settings.runtime_mode == "local"
    assert not settings.enable_novnc


def test_default_data_directory_uses_current_users_local_appdata(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "本机用户"))
    assert desktop.default_data_dir() == tmp_path / "本机用户" / "SecondEye"


def test_frozen_environment_points_to_packaged_browser_and_media_tools(tmp_path, monkeypatch):
    (tmp_path / "media-tools" / "bin").mkdir(parents=True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setenv("PATH", "existing-path")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "")
    monkeypatch.setenv("SECOND_EYE_BUNDLED_BROWSER", "")
    desktop.configure_bundle_environment()
    assert os.environ["PLAYWRIGHT_BROWSERS_PATH"] == str(tmp_path / "browser")
    assert os.environ["SECOND_EYE_BUNDLED_BROWSER"] == "1"
    assert os.environ["PATH"].split(os.pathsep) == [str(tmp_path / "media-tools" / "bin"), "existing-path"]


def test_user_installed_media_tools_are_found_without_changing_system_path(tmp_path, monkeypatch):
    media = tmp_path / "media-tools" / "bin"
    media.mkdir(parents=True)
    monkeypatch.setenv("PATH", "existing-path")
    desktop.configure_bundle_environment(tmp_path)
    desktop.configure_bundle_environment(tmp_path)
    assert os.environ["PATH"].split(os.pathsep) == [str(media), "existing-path"]


@pytest.mark.skipif(os.name != "nt", reason="Headed Chromium requires a Windows desktop")
def test_runtime_tool_check_supports_image_only_package_without_ffmpeg(tmp_path, monkeypatch):
    from goodprice.crawler.login import LoginSession

    monkeypatch.setattr(desktop.shutil, "which", lambda tool: None)
    monkeypatch.setattr(LoginSession, "_system_chrome_available", staticmethod(lambda: False))
    result = desktop._verify_tools(tmp_path)
    assert result == {"chromium_headless": True, "chromium_headed": True,
                      "verification_browser": "Chromium",
                      "ffmpeg": False, "ffprobe": False}


@pytest.mark.skipif(os.name != "nt", reason="Windows console flags")
def test_decoder_subprocess_does_not_open_a_console_window(tmp_path, monkeypatch):
    from goodprice.media import frames

    path = tmp_path / "video.mp4"
    path.write_bytes(b"fixture")
    monkeypatch.setattr(frames.shutil, "which", lambda tool: tool)
    calls = []

    def run(command, **options):
        calls.append(options)
        return subprocess.CompletedProcess(command, 0, json.dumps({
            "streams": [{"width": 160, "height": 120}], "format": {"duration": "1"}}))

    monkeypatch.setattr(frames.subprocess, "run", run)
    assert frames.probe_video(path, 10).duration_seconds == 1
    assert calls[0]["creationflags"] == 0x08000000


def test_instance_lock_is_exclusive_and_released_for_next_launch(tmp_path):
    first = desktop.InstanceLock(tmp_path)
    second = desktop.InstanceLock(tmp_path)
    try:
        assert first.acquire()
        assert not second.acquire()
        first.close()
        assert second.acquire()
    finally:
        first.close()
        second.close()


def test_desktop_server_starts_on_loopback_and_preserves_settings_across_restart(tmp_path):
    data = tmp_path / "用户 数据"
    server = desktop.ServerProcess(data, with_scheduler=False)
    try:
        url = server.start(timeout=45)
        assert url.startswith("http://127.0.0.1:")
        with urlopen(url + "/healthz", timeout=5) as response:
            assert json.load(response) == {"status": "ok"}
        with urlopen(url + "/static/htmx.min.js", timeout=5) as response:
            assert response.status == 200
            assert len(response.read()) > 1000
        body = b"default_crawl_interval_minutes=7"
        with urlopen(Request(url + "/settings", data=body), timeout=10) as response:
            assert response.status == 200
        metadata = desktop.read_running_instance(data, timeout=2)
        assert metadata["url"] == url
        assert metadata["pid"] == os.getpid()
        worker_pid = server.process.pid
    finally:
        server.stop()
    assert server.process.poll() is not None
    assert not desktop.read_running_instance(data, timeout=0)
    assert (data / "goodprice.db").is_file()
    restarted = desktop.ServerProcess(data, with_scheduler=False)
    try:
        restarted.start(timeout=45)
        from goodprice.db import make_session_factory
        from goodprice.services.settings_service import SettingsService
        settings = desktop.desktop_settings(data)
        factory = make_session_factory(settings.database_url)
        assert SettingsService(factory, base=settings).get().default_crawl_interval_minutes == 7
        factory.kw["bind"].dispose()
        assert restarted.process.pid != worker_pid
    finally:
        restarted.stop()


def test_dead_instance_metadata_does_not_open_unrelated_local_service(tmp_path):
    (tmp_path / "desktop-instance.json").write_text(
        json.dumps({"pid": os.getpid(), "url": "http://127.0.0.1:1", "token": "expired"}),
        encoding="utf-8",
    )
    assert not desktop.read_running_instance(tmp_path, timeout=0)


def test_close_during_startup_cancels_worker_before_releasing_ownership(tmp_path, monkeypatch):
    server = desktop.ServerProcess(tmp_path, with_scheduler=False)
    entered = threading.Event()
    resume = threading.Event()
    original_start = server._start
    errors = []

    def paused_start(timeout):
        entered.set()
        assert resume.wait(10)
        return original_start(timeout)

    def launch():
        try:
            server.start(timeout=15)
        except RuntimeError as exc:
            errors.append(exc)

    monkeypatch.setattr(server, "_start", paused_start)
    launching = threading.Thread(target=launch)
    stopping = threading.Thread(target=server.stop)
    launching.start()
    try:
        assert entered.wait(5)
        stopping.start()
        # close() must publish cancellation before waiting for startup ownership.
        time.sleep(.1)
        resume.set()
        launching.join(timeout=20)
        stopping.join(timeout=10)
        assert not launching.is_alive()
        assert not stopping.is_alive()
        assert errors
        assert server.process is None or server.process.poll() is not None
    finally:
        resume.set()
        launching.join(timeout=20)
        if stopping.ident:
            stopping.join(timeout=10)
        server.stop()


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Objects")
def test_windows_job_close_terminates_owned_descendant(tmp_path):
    ready = tmp_path / "ready.txt"
    child_pid_file = tmp_path / "child.txt"
    program = (
        "import pathlib, subprocess, sys, time; "
        "ready=pathlib.Path(sys.argv[1]); "
        "\nwhile not ready.exists(): time.sleep(.02)\n"
        "child=subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)']); "
        "pathlib.Path(sys.argv[2]).write_text(str(child.pid)); time.sleep(120)"
    )
    process = subprocess.Popen([sys.executable, "-c", program, str(ready), str(child_pid_file)])
    job = desktop.WindowsJob()
    try:
        job.assign(process)
        ready.touch()
        deadline = time.monotonic() + 10
        while not child_pid_file.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        assert child_pid_file.exists()
        child_pid = int(child_pid_file.read_text())
        job.close()
        process.wait(timeout=10)
        import psutil
        deadline = time.monotonic() + 5
        while psutil.pid_exists(child_pid) and time.monotonic() < deadline:
            time.sleep(.02)
        assert not psutil.pid_exists(child_pid)
    finally:
        job.close()
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
