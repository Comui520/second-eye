"""Non-blocking media tool acquisition with bounded, user-visible retry state."""
import threading

from goodprice.media.tools import (
    MediaToolsError,
    activate_tools,
    install_tools,
    validate_tools,
)


class MediaToolsService:
    def __init__(self, settings_service, installer=None, validator=None):
        self.settings = settings_service
        self.installer = installer or install_tools
        self.validator = validator or validate_tools
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._thread = None
        self._state = {"phase": "idle", "message": "视频工具尚未检查", "downloaded_bytes": 0, "total_bytes": 0}

    def status(self):
        with self._lock:
            return dict(self._state)

    def _update(self, **values):
        with self._lock:
            self._state = {**self._state, **values}

    def start(self, force=False):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return False
            self._cancel.clear()
            self._state = {"phase": "checking", "message": "正在检查视频工具", "downloaded_bytes": 0, "total_bytes": 0}
            self._thread = threading.Thread(target=self._run, args=(force,), daemon=True, name="media-tools-setup")
            self._thread.start()
        return True

    def _run(self, force):
        try:
            settings = self.settings.get()
            available = activate_tools(settings.data_root)
            if available:
                try:
                    self.validator(None)
                except MediaToolsError:
                    available = False
                else:
                    self._update(phase="ready", message="FFmpeg 与 ffprobe 已就绪")
                    return
            if settings.runtime_mode.lower() in {"docker", "container"}:
                self._update(phase="error", message="镜像中的视频工具不可用，请重新构建包含 FFmpeg 的镜像")
                return
            if not settings.media_tools_auto_download and not force:
                self._update(phase="disabled", message="自动下载已关闭，可手动准备视频工具")
                return
            self._update(phase="downloading", message="正在准备 FFmpeg 与 ffprobe，首次下载可能需要几分钟")
            directory = self.installer(settings.data_root / "media-tools", settings.data_root / "media-downloads",
                proxy=settings.proxy, progress=self._update, cancel=self._cancel, validator=self.validator)
            if self._cancel.is_set():
                self._update(phase="cancelled", message="工具准备已取消，可以重试")
                return
            self.validator(directory)
            activate_tools(settings.data_root)
            self._update(phase="ready", message="FFmpeg 与 ffprobe 已就绪，后续执行可使用视频抽帧")
        except MediaToolsError as exc:
            self._update(phase="error", message=str(exc))
        except Exception:
            self._update(phase="error", message="视频工具准备失败，请检查网络、代理和目录权限后重试")

    def stop(self):
        self._cancel.set()
        if self._thread:
            self._thread.join(timeout=2)
