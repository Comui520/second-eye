import logging
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qsl, urlencode

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import and_, case, func, select, text

from goodprice.constants import SCORE_MAX
from goodprice.web.list_context import ListContext, safe_return_to
from goodprice.web.media_routes import MEDIA_LABELS, capabilities, public_assets

logger = logging.getLogger(__name__)

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def publication_time(value):
    from datetime import timedelta, timezone

    if value is None:
        return "发布时间未知"
    return value.replace(tzinfo=timezone.utc).astimezone(timezone(timedelta(hours=8))).strftime("%m-%d %H:%M")


templates.env.filters["publication_time"] = publication_time

PAGE_SIZE = 100


def _optional_int(value: str) -> Optional[int]:
    """把查询参数安全转成 int；非数字返回 None，避免非法输入导致 500。"""
    return int(value) if str(value).isascii() and str(value).isdigit() else None


def _apply_listing_filters(query, *, task_id, show, sort, price_state="all", published_within=None):
    """列表页 / 加载更多 / API 共用的过滤与排序，避免三处 if/elif 语义分叉。

    show 的取值由模板下拉决定；未知值（含 "all"）不追加过滤条件。
    """
    from datetime import datetime, timedelta, timezone

    from goodprice.models import Listing, ListingOffer, WatchTask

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
    if price_state in {"exact", "pending"}:
        exact = select(ListingOffer.id).where(ListingOffer.listing_id == Listing.id,
            ListingOffer.effective_price_state == "exact", ListingOffer.price_valid_until > datetime.now(timezone.utc),
            ListingOffer.price_task_version == version).correlate(Listing).exists()
        query = query.filter(exact if price_state == "exact" else ~exact)
    valid = and_(Listing.offer_verified_until > datetime.now(timezone.utc),
                 Listing.offer_price_cents.is_not(None), Listing.offer_task_version == version)
    if sort == "published":
        return query.order_by(Listing.published_at.desc().nullslast(), Listing.first_seen_at.desc(), Listing.id.desc())
    query = query.order_by(case((valid, 0), else_=1))
    price = case((valid, Listing.offer_price_cents), else_=None)
    if sort == "price_asc":
        return query.order_by(price.asc(), Listing.id.desc())
    if sort == "price_desc":
        return query.order_by(price.desc(), Listing.id.desc())
    if sort == "newest":
        return query.order_by(Listing.first_seen_at.desc())
    return query.order_by(case((valid, Listing.satisfaction), else_=0).desc(), Listing.first_seen_at.desc(), Listing.id.desc())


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


def _login_context(login_session, novnc_port: int = 16080) -> dict:
    if login_session is None:
        return {
            "login_remote": False,
            "login_browser_accessible": False,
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
            "notified": session.query(Notification).filter(Notification.status == "sent").count(),
        }
        recent = (
            session.query(Listing)
            .order_by(Listing.first_seen_at.desc())
            .limit(10)
            .all()
        )
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {"stats": stats, "recent": _present_recent(request, recent), "active": "dashboard"},
    )


def _present_recent(request, rows):
    from goodprice.services.offer_pipeline import present_listings
    return present_listings(rows, request.app.state.session_factory,
        request.app.state.settings_service.get().vision_enabled)


@router.get("/tasks", response_class=HTMLResponse)
def tasks_page(request: Request):
    task_service, settings_service = _services(request)
    tasks = task_service.list_tasks()
    running_ids = request.app.state.guard.running_ids()
    queued_ids = _queued_ids(request)
    just_ran = request.query_params.get("run")
    running, status, items = _progress_context(
        request, just_ran, running_ids=running_ids, queued_ids=queued_ids
    )
    return templates.TemplateResponse(
        request,
        "tasks.html",
        {
            "tasks": tasks,
            "running_ids": running_ids,
            "queued_ids": queued_ids,
            "just_ran": just_ran,
            "running": running,
            "status": status,
            "items": items,
            "active": "tasks",
            "default_interval_minutes": settings_service.get().default_crawl_interval_minutes,
        },
    )


def _queued_ids(request) -> set[int]:
    queue = getattr(request.app.state, "task_queue", None)
    if queue is None:
        return set()
    return set(queue.queued_ids())


def _progress_context(request: Request, just_ran=None, *, running_ids=None, queued_ids=None):
    guard = request.app.state.guard
    if running_ids is None:
        running_ids = guard.running_ids()
    if queued_ids is None:
        queued_ids = _queued_ids(request)
    active = running_ids | queued_ids
    status = None
    if active:
        running = min(active)
        status = "running" if running in running_ids else "queued"
    elif just_ran:
        running = int(just_ran) if str(just_ran).isdigit() else None
        status = "queued"
    else:
        running = None
    items = []
    if running and status == "running":
        with request.app.state.session_factory() as session:
            from goodprice.models import Listing, WatchTask

            task = session.get(WatchTask, running)
            if task and task.last_run_at:
                items = (
                    session.query(Listing)
                    .filter(Listing.first_seen_at >= task.last_run_at)
                    .order_by(Listing.id)
                    .all()
                )
    return running, status, items


@router.get("/tasks/progress")
def tasks_progress(request: Request):
    running, status, items = _progress_context(request)
    return templates.TemplateResponse(
        request, "progress.html", {"running": running, "status": status, "items": items}
    )


@router.get("/notifications", response_class=HTMLResponse)
def notifications_page(request: Request):
    with request.app.state.session_factory() as session:
        from goodprice.models import Listing, Notification

        rows = (
            session.query(Notification, Listing)
            .outerjoin(Listing, Listing.id == Notification.listing_id)
            .order_by(Notification.id.desc())
            .limit(200)
            .all()
        )
    return templates.TemplateResponse(
        request, "notifications.html", {"rows": rows, "active": "notifications"}
    )


@router.post("/notifications/delete-batch")
def delete_notifications_batch(request: Request, ids: list[int] = Form(...)):
    _delete_notification_history(request, ids)
    return RedirectResponse("/notifications", status_code=303)


@router.post("/notifications/{notification_id}/delete")
def delete_notification(request: Request, notification_id: int):
    _delete_notification_history(request, [notification_id])
    return RedirectResponse("/notifications", status_code=303)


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
                raise HTTPException(409, "该通知正在投递，无法撤回；请等待结果后操作")
            if row and row.state != "sent":
                pending.append(row)
        for row in pending:
            row.state = "cancelled_manual"
        for history in rows:
            session.delete(history)
        session.commit()


@router.post("/notifications/deliveries/{delivery_id}/retry")
def retry_notification(request: Request, delivery_id: int, confirm: str = Form("")):
    from datetime import datetime, timezone

    from goodprice.models import NotificationDelivery
    with request.app.state.session_factory() as session:
        row = session.get(NotificationDelivery, delivery_id)
        if row is None:
            raise HTTPException(404, "通知投递不存在")
        if row.state == "uncertain" and confirm != "1":
            raise HTTPException(422, "投递结果未知，核验后重试可能重复，请明确确认")
        if row.state in {"sent", "sending", "cancelled_manual"}:
            raise HTTPException(409, "当前状态不能重试")
    controller = request.app.state.coordinator
    controller.pipeline.delivery.queue_retry(delivery_id, datetime.now(timezone.utc))
    controller.wake()
    return RedirectResponse("/notifications", status_code=303)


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


@router.post("/tasks")
def create_task_form(
    request: Request,
    target_variant: str = Form(""),
    notify_pending_price: Optional[int] = Form(None),
    keyword: str = Form(...),
    name: str = Form(""),
    max_price: float = Form(0),
    min_price: float = Form(0),
    exclude_words: str = Form(""),
    condition_requirement: str = Form(""),
    min_condition_score: int = Form(0),
    interval_minutes: int | None = Form(None),
    fetch_detail: Optional[int] = Form(None),
    enabled: Optional[int] = Form(None),
):
    task_service, _ = _services(request)
    try:
        task_service.create_task(
            {
                "target_variant": target_variant,
                "notify_pending_price": bool(notify_pending_price),
                "keyword": keyword,
                "name": name,
                "max_price": max_price,
                "min_price": min_price,
                "exclude_words": exclude_words,
                "condition_requirement": condition_requirement,
                "min_condition_score": min_condition_score,
                "interval_minutes": interval_minutes,
                "fetch_detail": bool(fetch_detail),
                "enabled": bool(enabled),
            }
        )
    except ValueError as exc:
        return RedirectResponse(
            "/tasks?" + urlencode({"toast": str(exc)}), status_code=303
        )
    request.app.state.sync_scheduler()
    return RedirectResponse("/tasks", status_code=303)


@router.get("/tasks/{task_id}/edit", response_class=HTMLResponse)
def edit_task_page(request: Request, task_id: int):
    return RedirectResponse(f"/tasks/{task_id}", status_code=303)


@router.get("/tasks/{task_id}", response_class=HTMLResponse)
def task_detail_page(request: Request, task_id: int):
    task_service, _ = _services(request)
    task = task_service.get_task(task_id)
    if task is None:
        return RedirectResponse("/tasks", status_code=303)
    running_ids = request.app.state.guard.running_ids()
    queued_ids = _queued_ids(request)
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
            .order_by(Listing.first_seen_at.desc())
            .limit(10)
            .all()
        )
    return templates.TemplateResponse(
        request,
        "tasks_detail.html",
        {
            "task": task,
            "stats": stats,
            "recent": recent,
            "running_ids": running_ids,
            "queued_ids": queued_ids,
            "active": "tasks",
        },
    )


@router.post("/tasks/{task_id}/edit")
def edit_task_form(
    request: Request,
    task_id: int,
    target_variant: str = Form(""),
    notify_pending_price: Optional[int] = Form(None),
    keyword: str = Form(...),
    name: str = Form(""),
    max_price: float = Form(0),
    min_price: float = Form(0),
    exclude_words: str = Form(""),
    condition_requirement: str = Form(""),
    min_condition_score: int = Form(0),
    interval_minutes: int = Form(20),
    fetch_detail: Optional[int] = Form(None),
    enabled: Optional[int] = Form(None),
):
    task_service, _ = _services(request)
    try:
        task_service.update_task(
            task_id,
            {
                "target_variant": target_variant,
                "notify_pending_price": bool(notify_pending_price),
                "keyword": keyword,
                "name": name,
                "max_price": max_price,
                "min_price": min_price,
                "exclude_words": exclude_words,
                "condition_requirement": condition_requirement,
                "min_condition_score": min_condition_score,
                "interval_minutes": interval_minutes,
                "fetch_detail": bool(fetch_detail),
                "enabled": bool(enabled),
            },
        )
    except ValueError as exc:
        return RedirectResponse(
            f"/tasks/{task_id}?" + urlencode({"toast": str(exc)}), status_code=303
        )
    request.app.state.sync_scheduler()
    return RedirectResponse("/tasks", status_code=303)


@router.post("/tasks/{task_id}/toggle")
def toggle_task(request: Request, task_id: int):
    task_service, _ = _services(request)
    task_service.toggle_task(task_id)
    request.app.state.sync_scheduler()
    return RedirectResponse("/tasks", status_code=303)


@router.post("/tasks/{task_id}/run")
def run_task(request: Request, task_id: int):
    from fastapi import HTTPException
    task = request.app.state.task_service.get_task(task_id)
    if task is None:
        raise HTTPException(404, "任务不存在")
    if not task.enabled:
        raise HTTPException(409, "任务已停用，请先启用后执行")
    queued = request.app.state.run_job(task_id)
    if queued is False:
        return RedirectResponse("/tasks?" + urlencode({"toast": "任务已在队列中，无需重复提交"}), status_code=303)
    return RedirectResponse(f"/tasks?run={task_id}", status_code=303)


@router.post("/tasks/{task_id}/delete")
def delete_task(request: Request, task_id: int):
    task_service, _ = _services(request)
    task_service.delete_task(task_id)
    request.app.state.sync_scheduler()
    return RedirectResponse("/tasks", status_code=303)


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
    offset = min(10000, max(0, offset))
    with request.app.state.session_factory() as session:
        from goodprice.models import Listing, WatchTask

        query = session.query(Listing)
        tasks = session.query(WatchTask).order_by(WatchTask.id).all()
        task_id_int = task_id
        query = _apply_listing_filters(query, task_id=task_id_int, show=show, sort=sort,
            price_state=context.price_state, published_within=context.published_within)
        query = query.offset(offset)
        listings = query.limit(context.loaded).all()
        from goodprice.services.offer_pipeline import present_listings

        listings = present_listings(listings, request.app.state.session_factory,
                                    request.app.state.settings_service.get().vision_enabled)
        notify_counts = _notify_counts(session, listings)
        more = len(listings) >= context.loaded and context.loaded < 1000
    partial_url = context.url() + "&partial=1"
    return_to = context.url()
    if partial:
        return templates.TemplateResponse(
            request,
            "listings_grid.html",
            {"listings": listings, "notify_counts": notify_counts, "return_to": return_to},
        )
    running_ids = request.app.state.guard.running_ids()
    return templates.TemplateResponse(
        request,
        "listings.html",
        {
            "listings": listings,
            "tasks": tasks,
            "running_ids": running_ids,
            "task_id": task_id,
            "sort": sort,
            "show": show,
            "price_state": context.price_state,
            "published_within": context.published_within,
            "partial_url": partial_url,
            "notify_counts": notify_counts,
            "more": more,
            "return_to": return_to,
            "load_more_url": context.url("/listings/more") + f"&offset={offset + len(listings)}",
            "load_more_fallback": ListContext(context.task_id, show, sort, context.price_state,
                min(1000, context.loaded + PAGE_SIZE), context.published_within).url(),
            "active": "listings",
        },
    )


def _notify_counts(session, listings) -> dict[int, int]:
    from goodprice.models import Notification

    if not listings:
        return {}
    rows = (
        session.query(Notification.listing_id, func.count(Notification.id))
        .filter(
            Notification.listing_id.in_([item.id for item in listings]),
            Notification.status == "sent",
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
    with request.app.state.session_factory() as session:
        from goodprice.models import Listing

        query = session.query(Listing)
        task_id_int = task_id
        query = _apply_listing_filters(query, task_id=task_id_int, show=show, sort=sort,
            price_state=context.price_state, published_within=context.published_within)
        listings = query.offset(offset).limit(min(PAGE_SIZE, 1000-offset)).all()
        from goodprice.services.offer_pipeline import present_listings

        listings = present_listings(listings, request.app.state.session_factory,
                                    request.app.state.settings_service.get().vision_enabled)
        notify_counts = _notify_counts(session, listings)
    loaded = min(1000, max(100, offset + len(listings)))
    current = ListContext(task_id, show, sort, context.price_state, loaded, context.published_within)
    response = templates.TemplateResponse(request, "listings_more.html", {
        "listings": listings, "notify_counts": notify_counts, "return_to": current.url(),
        "more": len(listings) == PAGE_SIZE and loaded < 1000,
        "load_more_url": current.url("/listings/more") + f"&offset={loaded}",
        "load_more_fallback": ListContext(task_id, show, sort, context.price_state,
            min(1000, loaded + PAGE_SIZE), context.published_within).url()})
    response.headers["HX-Replace-Url"] = current.url()
    return response


@router.get("/listings/{listing_id}", response_class=HTMLResponse)
def listing_detail_page(request: Request, listing_id: int):
    from datetime import datetime as dt
    from datetime import timezone

    from goodprice.services.offer_pipeline import OfferPipeline, present_listings

    with request.app.state.session_factory() as session:
        from goodprice.models import Listing, Notification, PriceSnapshot

        listing = session.get(Listing, listing_id)
        if listing is None:
            return RedirectResponse("/listings", status_code=303)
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
        notify_count = sum(1 for n in notifications if n.status == "sent")
        first_price = snapshots[0].price if snapshots else listing.price
        from goodprice.services.satisfaction import (
            DROP_PCT_DISPLAY_THRESHOLD,
            drop_pct_from_snapshots,
        )

        drop_pct = drop_pct_from_snapshots(listing)
    return templates.TemplateResponse(
        request,
        "listings_detail.html",
        {
            "listing": present_listings([listing], request.app.state.session_factory,
                                         request.app.state.settings_service.get().vision_enabled)[0],
            "snapshots": snapshots,
            "notifications": notifications,
            "notify_count": notify_count,
            "first_price": first_price,
            "drop_pct": drop_pct,
            "drop_pct_threshold": DROP_PCT_DISPLAY_THRESHOLD,
            "offers": OfferPipeline(request.app.state.session_factory).snapshot(listing_id, dt.now(timezone.utc)),
            "media_assets": public_assets(request, listing_id),
            "return_to": safe_return_to(request.query_params.get("return_to"), "/listings"),
            "active": "listings",
        },
    )


@router.post("/listings/{listing_id}/reanalyze")
def reanalyze_listing(request: Request, listing_id: int):
    from fastapi import HTTPException
    with request.app.state.session_factory() as session:
        from goodprice.models import Listing, WatchTask
        listing = session.get(Listing, listing_id)
        if listing is None:
            raise HTTPException(404, "商品不存在")
        task = session.get(WatchTask, listing.task_id) if listing.task_id else None
        if task is None or not task.enabled:
            raise HTTPException(409, "原任务已删除或停用，请先检查任务状态")
    accepted = request.app.state.run_reanalyze(listing_id)
    if accepted is False:
        raise HTTPException(429, "重评队列暂满，请稍后重试")
    return RedirectResponse(f"/listings/{listing_id}?" + urlencode({"toast": "已提交重新分析",
        "return_to": safe_return_to(request.query_params.get("return_to"), "/listings")}), status_code=303)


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
        if row:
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
            return
        if seller and listing.seller_uid:
            s = (
                session.query(Seller)
                .filter_by(platform=listing.platform, seller_uid=listing.seller_uid)
                .first()
            )
            if s is None:
                s = Seller(platform=listing.platform, seller_uid=listing.seller_uid)
                session.add(s)
            s.blocked = blocked
            session.query(Listing).filter(
                Listing.platform == listing.platform,
                Listing.seller_uid == listing.seller_uid,
            ).update({Listing.blocked: blocked})
        else:
            listing.blocked = blocked
        session.commit()


@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    return render_settings(request)


def render_settings(request, overrides=None, error=None, status_code=200):
    from goodprice.resources import detect_resources, recommend_profile
    from goodprice.web.resource_routes import RESOURCE_LABELS, effective_resources
    resource_snapshot = detect_resources()
    _, settings_service = _services(request)
    settings = settings_service.get()
    login_session = getattr(request.app.state, "login_session", None)
    login_status, login_message = (
        login_session.status() if login_session else ("idle", "")
    )
    return templates.TemplateResponse(
        request,
        "settings.html",
        {
            "settings": settings.model_dump() | (overrides or {}),
            "settings_error": error,
            "resource_snapshot": resource_snapshot,
            "resource_recommendation": recommend_profile(resource_snapshot),
            "resource_labels": RESOURCE_LABELS,
            "resource_effective": effective_resources(request),
            "media_capabilities": capabilities(settings),
            "media_fields": [name for name in type(settings).model_fields if name.startswith("media_")],
            "media_labels": MEDIA_LABELS,
            "login_status": login_status,
            "login_message": login_message,
            **_login_context(login_session, settings.novnc_port),
            "active": "settings",
        }, status_code=status_code,
    )


@router.post("/settings/login")
def settings_login(request: Request):
    login_session = getattr(request.app.state, "login_session", None)
    if not login_session:
        return RedirectResponse(
            "/settings?" + urlencode({"toast": "登录功能不可用"}), status_code=303
        )
    login_context = _login_context(login_session)
    if not login_context["login_browser_accessible"]:
        return RedirectResponse(
            "/settings?" + urlencode({"toast": login_context["login_unavailable_reason"]}),
            status_code=303,
        )
    login_session.start()
    return RedirectResponse("/settings?toast=已启动登录浏览器，请完成登录", status_code=303)


@router.get("/settings/login-status")
def settings_login_status(request: Request):
    login_session = getattr(request.app.state, "login_session", None)
    login_status, login_message = (
        login_session.status() if login_session else ("idle", "")
    )
    return templates.TemplateResponse(
        request,
        "login_status.html",
        {
            "login_status": login_status,
            "login_message": login_message,
            **_login_context(
                login_session, request.app.state.settings_service.get().novnc_port
            ),
        },
    )


@router.post("/settings")
async def save_settings(request: Request):
    from fastapi import HTTPException
    from pydantic import ValidationError

    from goodprice.config import SECRET_FIELDS, Settings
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
    for field in SECRET_FIELDS:
        if values.get(field) == "":
            values.pop(field)  # 留空 = 保持原值
    try:
        runtime = settings_service.set_many(values)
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

    settings = request.app.state.settings_service.get()
    notifier = build_channel(channel, settings)
    if notifier is None:
        raise HTTPException(status_code=404, detail="未知通知渠道")
    if not notifier.enabled:
        return RedirectResponse(
            "/settings?" + urlencode({"toast": "该通知渠道尚未配置"}), status_code=303
        )
    try:
        notifier.send(
            NotificationMessage(
                title="second-eye 测试通知",
                content=f"{channel} 通知链路测试成功。",
            )
        )
    except Exception:
        logger.exception("测试通知[%s]发送失败", channel)
        return RedirectResponse(
            "/settings?" + urlencode({"toast": "发送失败，请查看容器日志"}), status_code=303
        )
    return RedirectResponse(
        "/settings?" + urlencode({"toast": f"{channel} 测试发送成功"}), status_code=303
    )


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
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https"):
        raise ValueError("仅支持 http/https 地址")
    host = parts.hostname
    if not host:
        raise ValueError("地址缺少主机名")
    if host.lower() in {"metadata.google.internal", "metadata", "instance-data"}:
        raise ValueError("禁止访问云元数据地址")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except OSError:
        infos = []
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            raise ValueError("禁止访问链路本地或保留地址")
    return value


@router.post("/settings/test-llm")
async def test_llm_endpoint(request: Request):
    import time

    from fastapi.responses import JSONResponse

    from goodprice.analysis.llm import LLMClient

    try:
        body = await request.json()
    except Exception as exc:
        logger.debug("测试端点请求体解析失败，按空处理: %s", exc)
        body = {}
    settings = request.app.state.settings_service.get()

    try:
        base_url = _safe_test_url(body.get("base_url") or settings.llm_base_url or "")
    except ValueError as exc:
        return JSONResponse({"ok": False, "msg": f"地址不合法：{exc}"}, status_code=200)
    api_key = (body.get("api_key") or settings.llm_api_key or "").strip()
    model = (body.get("model") or settings.llm_model or "").strip()
    api_format = (body.get("api_format") or settings.llm_api_format or "chat_completions").strip()

    if not base_url:
        return JSONResponse({"ok": False, "msg": "LLM Base URL 未配置"}, status_code=200)

    t0 = time.time()
    try:
        client = LLMClient(
            base_url=base_url,
            api_key=api_key,
            model=model,
            api_format=api_format,
            timeout=10.0,
            retry_delay=0,
        )
        payload = {"messages": [{"role": "user", "content": "hello"}], "model": model}
        client.complete(payload, parser=lambda s: s)
        ms = int((time.time() - t0) * 1000)
        return JSONResponse({"ok": True, "msg": f"连接成功！耗时 {ms}ms"})
    except Exception as exc:
        return JSONResponse({"ok": False, "msg": f"连接失败: {str(exc)[:120]}"}, status_code=200)


@router.post("/settings/test-vision")
async def test_vision_endpoint(request: Request):
    import time

    from fastapi.responses import JSONResponse

    from goodprice.analysis.llm import LLMClient

    try:
        body = await request.json()
    except Exception as exc:
        logger.debug("测试端点请求体解析失败，按空处理: %s", exc)
        body = {}
    settings = request.app.state.settings_service.get()

    try:
        base_url = _safe_test_url(body.get("base_url") or settings.vision_base_url or "")
    except ValueError as exc:
        return JSONResponse({"ok": False, "msg": f"地址不合法：{exc}"}, status_code=200)
    api_key = (body.get("api_key") or settings.vision_api_key or "").strip()
    model = (body.get("model") or settings.vision_model or "").strip()
    api_format = (body.get("api_format") or settings.vision_api_format or "chat_completions").strip()

    if not base_url:
        return JSONResponse({"ok": False, "msg": "Vision Base URL 未配置"}, status_code=200)

    t0 = time.time()
    try:
        client = LLMClient(
            base_url=base_url,
            api_key=api_key,
            model=model,
            api_format=api_format,
            timeout=10.0,
            retry_delay=0,
        )
        payload = {"messages": [{"role": "user", "content": "hello"}], "model": model}
        client.complete(payload, parser=lambda s: s)
        ms = int((time.time() - t0) * 1000)
        return JSONResponse({"ok": True, "msg": f"视觉模型连通成功！耗时 {ms}ms"})
    except Exception as exc:
        return JSONResponse({"ok": False, "msg": f"视觉连接失败: {str(exc)[:120]}"}, status_code=200)


@router.post("/settings/test-jev")
async def test_jev_endpoint(request: Request):
    import time

    from fastapi.responses import JSONResponse

    try:
        body = await request.json()
    except Exception as exc:
        logger.debug("测试端点请求体解析失败，按空处理: %s", exc)
        body = {}
    settings = request.app.state.settings_service.get()

    backend = (body.get("backend") or settings.jev_backend or "adapter").strip()
    api_key = (body.get("api_key") or settings.jev_api_key or "").strip()

    t0 = time.time()
    try:
        if backend == "typesafe":
            if not api_key:
                return JSONResponse({"ok": False, "msg": "TypeSafe API Key 未配置"}, status_code=200)
            from goodprice.analysis.jev_typesafe import TypeSafeJudger

            judger = TypeSafeJudger(api_key=api_key, auto_threshold=0.85)
            verdict = judger.analyze_requirement(
                title="测试商品", description="成色完好", requirement="完好"
            )
            ms = int((time.time() - t0) * 1000)
            return JSONResponse({
                "ok": True,
                "msg": f"TypeSafe 官方云连接成功！置信度 {verdict.confidence:.2f} (耗时 {ms}ms)",
            })
        else:
            # adapter 复用 LLM
            from goodprice.analysis.judge import JevJudger
            from goodprice.analysis.llm import LLMClient

            if not settings.llm_base_url:
                return JSONResponse({"ok": False, "msg": "主文本 LLM 未配置"}, status_code=200)
            llm = LLMClient(
                base_url=settings.llm_base_url,
                api_key=settings.llm_api_key,
                model=settings.llm_model,
                api_format=settings.llm_api_format,
                timeout=10.0,
                retry_delay=0,
            )
            judger = JevJudger(llm=llm, auto_threshold=0.85)
            res = judger.analyze_requirement(
                title="测试商品", description="成色完好", requirement="完好"
            )
            ms = int((time.time() - t0) * 1000)
            return JSONResponse({
                "ok": True,
                "msg": f"Adapter 后端连通成功！置信度 {res.confidence:.2f} (耗时 {ms}ms)",
            })
    except Exception as exc:
        return JSONResponse({"ok": False, "msg": f"Jev 测试失败: {str(exc)[:120]}"}, status_code=200)


@router.get("/api/tasks")
def api_list_tasks(request: Request):
    task_service, _ = _services(request)
    return [_task_dict(t) for t in task_service.list_tasks()]


@router.post("/api/tasks")
def api_create_task(request: Request, data: TaskCreate):
    task_service, _ = _services(request)
    task = task_service.create_task(data.model_dump(exclude_none=True))
    request.app.state.sync_scheduler()
    return _task_dict(task)


@router.put("/api/tasks/{task_id}")
def api_update_task(request: Request, task_id: int, data: TaskCreate):
    from fastapi import HTTPException

    task_service, _ = _services(request)
    task = task_service.update_task(task_id, data.model_dump(exclude_none=True))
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
        task_id_int = _optional_int(task_id)
        context = ListContext.from_query(request.query_params)
        query = _apply_listing_filters(query, task_id=task_id_int, show=show, sort=sort,
            price_state=price_state, published_within=context.published_within)
        rows = query.offset(offset).limit(PAGE_SIZE).all()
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
