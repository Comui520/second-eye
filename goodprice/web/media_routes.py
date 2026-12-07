import hashlib
import shutil

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import ValidationError

from goodprice.config import Settings
from goodprice.media.budget import MediaBudget
from goodprice.models import Listing, MediaAsset
from goodprice.web.settings_sections import (
    checked,
    render_section_error,
    saved_settings,
    settings_error_message,
)

router = APIRouter()
MEDIA_FIELDS = {name for name in Settings.model_fields if name.startswith("media_")} | {"video_analysis_enabled"}
MEDIA_LABELS = dict(zip([
    "media_image_count", "media_video_count", "media_frames_per_video", "media_image_quota",
    "media_frame_quota", "media_total_limit", "media_model_limit", "media_video_max_mib",
    "media_video_max_seconds", "media_cache_mib", "media_retention_days", "media_download_timeout",
    "media_decode_timeout", "media_request_max_mib", "media_ffmpeg_threads"], [
    "每商品原图保留数（1–32）", "每商品视频数（1–3）", "每视频采样帧数（1–24）",
    "每请求原图配额（0–16）", "每请求帧配额（0–16）", "每请求总输入上限（1–16）",
    "已确认模型上限（未知为8，最高16）", "视频大小上限（10–200 MiB）",
    "视频时长上限（15–300秒）", "缓存容量（256–10240 MiB）", "保留天数（1–30）",
    "下载超时（10–120秒）", "解码超时（10–120秒）", "请求体上限（1–32 MiB）",
    "每进程解码线程（1–4）"], strict=True))


def media_budget(settings):
    return MediaBudget(settings.data_root / "media-cache", settings.media_cache_mib * 1024**2,
                       settings.media_retention_days * 86400)


def capabilities(settings, tools_service=None):
    status = tools_service.status() if tools_service else {"phase": "idle", "message": "", "downloaded_bytes": 0, "total_bytes": 0}
    available = bool(shutil.which("ffmpeg") and shutil.which("ffprobe")) and status["phase"] in {"idle", "ready"}
    return {"ffmpeg_available": available,
            "video_enabled": settings.video_analysis_enabled,
            "total_limit": settings.media_total_limit, "model_limit": settings.media_model_limit,
            "image_quota": settings.media_image_quota, "frame_quota": settings.media_frame_quota,
            "request_max_mib": settings.media_request_max_mib,
            "tools": status}


@router.get("/api/media/capabilities")
def media_capabilities(request: Request):
    return capabilities(request.app.state.settings_service.get(), request.app.state.media_tools)


@router.get("/api/media/tools")
def media_tool_status(request: Request):
    return request.app.state.media_tools.status()


@router.get("/settings/media-tools/status")
def media_tool_status_fragment(request: Request):
    from goodprice.web.routes import templates

    settings = request.app.state.settings_service.get()
    return templates.TemplateResponse(request, "media_tools_status.html",
        {"media_capabilities": capabilities(settings, request.app.state.media_tools)})


@router.post("/settings/media-tools/install")
def install_media_tools(request: Request):
    request.app.state.media_tools.start(force=True)
    if request.headers.get("HX-Request") == "true":
        return media_tool_status_fragment(request)
    return saved_settings("media", "请查看视频工具的当前状态")


class PinnedFileResponse(FileResponse):
    def __init__(self, path, pin):
        super().__init__(path, media_type="image/jpeg", headers={"X-Content-Type-Options": "nosniff"})
        self.pin = pin

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.pin.__exit__(None, None, None)


def _pinned_response(budget, path):
    with budget.state.lock:
        path = budget.preview_path(path)
        if not path.is_file():
            raise ValueError()
        pin = budget.pin([path])
        pin.__enter__()
    return PinnedFileResponse(path, pin)


@router.get("/media/{asset_id}")
def media_file(asset_id: int, request: Request):
    settings = request.app.state.settings_service.get()
    budget = media_budget(settings)
    with request.app.state.session_factory() as session:
        asset = session.get(MediaAsset, asset_id)
        if asset is None or asset.kind not in {"image", "frame"} or asset.status == "superseded":
            raise HTTPException(404, "证据文件不可用或已清理")
        if asset.relative_path:
            try:
                with budget.state.lock:
                    path = budget.preview_path(budget.root / asset.relative_path)
                    if path.is_file():
                        return _pinned_response(budget, path)
                    # Eviction removes cache files without clearing database
                    # references. A missing safe image can be fetched below.
            except ValueError:
                raise HTTPException(404, "证据文件不可用或已清理") from None
    # Viewing an image does not require vision to be enabled or configured.
    # Source requests use the SAME pinned public downloader and disk budget.
    if asset.kind == "image" and asset.source_url and asset.status != "unsupported":
        from goodprice.media.processing import MediaProcessor
        from goodprice.media.types import MediaCandidate

        guard = getattr(request.app.state, "resource_guard", None)
        if guard:
            settings = guard.media_settings(settings)
        processor = MediaProcessor(budget)
        with processor.session([MediaCandidate(asset.key, "image", asset.source_url, asset.offer_key)], settings) as (evidence, _):
            if evidence:
                image = evidence[0]
                response = _pinned_response(budget, image.local_path)
                with request.app.state.session_factory() as session:
                    row = session.get(MediaAsset, asset_id)
                    if row:
                        row.relative_path = image.local_path.relative_to(budget.root).as_posix()
                        row.content_hash = image.content_hash
                        row.status = "ready"
                        session.commit()
                return response
    raise HTTPException(404, "证据文件不可用或已清理")


@router.get("/media/legacy-listing/{listing_id}/image/{index}")
def legacy_listing_image(listing_id: int, index: int, request: Request):
    # An internal listing/index reference migrates a legacy image lazily on view;
    # neither pages nor APIs publish expiring source URLs or take caller URLs.
    with request.app.state.session_factory() as session:
        listing = session.get(Listing, listing_id)
        if listing is None or not 0 <= index < min(32, len(listing.image_urls or [])):
            raise HTTPException(404, "图片不存在")
        source = listing.image_urls[index]
        key = "legacy:" + hashlib.sha256(source.encode()).hexdigest()[:32]
        row = session.query(MediaAsset).filter(MediaAsset.listing_id == listing_id,
            MediaAsset.source_url == source, MediaAsset.kind == "image",
            MediaAsset.status != "superseded").order_by(MediaAsset.id.desc()).first()
        if row is None:
            row = session.query(MediaAsset).filter_by(listing_id=listing_id, key=key).first()
            if row:
                row.status, row.relative_path, row.content_hash = "pending", None, None
                session.commit()
        if row is None:
            row = MediaAsset(listing_id=listing_id, key=key, kind="image", source_url=source,
                             source_locator=f"legacy-image:{index}")
            session.add(row)
            session.commit()
        asset_id = row.id
    return media_file(asset_id, request)


@router.post("/settings/media")
async def save_media(request: Request):
    form = await request.form()
    values = {k: str(v) for k, v in form.items() if k in MEDIA_FIELDS}
    if "media_form" in form:
        values["video_analysis_enabled"] = checked(form.get("video_analysis_enabled"))
        values["media_tools_auto_download"] = checked(form.get("media_tools_auto_download"))

    def invalid(message):
        if "text/html" in request.headers.get("accept", ""):
            return render_section_error(request, "media", message, form, values)
        raise HTTPException(422, message)

    if set(form) - MEDIA_FIELDS - {"confirm_cost", "media_form"}:
        return invalid("表单包含媒体分类之外的字段。请刷新设置页后重试。")
    service = request.app.state.settings_service
    before = service.get()
    try:
        proposed = Settings(_env_file=None, **(before.model_dump() | values))
    except ValidationError as exc:
        return invalid(settings_error_message(exc))
    increases = any(getattr(proposed, k) > getattr(before, k) for k in MEDIA_FIELDS
                    if k not in {"media_retention_days", "media_tools_auto_download"})
    if increases and form.get("confirm_cost") != "1":
        return invalid("启用视频或提高媒体用量前，请确认费用、延迟、内存和存储开销，然后再次保存。")
    try:
        service.set_many({name: str(value) for name, value in values.items()})
    except ValidationError as exc:
        return invalid(settings_error_message(exc))
    if proposed.media_tools_auto_download and not before.media_tools_auto_download:
        request.app.state.media_tools.start()
    elif before.media_tools_auto_download and not proposed.media_tools_auto_download:
        request.app.state.media_tools.stop()
    return saved_settings("media", "媒体设置已保存")


def public_assets(request, listing_id):
    from goodprice.media.processing import MediaProcessor
    from goodprice.services.media_service import MediaService

    return MediaService(request.app.state.session_factory,
        MediaProcessor(media_budget(request.app.state.settings_service.get()))).public_assets(listing_id)
