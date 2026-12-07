import logging
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qsl, urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import and_, case, func, select, text

from goodprice.constants import SCORE_MAX
from goodprice.offers.pricing import format_yuan
from goodprice.web.list_context import ListContext, safe_return_to
from goodprice.web.media_routes import MEDIA_LABELS, capabilities, public_assets

logger = logging.getLogger(__name__)

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def publication_time(value):
    from datetime import datetime, timedelta, timezone

    if value is None:
        return "发布时间未知"
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone(timedelta(hours=8))).strftime("%m-%d %H:%M")


templates.env.filters["publication_time"] = publication_time
templates.env.filters["money"] = format_yuan

PAGE_SIZE = 100
GUIDE_DISMISSED = "$ui:first-search-guide-dismissed"
VERIFICATION_STAGES = {"search": "搜索商品", "detail": "读取商品详情", "seller": "读取卖家信息"}


def _apply_listing_filters(query, *, task_id, show, sort, price_state="all", published_within=None, budget="within"):
    """列表页 / 加载更多 / API 共用的过滤与排序，避免三处 if/elif 语义分叉。

    show 的取值由模板下拉决定；未知值（含 "all"）不追加过滤条件。
    """
    from datetime import datetime, timedelta, timezone

    from goodprice.models import Listing, ListingOffer, OfferEvaluationRecord, WatchTask

    if task_id:
        query = query.filter(Listing.task_id == task_id)
    if show == "active":
        query = query.filter(Listing.status == "active", Listing.blocked.is_(False))
    elif show == "gone":
        query = query.filter(Listing.status == "gone")
    elif show == "blocked":
        query = query.filter(Listing.blocked.is_(True))
    elif show == "unseen":
        query = query.filter(Listing.status == "unseen")
    if published_within is not None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        query = query.filter(Listing.published_at >= now-timedelta(minutes=published_within),
                             Listing.published_at <= now+timedelta(seconds=5))
    version = select(WatchTask.version).where(WatchTask.id == Listing.task_id).correlate(Listing).scalar_subquery()
    fresh_offer = (ListingOffer.listing_id == Listing.id,
        ListingOffer.seen_in_latest_detail.is_(True), ListingOffer.effective_price_state == "exact",
        ListingOffer.price_valid_until > datetime.now(timezone.utc), ListingOffer.price_task_version == version)
    if price_state in {"exact", "pending"}:
        exact = select(ListingOffer.id).where(*fresh_offer).correlate(Listing).exists()
        query = query.filter(exact if price_state == "exact" else ~exact)
    def task_value(field):
        return select(field).where(WatchTask.id == Listing.task_id).correlate(Listing).scalar_subquery()
    latest_match = select(OfferEvaluationRecord.payload["match"].as_string()).where(
        OfferEvaluationRecord.offer_id == ListingOffer.id, OfferEvaluationRecord.task_version == version,
        OfferEvaluationRecord.payload["fingerprint"].as_string() == ListingOffer.price_evidence_fingerprint
    ).order_by(OfferEvaluationRecord.id.desc()).limit(1).correlate(Listing, ListingOffer).scalar_subquery()
    target = (task_value(WatchTask.target_variant) == "") | (
        func.coalesce(ListingOffer.price_target_match, latest_match) == "matched")
    prices = select(ListingOffer.effective_price_cents).where(*fresh_offer, target).correlate(Listing)
    if budget in {"within", "outside"}:
        in_budget = prices.where(ListingOffer.effective_price_cents >= func.round(task_value(WatchTask.min_price) * 100),
            (task_value(WatchTask.max_price) == 0) |
            (ListingOffer.effective_price_cents <= func.round(task_value(WatchTask.max_price) * 100))).exists()
        outside = prices.exists() & ~in_budget
        query = query.filter(outside if budget == "outside" else ~outside)
    valid = and_(Listing.offer_verified_until > datetime.now(timezone.utc),
                 Listing.offer_price_cents.is_not(None), Listing.offer_task_version == version)
    if sort == "published":
        return query.order_by(Listing.published_at.desc().nullslast(), Listing.first_seen_at.desc(), Listing.id.desc())
    if sort == "newest":
        return query.order_by(Listing.first_seen_at.desc(), Listing.id.desc())
    target_price = prices.with_only_columns(func.min(ListingOffer.effective_price_cents)).scalar_subquery()
    price = func.coalesce(target_price / 100.0, Listing.price)
    if sort == "price_asc":
        return query.order_by(price.asc(), Listing.id.desc())
    if sort == "price_desc":
        return query.order_by(price.desc(), Listing.id.desc())
    return query.order_by(case((valid, 0), else_=1), case((valid, Listing.satisfaction), else_=0).desc(), Listing.first_seen_at.desc(), Listing.id.desc())


@router.get("/healthz", include_in_schema=False)
def healthz(request: Request):
    """Lightweight liveness/readiness endpoint for Docker and reverse proxies."""
    with request.app.state.session_factory() as session:
        session.execute(text("SELECT 1"))
    return {"status": "ok"}


class TaskCreate(BaseModel):
    target_variant: str = ""
    notify_pending_price: bool = False
    name: str = ""
    keyword: str = Field(min_length=1)
    max_price: float = Field(default=0, ge=0, allow_inf_nan=False)
    min_price: float = Field(default=0, ge=0, allow_inf_nan=False)
    exclude_words: str = ""
    condition_requirement: str = ""
    min_condition_score: int = Field(default=0, ge=0, le=SCORE_MAX)
    platform: str = "xianyu"
    interval_minutes: int | None = Field(default=None, ge=1)
    fetch_detail: bool = True
    enabled: bool = True

    @field_validator("keyword")
    @classmethod
    def validate_keyword(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("关键词不能为空")
        return value

    @model_validator(mode="after")
    def validate_price_range(self):
        if self.max_price and self.min_price > self.max_price:
            raise ValueError("最低价不能高于最高价")
        return self


def _services(request: Request):
    return request.app.state.task_service, request.app.state.settings_service


def _xianyu_verification(request: Request):
    if not hasattr(request.state, "xianyu_verification"):
        store = getattr(request.app.state, "xianyu_verification_store", None)
        request.state.xianyu_verification = store.verification() if store is not None else None
    return request.state.xianyu_verification


def _verification_pending(request: Request) -> bool:
    return _xianyu_verification(request) is not None


templates.env.globals["xianyu_verification_pending"] = _verification_pending


@router.get("/xianyu/verification-status", response_class=HTMLResponse, include_in_schema=False)
def xianyu_verification_status(request: Request, pending: bool | None = None):
    verification_pending = _verification_pending(request)
    headers = {"Cache-Control": "no-store"}
    if pending == verification_pending:
        return Response(status_code=204, headers=headers)
    if pending is not None:
        headers["HX-Trigger-After-Swap"] = "xianyu-verification-changed"
    return templates.TemplateResponse(
        request, "xianyu_verification_banner.html", {"verification_pending": verification_pending},
        headers=headers,
    )


def _login_context(login_session, novnc_port: int = 16080) -> dict:
    if login_session is None:
        return {
            "login_remote": False,
            "login_browser_accessible": False,
            "login_browser_name": "",
            "login_chrome_download_url": "",
            "login_unavailable_reason": "登录功能不可用",
            "novnc_port": novnc_port,
        }
    reason = getattr(login_session, "unavailable_reason", lambda: "")
    return {
        "login_remote": bool(getattr(login_session, "is_remote_browser", False)),
        # Keep compatibility with lightweight test doubles and extensions that
        # implement the original LoginSession API.
        "login_browser_accessible": bool(
            getattr(login_session, "browser_accessible", True)
        ),
        "login_browser_name": getattr(login_session, "browser_name", "Chromium"),
        "login_chrome_download_url": getattr(login_session, "chrome_download_url", ""),
        "login_unavailable_reason": reason(),
        "novnc_port": novnc_port,
    }


def _task_dict(task) -> dict:
    from goodprice.services.task_service import task_to_dict

    return task_to_dict(task)


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    with request.app.state.session_factory() as session:
        from goodprice.models import Listing, Notification, WatchTask

        stats = {
            "tasks": session.query(WatchTask).count(),
            "enabled_tasks": session.query(WatchTask).filter(WatchTask.enabled.is_(True)).count(),
            "listings": session.query(Listing).count(),
            "notifications": session.query(Notification).count(),
        }
        recent = (
            session.query(Listing)
            .order_by(Listing.first_seen_at.desc())
            .limit(10)
            .all()
        )
        guide = _first_search_guide(request, session)
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {"stats": stats, "recent": _present_recent(request, recent), "guide": guide, "active": "dashboard"},
    )


def _first_search_guide(request, session):
    from goodprice.models import AppSetting, TaskRun, WatchTask

    opened = request.query_params.get("guide") == "1"
    if not opened and session.get(AppSetting, GUIDE_DISMISSED):
        return None
    successful_task_id = (
        session.query(TaskRun.task_id).join(WatchTask, TaskRun.task_id == WatchTask.id)
        .filter(TaskRun.kind == "crawl", TaskRun.cursor["seen_ids"].as_string().is_not(None))
        .order_by(TaskRun.id.desc()).limit(1).scalar()
    )
    if not successful_task_id:
        # Older installs could finish a search before durable run history was available.
        recorded_run = select(TaskRun.id).where(TaskRun.task_id == WatchTask.id).exists()
        successful_task_id = (session.query(WatchTask.id)
                              .filter(WatchTask.last_run_at.is_not(None), ~recorded_run)
                              .order_by(WatchTask.last_run_at.desc()).limit(1).scalar())
    if successful_task_id and not opened:
        return None

    settings = request.app.state.settings_service.get()
    task = session.query(WatchTask).order_by(WatchTask.enabled.desc(), WatchTask.id.desc()).first()
    if not settings.xianyu_cookie.strip():
        step, url, action = "account", "/settings#account", "去扫码登录"
    elif task is None:
        step, url, action = "task", "/tasks#new-task", "去创建任务"
    elif not successful_task_id:
        step, url = "run", f"/tasks/{task.id}"
        action = "查看任务与运行状态" if task.enabled else "去启用任务"
    else:
        step, url, action = "results", f"/listings?task_id={successful_task_id}", "查看命中列表"
    return {"step": step, "url": url, "action": action}


@router.post("/guide/dismiss")
def dismiss_first_search_guide(request: Request):
    from goodprice.models import AppSetting

    with request.app.state.session_factory() as session:
        session.merge(AppSetting(key=GUIDE_DISMISSED, value="1"))
        session.commit()
    return RedirectResponse("/", status_code=303)


def _present_recent(request, rows):
    from goodprice.services.offer_pipeline import present_listings
    return present_listings(rows, request.app.state.session_factory,
        request.app.state.settings_service.get().vision_enabled)


@router.get("/tasks", response_class=HTMLResponse)
def tasks_page(
    request: Request,
    run: int | None = Query(None, ge=1, le=2**31-1),
):
    return templates.TemplateResponse(request, "tasks.html", _tasks_context(request, run, submitted=run is not None))


_TASK_NOTICES = {
    "created": "任务已创建",
    "saved": "任务已保存",
    "enabled": "任务已启用",
    "paused": "任务已停用",
    "deleted": "任务已删除",
    "missing": "任务已不存在，请查看现有任务",
    "run-paused": "任务已停用，请先启用后执行",
    "queue-full": "运行队列暂满，请稍后再试",
}


def _tasks_context(request, run=None, *, submitted=False):
    task_service, settings_service = _services(request)
    settings = settings_service.get()
    activity = _task_activity(request)
    return {
        "tasks": task_service.list_tasks(),
        **activity,
        **_progress_context(request, run, **activity, submitted=submitted),
        "poll_task_id": run,
        "task_view": "list",
        "active": "tasks",
        "default_interval_minutes": settings.default_crawl_interval_minutes,
        "has_account": bool(settings.xianyu_cookie.strip()),
        "task_notice": _TASK_NOTICES.get(request.query_params.get("notice")),
    }


def _queued_ids(request) -> set[int]:
    queue = getattr(request.app.state, "task_queue", None)
    if queue is None:
        return set()
    return set(queue.queued_ids())


def _task_activity(request):
    from goodprice.execution.store import OPEN_RUN
    from goodprice.models import TaskRun

    with request.app.state.session_factory() as session:
        reanalyzing_ids = {row[0] for row in session.query(TaskRun.task_id)
                           .filter(TaskRun.kind == "reanalyze", TaskRun.state.in_(OPEN_RUN))}
    return {
        "running_ids": request.app.state.guard.running_ids(),
        "queued_ids": _queued_ids(request),
        "reanalyzing_ids": reanalyzing_ids,
        "verification_pending": _verification_pending(request),
    }


def _progress_context(
    request, task_id, running_ids, queued_ids, reanalyzing_ids, verification_pending, *, submitted=False,
):
    from datetime import datetime, timezone

    from goodprice.execution.diagnostics import explain_failure
    from goodprice.execution.store import OPEN_RUN
    from goodprice.models import Listing, TaskRun, WatchTask, WorkItem

    active_ids = (running_ids | queued_ids) - reanalyzing_ids
    task_id = task_id or min(active_ids, default=None)
    if task_id is None:
        return {}
    with request.app.state.session_factory() as session:
        task = session.get(WatchTask, task_id)
        if task is None:
            return {}
        run = session.query(TaskRun).filter_by(task_id=task_id, kind="crawl").order_by(TaskRun.id.desc()).first()
        listings = session.query(Listing).filter_by(task_id=task_id)
        if task_id in reanalyzing_ids:
            followup = session.query(TaskRun.id).filter(TaskRun.task_id == task_id, TaskRun.kind == "reanalyze",
                TaskRun.state.in_(OPEN_RUN), TaskRun.followup.is_(True)).first()
            if followup:
                status = "waiting_verification" if verification_pending else "queued"
                return {"progress_task": task, "status": status, "waiting_for_reanalysis": True}
        if run is None:
            # The legacy in-memory queue doesn't have a persisted run to inspect.
            if verification_pending and task_id in active_ids:
                return {"progress_task": task, "status": "waiting_verification"}
            if task_id in running_ids and task_id not in reanalyzing_ids:
                items = listings.filter(Listing.first_seen_at >= task.last_run_at).order_by(Listing.id).limit(10).all() if task.last_run_at else []
                return {"progress_task": task, "status": "active", "items": items}
            if task_id in active_ids or (submitted and task_id not in reanalyzing_ids and task.enabled):
                return {"progress_task": task, "status": "queued"}
            if task.last_error:
                search_failed = task.last_error.startswith(("闲鱼搜索失败", "search"))
                failure = explain_failure(None, "search" if search_failed else "")
                failure["title"] = "闲鱼搜索失败" if search_failed else "本轮执行失败"
                return {"progress_task": task, "status": "failed", "failure": failure}
            return {}
        cursor = run.cursor or {}
        discoveries = listings.filter(Listing.id.in_(cursor.get("newly_discovered_ids") or []))
        items = discoveries.order_by(Listing.id).limit(10).all()
        matched_ids = set(cursor.get("seen_ids") or [])
        has_results = bool(items or listings.with_entities(Listing.id).filter(Listing.id.in_(matched_ids)).first())
        search_info = cursor.get("search_info") or {}
        failure = None
        if run.state == "failed":
            step = session.query(WorkItem).filter_by(run_id=run.id, state="failed").order_by(WorkItem.id.desc()).first()
            if step:
                failure = explain_failure((step.output or {}).get("error"), step.stage)
                failure["title"] = "闲鱼搜索失败" if step.stage == "search" else {
                    "detail": "读取详情失败", "parse": "商品解析失败", "media": "媒体处理失败",
                    "analyze": "模型分析失败", "aggregate": "汇总失败",
                }.get(step.stage, "本轮部分步骤失败")
            else:
                search_failed = (task.last_error or "").startswith(("闲鱼搜索失败", "search"))
                failure = explain_failure(None, "search" if search_failed else "")
                failure["title"] = "闲鱼搜索失败" if search_failed else "本轮执行失败"
        elif run.state == "deferred":
            code = "deferred-work"
            if cursor.get("_drain_reason") == "configuration":
                code = "configuration-changed"
            elif run.deadline_at and run.deadline_at <= datetime.now(timezone.utc).replace(tzinfo=None):
                code = "expired-run"
            failure = explain_failure({"code": code})
            failure["title"] = "本次运行已延后"
        status = "waiting_verification" if verification_pending and run.state in OPEN_RUN else run.state
        return {"progress_task": task, "status": status, "items": items, "run_version": run.task_version,
                "followup": run.followup, "has_results": has_results,
                "new_count": discoveries.count() if len(items) == 10 else len(items), "match_count": len(matched_ids),
                "result_count": cursor.get("search_result_count"), "failure": failure,
                "search_info": search_info, "source_truncated": bool(cursor.get("source_truncated") or search_info.get("truncated"))}


@router.get("/tasks/progress")
def tasks_progress(
    request: Request,
    task_id: int | None = Query(None, ge=1, le=2**31-1),
    view: Literal["list", "detail"] | None = None,
):
    if view == "list":
        return templates.TemplateResponse(request, "task_updates.html", _tasks_context(request, task_id))
    if view == "detail" and task_id is not None:
        task = request.app.state.task_service.get_task(task_id)
        if task is not None:
            return templates.TemplateResponse(request, "task_updates.html", _task_detail_context(request, task))
    activity = _task_activity(request)
    return templates.TemplateResponse(request, "progress.html", {**activity, **_progress_context(request, task_id, **activity)})


@router.get("/notifications", response_class=HTMLResponse)
def notifications_page(request: Request):
    from goodprice.models import Listing, Notification
    from goodprice.web.notification_presenter import present_notifications

    with request.app.state.session_factory() as session:
        rows = (
            session.query(Notification, Listing)
            .outerjoin(Listing, Listing.id == Notification.listing_id)
            .order_by(Notification.id.desc())
            .limit(200)
            .all()
        )
        views = present_notifications(session, (history for history, _ in rows))
    return templates.TemplateResponse(
        request, "notifications.html", {"rows": rows, "views": views, "active": "notifications"}
    )


@router.post("/notifications/delete-batch")
def delete_notifications_batch(request: Request, ids: list[int] = Form(...)):
    return _delete_notification_history(request, ids)


@router.post("/notifications/{notification_id}/delete")
def delete_notification(request: Request, notification_id: int):
    return _delete_notification_history(request, [notification_id])


def _notification_notice(message: str) -> RedirectResponse:
    return RedirectResponse("/notifications?" + urlencode({"toast": message}), status_code=303)


def _notification_error(request: Request, status_code: int, message: str) -> HTMLResponse:
    if "text/html" not in request.headers.get("accept", ""):
        raise HTTPException(status_code, message)
    return templates.TemplateResponse(request, "page_error.html", {
        "active": "notifications", "error_title": "通知操作未完成", "error_message": message,
        "back_url": "/notifications", "back_label": "返回消息通知",
    }, status_code=status_code)


def _delete_notification_history(request, ids):
    from goodprice.models import Notification, NotificationDelivery
    delivery = request.app.state.coordinator.pipeline.delivery
    with delivery.lock, request.app.state.session_factory() as session:
        rows = session.query(Notification).filter(Notification.id.in_(ids[:200])).all()
        pending = []
        for history in rows:
            delivery_id = (history.event_context or {}).get("delivery_id")
            row = session.get(NotificationDelivery, delivery_id) if delivery_id else None
            if row and row.state == "sending":
                return _notification_error(request, 409, "有通知正在发送，请等发送结束后刷新页面。")
            if row and row.state != "sent":
                pending.append(row)
        for row in pending:
            row.state = "cancelled_manual"
        for history in rows:
            session.delete(history)
        session.commit()
    return _notification_notice(f"已删除 {len(rows)} 条通知" if rows else "选中的通知记录已不存在")


@router.post("/notifications/deliveries/{delivery_id}/retry")
def retry_notification(request: Request, delivery_id: int, confirm: str = Form("")):
    from datetime import datetime, timezone

    from goodprice.models import NotificationDelivery

    controller = request.app.state.coordinator
    delivery = controller.pipeline.delivery
    with delivery.lock:
        with request.app.state.session_factory() as session:
            row = session.get(NotificationDelivery, delivery_id)
            if row is None:
                return _notification_error(request, 404, "通知记录已不存在，请刷新页面。")
            if row.state == "uncertain" and confirm != "1":
                return _notification_error(request, 422, "请先核对通知渠道，再勾选确认重试。")
            if row.state in {"sent", "sending", "cancelled_manual", "retry_requested"}:
                return _notification_error(request, 409, "当前状态无法重试，请刷新后查看发送结果。")
        result = delivery.queue_retry(delivery_id, datetime.now(timezone.utc))
    if result != "pending":
        reason = {
            "cancelled": "任务条件已变更或商品已不可用，请检查监控任务。",
            "awaiting_revalidation": "请在任务更新商品价格或规格后重试。",
            "superseded": "商品信息已更新，请查看最新的命中结果。",
        }.get(result, "当前状态无法重试，请刷新后查看发送结果。")
        return _notification_error(request, 409, reason)
    controller.wake()
    return _notification_notice("已安排重试")


@router.get("/api/notifications")
def api_list_notifications(request: Request):
    with request.app.state.session_factory() as session:
        from goodprice.models import Notification

        rows = session.query(Notification).order_by(Notification.id.desc()).limit(200).all()
    return [
        {
            "id": r.id,
            "channel": r.channel,
            "status": r.status,
            "title": r.title,
            "content": r.content,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


def _task_form_values(
    target_variant: str = Form(""),
    notify_pending_price: str = Form(""),
    keyword: str = Form(""),
    name: str = Form(""),
    max_price: str = Form(""),
    min_price: str = Form(""),
    exclude_words: str = Form(""),
    condition_requirement: str = Form(""),
    min_condition_score: str = Form(""),
    interval_minutes: str = Form(""),
    fetch_detail: str = Form(""),
    enabled: str = Form(""),
):
    return {
        "target_variant": target_variant,
        "notify_pending_price": notify_pending_price == "1",
        "keyword": keyword,
        "name": name,
        "max_price": max_price,
        "min_price": min_price,
        "exclude_words": exclude_words,
        "condition_requirement": condition_requirement,
        "min_condition_score": min_condition_score,
        "interval_minutes": interval_minutes,
        "fetch_detail": fetch_detail == "1",
        "enabled": enabled == "1",
    }


@router.post("/tasks")
def create_task_form(
    request: Request,
    data: dict = Depends(_task_form_values),
):
    task_service, _ = _services(request)
    try:
        task = task_service.create_task(data)
    except ValueError as exc:
        return templates.TemplateResponse(request, "tasks.html",
            {**_tasks_context(request), "form_data": data, "form_error": str(exc)}, status_code=422)
    request.app.state.sync_scheduler()
    return RedirectResponse(f"/tasks/{task.id}?notice=created", status_code=303)


@router.get("/tasks/{task_id}/edit", response_class=HTMLResponse)
def edit_task_page(request: Request, task_id: int):
    return RedirectResponse(f"/tasks/{task_id}", status_code=303)


@router.get("/tasks/{task_id}", response_class=HTMLResponse)
def task_detail_page(request: Request, task_id: int):
    task_service, _ = _services(request)
    task = task_service.get_task(task_id)
    if task is None:
        return RedirectResponse("/tasks?notice=missing", status_code=303)
    return templates.TemplateResponse(request, "tasks_detail.html", _task_detail_context(request, task))


def _task_detail_context(request, task):
    task_id = task.id
    activity = _task_activity(request)
    with request.app.state.session_factory() as session:
        from goodprice.models import Listing, Notification

        stats = {
            "listings": session.query(Listing).filter(Listing.task_id == task_id).count(),
            "notifications": (
                session.query(Notification).filter(Notification.task_id == task_id).count()
            ),
        }
        recent = (
            session.query(Listing)
            .filter(Listing.task_id == task_id)
            .order_by(Listing.first_seen_at.desc(), Listing.id.desc())
            .limit(10)
            .all()
        )
    return {
        "task": task,
        "stats": stats,
        "recent": recent,
        **activity,
        **_progress_context(request, task_id, **activity),
        "poll_task_id": task_id,
        "task_view": "detail",
        "active": "tasks",
        "has_account": bool(request.app.state.settings_service.get().xianyu_cookie.strip()),
        "task_notice": _TASK_NOTICES.get(request.query_params.get("notice")),
    }


@router.post("/tasks/{task_id}/edit")
def edit_task_form(
    request: Request,
    task_id: int,
    data: dict = Depends(_task_form_values),
):
    task_service, _ = _services(request)
    task = task_service.get_task(task_id)
    if task is None:
        return RedirectResponse("/tasks?notice=missing", status_code=303)
    try:
        updated = task_service.update_task(task_id, {**data, "interval_minutes": data["interval_minutes"] or task.interval_minutes})
    except ValueError as exc:
        return templates.TemplateResponse(request, "tasks_detail.html",
            {**_task_detail_context(request, task), "form_data": data, "form_error": str(exc)}, status_code=422)
    if updated is None:
        return RedirectResponse("/tasks?notice=missing", status_code=303)
    request.app.state.sync_scheduler()
    return RedirectResponse(f"/tasks/{task_id}?notice=saved", status_code=303)


@router.post("/tasks/{task_id}/toggle")
def toggle_task(request: Request, task_id: int, view: str = Form("")):
    task_service, _ = _services(request)
    task = task_service.toggle_task(task_id)
    if task is None:
        return RedirectResponse("/tasks?notice=missing", status_code=303)
    request.app.state.sync_scheduler()
    destination = f"/tasks/{task_id}" if view == "detail" else "/tasks"
    return RedirectResponse(destination + ("?notice=enabled" if task.enabled else "?notice=paused"), status_code=303)


@router.post("/tasks/{task_id}/run")
def run_task(request: Request, task_id: int, view: str = Form("")):
    destination = f"/tasks/{task_id}" if view == "detail" else "/tasks"
    task = request.app.state.task_service.get_task(task_id)
    if task is None:
        if view in {"list", "detail"}:
            return RedirectResponse("/tasks?notice=missing", status_code=303)
        raise HTTPException(404, "任务不存在")
    if not task.enabled:
        if view in {"list", "detail"}:
            return RedirectResponse(f"{destination}?notice=run-paused", status_code=303)
        raise HTTPException(409, "任务已停用，请先启用后执行")
    queued = request.app.state.run_job(task_id)
    if queued is False:
        task = request.app.state.task_service.get_task(task_id)
        if task is None:
            return RedirectResponse("/tasks?notice=missing", status_code=303)
        if not task.enabled:
            return RedirectResponse(f"{destination}?notice=run-paused", status_code=303)
        return RedirectResponse(f"{destination}?notice=queue-full", status_code=303)
    if view != "detail":
        destination += f"?run={task_id}"
    return RedirectResponse(f"{destination}#progress-area", status_code=303)


@router.post("/tasks/{task_id}/delete")
def delete_task(request: Request, task_id: int):
    task_service, _ = _services(request)
    deleted = task_service.delete_task(task_id)
    request.app.state.sync_scheduler()
    return RedirectResponse("/tasks?notice=deleted" if deleted else "/tasks?notice=missing", status_code=303)


@router.get("/listings", response_class=HTMLResponse)
def listings_page(
    request: Request,
    partial: int = 0,
    offset: int = Query(0),
    task_id: str = Query(""),
    sort: str = Query("satisfaction"),
    show: str = Query("active"),
):
    context = ListContext.from_query(request.query_params)
    task_id, sort, show = context.task_id, context.sort, context.show
    offset = min(1000, max(0, offset))
    limit = min(context.loaded, 1000 - offset)
    with request.app.state.session_factory() as session:
        from goodprice.models import Listing, WatchTask

        query = session.query(Listing)
        tasks = session.query(WatchTask).order_by(WatchTask.id).all()
        task_id_int = task_id
        query = _apply_listing_filters(query, task_id=task_id_int, show=show, sort=sort,
            price_state=context.price_state, published_within=context.published_within, budget=context.budget)
        rows = query.offset(offset).limit(limit + 1).all()
        from goodprice.services.offer_pipeline import present_listings

        listings = present_listings(rows[:limit], request.app.state.session_factory,
                                    request.app.state.settings_service.get().vision_enabled)
        notify_counts = _notify_counts(session, listings)
    next_offset = offset + len(listings)
    return_to = context.url()
    running_ids = request.app.state.guard.running_ids()
    queued_ids = _queued_ids(request)
    active_ids = running_ids | queued_ids
    listing_context = {
        "listings": listings,
        "tasks": tasks,
        "running_ids": running_ids,
        "queued_ids": queued_ids,
        "verification_pending": _verification_pending(request),
        "poll_active": bool(task_id in active_ids if task_id else active_ids),
        "task_id": task_id,
        "sort": sort,
        "show": show,
        "price_state": context.price_state,
        "budget": context.budget,
        "published_within": context.published_within,
        "notify_counts": notify_counts,
        "return_to": return_to,
        **_listing_page_links(context, next_offset, len(rows) > limit),
    }
    if partial:
        response = templates.TemplateResponse(request, "listings_grid.html", {**listing_context, "more_oob": True})
        response.headers["X-Listings-Running"] = "1" if listing_context["poll_active"] else "0"
        return response
    return templates.TemplateResponse(
        request,
        "listings.html",
        {
            **listing_context,
            "partial_url": return_to + "&partial=1",
            "active": "listings",
        },
    )


def _listing_page_links(context, offset, has_next):
    return {"more": has_next and offset < 1000,
            "at_limit": has_next and offset >= 1000,
            "load_more_url": context.url("/listings/more") + f"&offset={offset}",
            "load_more_fallback": replace(context, loaded=min(1000, offset + PAGE_SIZE)).url()}


def _notify_counts(session, listings) -> dict[int, int]:
    from goodprice.models import Notification

    if not listings:
        return {}
    rows = (
        session.query(Notification.listing_id, func.count(Notification.id))
        .filter(
            Notification.listing_id.in_([item.id for item in listings]),
            Notification.status == "sent",
            Notification.channel != "log",
        )
        .group_by(Notification.listing_id)
        .all()
    )
    return {listing_id: count for listing_id, count in rows}


@router.get("/listings/more", response_class=HTMLResponse)
def listings_more(
    request: Request,
    offset: int = Query(0),
    task_id: str = Query(""),
    sort: str = Query("satisfaction"),
    show: str = Query("active"),
):
    context = ListContext.from_query(request.query_params)
    task_id, sort, show = context.task_id, context.sort, context.show
    offset = min(1000, max(0, offset))
    limit = min(PAGE_SIZE, 1000 - offset)
    with request.app.state.session_factory() as session:
        from goodprice.models import Listing

        query = session.query(Listing)
        task_id_int = task_id
        query = _apply_listing_filters(query, task_id=task_id_int, show=show, sort=sort,
            price_state=context.price_state, published_within=context.published_within, budget=context.budget)
        rows = query.offset(offset).limit(limit + 1).all()
        from goodprice.services.offer_pipeline import present_listings

        listings = present_listings(rows[:limit], request.app.state.session_factory,
                                    request.app.state.settings_service.get().vision_enabled)
        notify_counts = _notify_counts(session, listings)
    loaded = min(1000, max(100, offset + len(listings)))
    current = replace(context, loaded=loaded)
    response = templates.TemplateResponse(request, "listings_more.html", {
        "listings": listings, "notify_counts": notify_counts, "return_to": current.url(),
        **_listing_page_links(current, loaded, len(rows) > limit)})
    response.headers["HX-Replace-Url"] = current.url()
    return response


@router.get("/listings/{listing_id}", response_class=HTMLResponse)
def listing_detail_page(request: Request, listing_id: int):
    from datetime import datetime as dt
    from datetime import timezone

    from goodprice.services.offer_pipeline import OfferPipeline, present_listings
    from goodprice.web.notification_presenter import present_notifications

    return_to = safe_return_to(request.query_params.get("return_to"), "/listings")
    factory = request.app.state.session_factory
    vision_enabled = request.app.state.settings_service.get().vision_enabled
    with factory() as session:
        from goodprice.models import Listing, Notification, PriceSnapshot

        listing = session.get(Listing, listing_id)
        if listing is None:
            return _missing_listing(request, return_to)
        snapshots = (
            session.query(PriceSnapshot)
            .filter(PriceSnapshot.listing_id == listing_id)
            .order_by(PriceSnapshot.seen_at, PriceSnapshot.id)
            .all()
        )
        notifications = (
            session.query(Notification)
            .filter(Notification.listing_id == listing_id)
            .order_by(Notification.id.desc())
            .all()
        )
        notification_views = present_notifications(session, notifications)
        notify_count = sum(n.channel != "log" and notification_views[n.id].status == "sent" for n in notifications)
        first_price = snapshots[0].price if snapshots else listing.price
        from goodprice.services.satisfaction import (
            DROP_PCT_DISPLAY_THRESHOLD,
            drop_pct_from_snapshots,
        )

        drop_pct = drop_pct_from_snapshots(listing)
        analysis = _reanalysis_context(request, session, listing, return_to)
    offer_snapshots = OfferPipeline(factory, vision_enabled).snapshot_many([listing_id], dt.now(timezone.utc))
    if listing_id not in offer_snapshots:
        return _missing_listing(request, return_to)
    assets = public_assets(request, listing_id)
    return templates.TemplateResponse(
        request,
        "listings_detail.html",
        {
            "listing": present_listings([listing], factory, vision_enabled,
                                         offer_snapshots=offer_snapshots)[0],
            "snapshots": snapshots,
            "notifications": notifications,
            "notification_views": notification_views,
            "notify_count": notify_count,
            "first_price": first_price,
            "drop_pct": drop_pct,
            "drop_pct_threshold": DROP_PCT_DISPLAY_THRESHOLD,
            "offers": offer_snapshots[listing_id],
            "offer_names": {offer["key"]: offer["name"] for offer in offer_snapshots[listing_id] if offer["name"]},
            "media_assets": assets,
            "evidence_links": {asset["evidence_id"]: (asset["id"], number) for number, asset in enumerate(assets, 1)},
            "return_to": return_to,
            **analysis,
            "active": "listings",
        },
    )


def _missing_listing(request, return_to):
    return templates.TemplateResponse(request, "page_error.html", {
        "active": "listings", "error_title": "商品记录不存在", "error_message": "这件商品可能已从监控记录中删除。",
        "back_url": return_to, "back_label": "返回命中列表",
    }, status_code=404)


def _reanalysis_context(request, session, listing, return_to):
    from goodprice.execution.diagnostics import explain_failure
    from goodprice.execution.store import OPEN_RUN
    from goodprice.models import TaskRun, WatchTask, WorkItem

    task = session.get(WatchTask, listing.task_id) if listing.task_id else None
    controls = {"analysis_available": bool(task and task.enabled and task.fetch_detail),
                "analysis_task": task, "analysis_state": None, "analysis_failure": None}
    if task is None:
        return controls
    runs = session.query(TaskRun).filter_by(task_id=task.id)
    followup = runs.filter(TaskRun.state.in_(OPEN_RUN),
        TaskRun.cursor["_manual_followup"]["target_id"].as_integer() == listing.id).first()
    latest = runs.filter_by(kind="reanalyze", target_id=listing.id).order_by(TaskRun.id.desc()).first()
    if followup is None and latest is None:
        return controls
    state = "queued" if followup else latest.state
    error = None
    if state == "failed":
        failed = session.query(WorkItem).filter_by(run_id=latest.id, state="failed").order_by(WorkItem.id.desc()).first()
        error = explain_failure((failed.output or {}).get("error"), failed.stage) if failed else explain_failure(None)
    elif state == "deferred":
        code = "configuration-changed" if (latest.cursor or {}).get("_drain_reason") == "configuration" else "deferred-work"
        error = explain_failure({"code": code})
    query = urlencode({"return_to": return_to})
    polling = state in OPEN_RUN
    if polling and _verification_pending(request):
        state = "waiting_verification"
    return {**controls, "analysis_state": state, "analysis_failure": error, "analysis_polling": polling,
            "analysis_poll_url": f"/listings/{listing.id}/analysis-status?{query}",
            "analysis_refresh_url": f"/listings/{listing.id}?{query}#offer-heading"}


@router.get("/listings/{listing_id}/analysis-status", response_class=HTMLResponse)
def listing_analysis_status(request: Request, listing_id: int):
    from goodprice.models import Listing

    return_to = safe_return_to(request.query_params.get("return_to"), "/listings")
    with request.app.state.session_factory() as session:
        listing = session.get(Listing, listing_id)
        if listing is None:
            raise HTTPException(404, "商品记录已删除，请返回命中列表")
        context = _reanalysis_context(request, session, listing, return_to)
    return templates.TemplateResponse(request, "listing_analysis_status.html", {**context, "analysis_fragment": True})


@router.post("/listings/{listing_id}/reanalyze")
def reanalyze_listing(request: Request, listing_id: int):
    with request.app.state.session_factory() as session:
        from goodprice.models import Listing, WatchTask
        listing = session.get(Listing, listing_id)
        if listing is None:
            raise HTTPException(404, "商品不存在")
        task = session.get(WatchTask, listing.task_id) if listing.task_id else None
        if task is None or not task.enabled:
            raise HTTPException(409, "原任务已删除或停用，请先检查任务状态")
        if not task.fetch_detail:
            raise HTTPException(409, "原任务关闭了商品详情，请勾选「读取商品详情」后再试")
    accepted = request.app.state.run_reanalyze(listing_id)
    if accepted is False:
        raise HTTPException(429, "分析队列已满，请等待其他任务完成后重试")
    params = {"return_to": safe_return_to(request.query_params.get("return_to"), "/listings")}
    if accepted is None:
        params["toast"] = "已提交重新分析，等待闲鱼验证" if _verification_pending(request) else "已提交重新分析"
    return RedirectResponse(f"/listings/{listing_id}?{urlencode(params)}#reanalysis-status", status_code=303)


@router.post("/listings/delete-batch")
def delete_listings_batch(request: Request, ids: list[int] = Form(...)):
    with request.app.state.session_factory() as session:
        from goodprice.models import Listing

        for row in session.query(Listing).filter(Listing.id.in_(ids)).all():
            session.delete(row)
        session.commit()
    return RedirectResponse(_listings_back(request, "已批量删除"), status_code=303)


@router.post("/listings/{listing_id}/delete")
def delete_listing(request: Request, listing_id: int):
    with request.app.state.session_factory() as session:
        from goodprice.models import Listing

        row = session.get(Listing, listing_id)
        if row is None:
            raise HTTPException(404, "商品记录已经不存在，请刷新命中列表")
        session.delete(row)
        session.commit()
    return RedirectResponse(_listings_back(request, "已删除"), status_code=303)


@router.post("/listings/{listing_id}/block")
def block_listing(request: Request, listing_id: int):
    _set_blocked(request, listing_id, True, seller=False)
    return RedirectResponse(_listings_back(request, "已拉黑商品"), status_code=303)


@router.post("/listings/{listing_id}/unblock")
def unblock_listing(request: Request, listing_id: int):
    _set_blocked(request, listing_id, False, seller=False)
    return RedirectResponse(_listings_back(request, "已恢复"), status_code=303)


@router.post("/listings/{listing_id}/block-seller")
def block_seller(request: Request, listing_id: int):
    _set_blocked(request, listing_id, True, seller=True)
    return RedirectResponse(_listings_back(request, "已拉黑卖家"), status_code=303)


@router.post("/listings/{listing_id}/unblock-seller")
def unblock_seller(request: Request, listing_id: int):
    _set_blocked(request, listing_id, False, seller=True)
    return RedirectResponse(_listings_back(request, "已恢复卖家"), status_code=303)


def _listings_back(request: Request, toast: str) -> str:
    raw = request.query_params.get("return_to")
    if raw is None:
        # Legacy same-origin forms: reduce Referer to a whitelisted relative path.
        from urllib.parse import urlsplit
        try:
            ref = urlsplit(request.headers.get("referer", ""))
        except ValueError:
            ref = urlsplit("")
        if (not ref.netloc and not ref.scheme or ref.netloc == request.url.netloc and ref.scheme == request.url.scheme) and ref.path == "/listings":
            raw = ref.path + ("?" + ref.query if ref.query else "")
    target = safe_return_to(raw, "/listings")
    params = dict(parse_qsl(target.split("?", 1)[1])) if "?" in target else {}
    params["toast"] = toast
    return "/listings?" + urlencode(params)


def _set_blocked(request: Request, listing_id: int, blocked: bool, seller: bool) -> None:
    with request.app.state.session_factory() as session:
        from goodprice.models import Listing, Seller

        listing = session.get(Listing, listing_id)
        if listing is None:
            raise HTTPException(404, "商品记录已经不存在，请刷新命中列表")
        s = session.query(Seller).filter_by(platform=listing.platform, seller_uid=listing.seller_uid).first() if listing.seller_uid else None
        if seller:
            if not listing.seller_uid:
                raise HTTPException(409, "尚未识别出卖家，请更新商品详情后再操作")
            if s is None:
                s = Seller(platform=listing.platform, seller_uid=listing.seller_uid)
                session.add(s)
            related = session.query(Listing).filter(
                Listing.platform == listing.platform,
                Listing.seller_uid == listing.seller_uid,
            )
            if blocked and not s.blocked:
                related.filter(Listing.blocked.is_(True)).update({Listing.blocked_by_user: True})
            s.blocked = blocked
            related.update({Listing.blocked: True if blocked else Listing.blocked_by_user})
        else:
            if not blocked and s and s.blocked:
                raise HTTPException(409, "这件商品所属卖家已拉黑，请先解除卖家拉黑")
            listing.blocked = listing.blocked_by_user = blocked
        session.commit()


@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    return render_settings(request)


def _settings_account_context(request):
    login_session = getattr(request.app.state, "login_session", None)
    # Login commits the Cookie before publishing success. Read status first so a
    # poll that sees success also reads the committed Cookie.
    login_status, login_message = login_session.status() if login_session else ("idle", "")
    verification_status = bool(getattr(login_session, "verification_status", False))
    verification = _xianyu_verification(request)
    settings = request.app.state.settings_service.get()
    has_xianyu_cookie = bool(settings.xianyu_cookie.strip())
    if login_status == "success" and not has_xianyu_cookie:
        login_status, login_message = "idle", ""
    account = {
        "login_status": login_status,
        "login_message": login_message,
        "verification_pending": verification is not None,
        "verification_status": verification_status,
        "verification_stage": VERIFICATION_STAGES.get(verification.stage, "访问闲鱼") if verification else "",
        "verification_target": verification.target if verification else "",
        "has_xianyu_cookie": has_xianyu_cookie,
        **_login_context(login_session, settings.novnc_port),
    }
    # A pending verification can start its window asynchronously. Poll it without
    # replacing the account controls unless their displayed state changes.
    account["login_view"] = sha256(repr(tuple(account.values())).encode()).hexdigest()[:16]
    return settings, account


def render_settings(request, overrides=None, feedback=None, status_code=200):
    from goodprice.config import SECRET_FIELDS, Settings
    from goodprice.resources import detect_resources, recommend_profile
    from goodprice.web.resource_routes import RESOURCE_LABELS, effective_resources
    from goodprice.web.settings_sections import SECRET_LABELS

    resource_snapshot = detect_resources()
    settings, account = _settings_account_context(request)
    saved = settings.model_dump(exclude=SECRET_FIELDS)
    credentials = {name: bool(getattr(settings, name).strip()) for name in SECRET_FIELDS}
    field_limits = {name: {bound: getattr(rule, bound) for rule in field.metadata
                          for bound in ("ge", "le") if hasattr(rule, bound)}
                    for name, field in Settings.model_fields.items()}
    return templates.TemplateResponse(
        request,
        "settings.html",
        {
            "settings": saved | (overrides or {}),
            "saved_settings": saved,
            "credentials": credentials,
            "credential_labels": SECRET_LABELS,
            "field_limits": field_limits,
            "settings_feedback": feedback or {},
            "resource_snapshot": resource_snapshot,
            "resource_recommendation": recommend_profile(resource_snapshot),
            "resource_labels": RESOURCE_LABELS,
            "resource_effective": effective_resources(request),
            "media_capabilities": capabilities(settings, request.app.state.media_tools),
            "media_labels": MEDIA_LABELS,
            **account,
            "active": "settings",
        }, status_code=status_code,
    )


@router.post("/settings/login")
def settings_login(request: Request):
    verification_pending = _verification_pending(request)
    login_session = getattr(request.app.state, "login_session", None)
    if not login_session:
        message = "闲鱼验证窗口暂不可用，请重启应用后再试" if verification_pending else "登录功能暂不可用，请重启应用后再试"
        return RedirectResponse(
            "/settings?" + urlencode({"toast": message}) + "#account", status_code=303
        )
    login_context = _login_context(login_session)
    if not login_context["login_browser_accessible"]:
        return RedirectResponse(
            "/settings?" + urlencode({"toast": login_context["login_unavailable_reason"]}) + "#account",
            status_code=303,
        )
    login_session.start()
    message = "请在闲鱼窗口按页面提示完成验证" if verification_pending else "请在登录窗口完成扫码"
    return RedirectResponse("/settings?" + urlencode({"toast": message}) + "#account", status_code=303)


@router.get("/settings/login-status")
def settings_login_status(request: Request, known: str | None = Query(None, max_length=16)):
    _, account = _settings_account_context(request)
    headers = {"Cache-Control": "no-store"}
    if known == account["login_view"]:
        return Response(status_code=204, headers=headers)
    return templates.TemplateResponse(request, "login_status.html", account, headers=headers)


@router.post("/settings")
async def save_settings(request: Request):
    from fastapi import HTTPException
    from pydantic import ValidationError

    from goodprice.config import SECRET_FIELDS, Settings
    from goodprice.services.settings_service import ProviderCredentialsRequired
    from goodprice.web.media_routes import MEDIA_FIELDS

    _, settings_service = _services(request)
    form = await request.form()
    forbidden = MEDIA_FIELDS | {"database_url", "data_root", "app_name", "runtime_mode", "enable_novnc", "novnc_password_file", "novnc_port"}
    if set(form) & forbidden:
        raise HTTPException(422, "请使用媒体分类修改预算；部署参数仅可通过环境配置")
    values: dict[str, str] = {}
    for field in Settings.model_fields:
        if field in forbidden:
            continue
        if field.endswith("_enabled"):
            # 复选框未勾选时不会出现在表单里，统一记为“关闭”。
            raw = form.get(field)
            values[field] = "1" if str(raw).lower() in ("1", "true", "on", "yes") else "0"
        elif field in form:
            raw = form.get(field)
            if isinstance(raw, str):
                values[field] = raw
    for field in SECRET_FIELDS - {"proxy"}:
        if values.get(field) == "":
            values.pop(field)  # 留空 = 保持原值
    try:
        runtime = settings_service.set_many(values)
    except ProviderCredentialsRequired as exc:
        raise HTTPException(422, str(exc)) from None
    except ValidationError:
        raise HTTPException(422, "设置值无效，未保存任何更改") from None
    from goodprice.services.satisfaction import backfill_satisfaction

    backfill_satisfaction(request.app.state.session_factory, vision_enabled=runtime.vision_enabled)
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/test-notification/{channel}")
def test_notification(request: Request, channel: str):
    from fastapi import HTTPException

    from goodprice.notify.base import NotificationMessage
    from goodprice.notify.registry import build_channel

    labels = {"serverchan": "Server 酱", "wecom_robot": "企业微信", "feishu": "飞书", "gotify": "Gotify"}

    def result(ok, message):
        if "application/json" in request.headers.get("accept", ""):
            return {"ok": ok, "msg": message}
        return RedirectResponse("/settings?" + urlencode({"toast": message}) + "#notifications", status_code=303)

    settings = request.app.state.settings_service.get()
    notifier = build_channel(channel, settings)
    if notifier is None:
        raise HTTPException(status_code=404, detail="未知通知渠道")
    label = labels[channel]
    if not notifier.enabled:
        return result(False, f"尚未保存可用的{label}配置。请填写并保存后再测试。")
    try:
        notifier.send(
            NotificationMessage(
                title="SecondEye 测试通知",
                content=f"如果你收到这条消息，{label}通知已连通。",
            )
        )
    except Exception as exc:
        logger.warning("测试通知[%s]发送失败 (%s)", channel, type(exc).__name__)
        return result(False, f"{label}测试发送失败。请核对已保存的地址和凭据，再试一次。")
    return result(True, f"测试通知已发送，请到 {label} 查看。")


def _safe_test_url(raw: str) -> str:
    """校验「测试连接」的目标地址：仅允许 http/https，阻断云元数据与链路本地地址。

    本地回环与私有网段予以放行，因为本地/局域网 LLM 与中转服务是本项目的核心使用场景；
    这里只拦截 SSRF 常见的元数据服务与链路本地/保留地址，并保持超时与不跟随重定向。
    """
    import ipaddress
    import socket
    from urllib.parse import urlsplit

    value = (raw or "").strip()
    if not value:
        return ""
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise ValueError("主机名或端口格式无效") from None
    if parts.scheme not in ("http", "https"):
        raise ValueError("请使用以 http:// 或 https:// 开头的完整地址")
    if not host:
        raise ValueError("地址缺少主机名")
    if parts.query or parts.fragment or parts.username is not None or parts.password is not None:
        raise ValueError("请填写基础地址，将密钥放在单独的 API Key 输入框")
    if host.lower() in {"metadata.google.internal", "metadata", "instance-data"}:
        raise ValueError("禁止访问云元数据地址")
    port = port or (443 if parts.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except OSError:
        infos = []
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            raise ValueError("禁止访问链路本地或保留地址")
    return parts.geturl()


async def _probe_body(request):
    try:
        body = await request.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _provider_client(settings, target, body, *, require_model=False):
    from goodprice.analysis.llm import LLMClient
    from goodprice.services.settings_service import (
        ProviderCredentialsRequired,
        model_provider_scope,
    )

    def field(key):
        value = body.get(key, getattr(settings, f"{target}_{key}"))
        if not isinstance(value, str):
            raise ValueError("模型配置字段必须是文本")
        return value.strip()

    base_url = _safe_test_url(field("base_url"))
    if not base_url:
        raise ValueError("请先填写模型服务的 Base URL")
    api_key = field("api_key") if "api_key" in body else ""
    saved_key = getattr(settings, f"{target}_api_key").strip()
    saved_url = getattr(settings, f"{target}_base_url")
    if not api_key and saved_key:
        if model_provider_scope(base_url) != model_provider_scope(saved_url):
            raise ProviderCredentialsRequired("服务地址已变更。请填写新地址的 API Key，再测试连接或获取模型列表")
        api_key = saved_key
    model = field("model")
    if require_model:
        if not model:
            raise ValueError("请先填写模型名称，或从模型列表选择一个")
        if not api_key:
            raise ValueError("请先填写模型服务的 API Key")
    return LLMClient(base_url=base_url, api_key=api_key, model=model,
                     api_format=field("api_format"), timeout=10.0, max_attempts=1)


def _probe_failure(exc):
    from goodprice.execution.diagnostics import public_failure

    error = public_failure(exc, "analyze")
    return {"ok": False, "msg": error["message"], "code": error["code"]}


def _probe_text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("模型没有返回可用的文本")
    return value


async def _probe_model(request, target):
    import time

    from starlette.concurrency import run_in_threadpool

    body = await _probe_body(request)
    settings = request.app.state.settings_service.get()
    try:
        client = await run_in_threadpool(_provider_client, settings, target, body, require_model=True)
    except ValueError as exc:
        return {"ok": False, "msg": str(exc), "code": "model-settings"}
    start = time.monotonic()
    try:
        content = [{"type": "text", "text": "简短回复 OK，确认文本连接。"}]
        if target == "vision":
            import base64
            import io

            from PIL import Image

            image = io.BytesIO()
            Image.new("RGB", (32, 32), (210, 40, 40)).save(image, format="PNG")
            encoded = base64.b64encode(image.getvalue()).decode("ascii")
            content = [{"type": "text", "text": "请简短描述这张连接测试图片的主要颜色。"},
                       {"type": "image_url", "image_url": {"url": "data:image/png;base64," + encoded}}]
        await run_in_threadpool(client.complete, client.payload(content), parser=_probe_text)
    except Exception as exc:
        return _probe_failure(exc)
    elapsed = int((time.monotonic() - start) * 1000)
    label = "视觉图片请求" if target == "vision" else "文本连接"
    return {"ok": True, "msg": f"{label}成功，耗时 {elapsed} 毫秒"}


@router.post("/settings/test-llm")
async def test_llm_endpoint(request: Request):
    return await _probe_model(request, "llm")


@router.post("/settings/test-vision")
async def test_vision_endpoint(request: Request):
    return await _probe_model(request, "vision")


@router.post("/settings/models/{target}/list")
async def list_provider_models(request: Request, target: Literal["llm", "vision"]):
    from starlette.concurrency import run_in_threadpool

    body = await _probe_body(request)
    settings = request.app.state.settings_service.get()
    try:
        client = await run_in_threadpool(_provider_client, settings, target, body)
    except ValueError as exc:
        return {"ok": False, "msg": str(exc), "code": "model-settings"}
    try:
        models = await run_in_threadpool(client.list_models)
    except Exception as exc:
        return _probe_failure(exc)
    return {"ok": True, "models": models}


@router.post("/settings/test-jev")
async def test_jev_endpoint(request: Request):
    import time

    from starlette.concurrency import run_in_threadpool

    body = await _probe_body(request)
    settings = request.app.state.settings_service.get()

    def build_judger():
        backend = body.get("backend", settings.jev_backend)
        if backend == "typesafe":
            api_key = body.get("api_key", "")
            if not isinstance(api_key, str):
                raise ValueError("请在 TypeSafe API Key 输入框填写密钥")
            api_key = api_key.strip() or settings.jev_api_key.strip()
            if not api_key:
                raise ValueError("请填写 TypeSafe API Key 后再测试")
            from goodprice.analysis.jev_typesafe import TypeSafeJudger

            return TypeSafeJudger(api_key=api_key, auto_threshold=0.85), "TypeSafe"
        if backend != "adapter":
            raise ValueError("请从下拉列表选择 Jev 后端")
        from goodprice.analysis.judge import JevJudger

        fields = body.get("llm", {})
        if not isinstance(fields, dict):
            raise ValueError("请检查主文本模型的连接设置")
        llm = _provider_client(settings, "llm", fields, require_model=True)
        return JevJudger(llm=llm, auto_threshold=0.85), "Adapter"

    start = time.monotonic()
    try:
        judger, label = await run_in_threadpool(build_judger)
    except ValueError as exc:
        return {"ok": False, "msg": str(exc), "code": "model-settings"}
    except Exception as exc:
        return _probe_failure(exc)
    try:
        verdict = await run_in_threadpool(judger.analyze_requirement, title="测试商品", description="成色完好", requirement="完好")
    except Exception as exc:
        return _probe_failure(exc)
    elapsed = int((time.monotonic() - start) * 1000)
    return {"ok": True, "msg": f"{label} 后端已连通，测试判断置信度 {verdict.confidence:.2f}，耗时 {elapsed} 毫秒"}


@router.get("/api/tasks")
def api_list_tasks(request: Request):
    task_service, _ = _services(request)
    return [_task_dict(t) for t in task_service.list_tasks()]


@router.post("/api/tasks")
def api_create_task(request: Request, data: TaskCreate):
    task_service, _ = _services(request)
    try:
        task = task_service.create_task(data.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    request.app.state.sync_scheduler()
    return _task_dict(task)


@router.put("/api/tasks/{task_id}")
def api_update_task(request: Request, task_id: int, data: TaskCreate):
    task_service, _ = _services(request)
    try:
        task = task_service.update_task(task_id, data.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    request.app.state.sync_scheduler()
    return _task_dict(task)


@router.get("/api/listings")
def api_list_listings(
    request: Request,
    offset: int = Query(0),
    task_id: str = Query(""),
    sort: str = Query("satisfaction"),
    show: str = Query("active"),
    price_state: str = Query("all"),
):
    with request.app.state.session_factory() as session:
        from goodprice.models import Listing

        query = session.query(Listing)
        context = ListContext.from_query(request.query_params)
        query = _apply_listing_filters(query, task_id=context.task_id, show=context.show, sort=context.sort,
            price_state=context.price_state, published_within=context.published_within, budget=context.budget)
        rows = query.offset(min(10000, max(0, offset))).limit(PAGE_SIZE).all()
        from goodprice.services.offer_pipeline import present_listings

        rows = present_listings(rows, request.app.state.session_factory,
                               request.app.state.settings_service.get().vision_enabled)
    return [
        {
            "id": row.id,
            "platform": row.platform,
            "external_id": row.external_id,
            "title": row.title,
            "price": row.price,
            "price_label": row.price_label,
            "effective_price_cents": row.effective_price_cents,
            "price_state": row.price_state,
            "price_confirmed": row.price_confirmed,
            "value_score": row.value_score,
            "url": row.url,
            "image_urls": row.image_urls,
            "condition_score": row.condition_score,
            "condition_detail": row.condition_detail,
            "published_at": row.published_at.isoformat()+"Z" if row.published_at else None,
            "first_seen_at": row.first_seen_at.isoformat(),
            "notified_at": row.notified_at.isoformat() if row.notified_at else None,
        }
        for row in rows
    ]


@router.get("/api/stats")
def api_stats(request: Request):
    with request.app.state.session_factory() as session:
        from goodprice.models import Listing, Notification, WatchTask

        return {
            "tasks": session.query(WatchTask).count(),
            "enabled_tasks": session.query(WatchTask).filter(WatchTask.enabled.is_(True)).count(),
            "listings": session.query(Listing).count(),
            "notified": session.query(Notification).filter(Notification.status == "sent").count(),
        }
