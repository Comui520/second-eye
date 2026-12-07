import threading
import time

from fastapi.testclient import TestClient

from goodprice.main import build_app
from goodprice.media import tools
from goodprice.services.settings_service import SettingsService


def wait_for(service, phase):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if service.status()["phase"] == phase:
            return
        time.sleep(.01)
    assert service.status()["phase"] == phase


def test_app_exposes_media_tool_status_without_starting_a_download(base_settings, session_factory):
    app = build_app(base_settings, session_factory, with_scheduler=False)
    response = TestClient(app).get("/api/media/tools")
    assert response.status_code == 200
    assert response.json()["phase"] == "idle"


def test_media_capability_does_not_claim_ready_for_failed_tools(base_settings, session_factory, monkeypatch):
    app = build_app(base_settings, session_factory, with_scheduler=False)
    monkeypatch.setattr("goodprice.web.media_routes.shutil.which", lambda name: "broken-tool")
    app.state.media_tools._update(phase="error", message="视频工具无法运行")
    client = TestClient(app)
    assert client.get("/api/media/capabilities").json()["ffmpeg_available"] is False
    assert "视频工具无法运行" in client.get("/settings/media-tools/status").text


def test_downloading_tools_show_progress_and_defer_retry_button(base_settings, session_factory):
    app = build_app(base_settings, session_factory, with_scheduler=False)
    app.state.media_tools._update(phase="downloading", message="正在下载", downloaded_bytes=1024, total_bytes=2048)
    response = TestClient(app).get("/settings/media-tools/status")
    assert response.status_code == 200
    assert '<progress ' in response.text
    assert 'hx-trigger="every 2s"' in response.text
    assert 'action="/settings/media-tools/install"' not in response.text


def test_failed_background_download_can_be_retried_without_duplicates(base_settings, session_factory, monkeypatch):
    from goodprice.services.media_tools_service import MediaToolsService

    settings = SettingsService(session_factory, base_settings)
    calls, ready = [], [False]
    held, release = threading.Event(), threading.Event()

    def install(destination, cache, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise tools.MediaToolsError("下载失败")
        held.set()
        assert release.wait(3)
        kwargs["progress"](phase="downloading", downloaded_bytes=10, total_bytes=20)
        ready[0] = True
        return destination / "bin"

    monkeypatch.setattr("goodprice.services.media_tools_service.activate_tools", lambda root: ready[0])
    service = MediaToolsService(settings, installer=install, validator=lambda path: None)
    try:
        service.start(force=True)
        wait_for(service, "error")
        service.start(force=True)
        assert held.wait(2)
        assert service.start(force=True) is False
        release.set()
        wait_for(service, "ready")
        assert len(calls) == 2
    finally:
        release.set()
        service.stop()


def test_explicitly_disabled_auto_download_never_opens_network(base_settings, session_factory, monkeypatch):
    from goodprice.services.media_tools_service import MediaToolsService

    settings = SettingsService(session_factory, base_settings)
    settings.set_many({"media_tools_auto_download": "0"})
    monkeypatch.setattr("goodprice.services.media_tools_service.activate_tools", lambda root: False)

    def deny(*args, **kwargs):
        raise AssertionError("disabled installer called")

    service = MediaToolsService(settings, installer=deny)
    try:
        service.start()
        wait_for(service, "disabled")
    finally:
        service.stop()


def test_corrupt_managed_tools_are_repaired_even_if_names_are_on_path(base_settings, session_factory, monkeypatch):
    from goodprice.services.media_tools_service import MediaToolsService

    destination = base_settings.data_root / "media-tools"
    (destination / "bin").mkdir(parents=True)
    (destination / "installed.json").write_text('{"artifacts":[],"files":{},"version":"old"}')
    calls = []
    monkeypatch.setattr("goodprice.services.media_tools_service.activate_tools", lambda root: True)

    def install(*args, **kwargs):
        calls.append(1)
        return destination / "bin"

    def validate(directory):
        if directory is None:
            raise tools.MediaToolsError("现有工具无法运行")

    settings = SettingsService(session_factory, base_settings)
    service = MediaToolsService(settings, installer=install, validator=validate)
    try:
        service.start(force=True)
        wait_for(service, "ready")
        assert calls == [1]
    finally:
        service.stop()


def test_valid_bundled_or_system_fallback_works_without_repair_download(base_settings, session_factory, monkeypatch):
    from goodprice.services.media_tools_service import MediaToolsService

    destination = base_settings.data_root / "media-tools"
    destination.mkdir(parents=True)
    (destination / "installed.json").write_text('{"artifacts":[],"files":{},"version":"old"}')
    # activate_tools has removed the invalid managed path and found a working fallback.
    monkeypatch.setattr("goodprice.services.media_tools_service.activate_tools", lambda root: True)

    def deny(*args, **kwargs):
        raise AssertionError("working fallback must not require a download")

    service = MediaToolsService(SettingsService(session_factory, base_settings), installer=deny,
        validator=lambda path: None)
    try:
        service.start()
        wait_for(service, "ready")
    finally:
        service.stop()


def test_enabling_auto_download_starts_preparation_without_restart(base_settings, session_factory, monkeypatch):
    from goodprice.services.media_tools_service import MediaToolsService

    app = build_app(base_settings, session_factory, with_scheduler=False)
    monkeypatch.setattr("goodprice.services.media_tools_service.activate_tools", lambda root: False)

    def install(destination, cache, **kwargs):
        return destination / "bin"

    service = MediaToolsService(app.state.settings_service, installer=install, validator=lambda path: None)
    app.state.media_tools = service
    try:
        response = TestClient(app).post("/settings/media", data={"media_form": "1", "media_tools_auto_download": "1"}, follow_redirects=False)
        assert response.status_code == 303
        wait_for(service, "ready")
    finally:
        service.stop()
