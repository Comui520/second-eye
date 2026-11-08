from __future__ import annotations

import math
from typing import Callable, Optional

from goodprice.constants import SCORE_MAX
from goodprice.models import Listing, Notification, WatchTask


def normalize_task_data(data: dict, default_interval_minutes: int = 20) -> dict:
    """Validate and normalize task input before it reaches the database."""
    keyword = str(data.get("keyword") or "").strip()
    if not keyword:
        raise ValueError("关键词不能为空")

    def number(name: str) -> float:
        value = float(data.get(name) or 0)
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"{name} 必须是非负的有限数字")
        return value

    min_price = number("min_price")
    max_price = number("max_price")
    if max_price and min_price > max_price:
        raise ValueError("最低价不能高于最高价")

    try:
        score_value = data.get("min_condition_score", 0)
        interval_value = data.get("interval_minutes", default_interval_minutes)
        min_condition_score = int(0 if score_value in (None, "") else score_value)
        interval_minutes = int(default_interval_minutes if interval_value in (None, "") else interval_value)
    except (TypeError, ValueError) as exc:
        raise ValueError("品相分数和抓取间隔必须是整数") from exc
    if not 0 <= min_condition_score <= SCORE_MAX:
        raise ValueError(f"最低品相分必须在 0 到 {SCORE_MAX} 之间")
    if interval_minutes < 1:
        raise ValueError("抓取间隔不能小于 1 分钟")

    return {
        **data,
        "keyword": keyword,
        "name": str(data.get("name") or "").strip(),
        "max_price": max_price,
        "min_price": min_price,
        "exclude_words": str(data.get("exclude_words") or "").strip(),
        "condition_requirement": str(data.get("condition_requirement") or "").strip(),
        "min_condition_score": min_condition_score,
        "platform": str(data.get("platform") or "xianyu").strip() or "xianyu",
        "interval_minutes": interval_minutes,
        "fetch_detail": bool(data.get("fetch_detail", True)),
        "target_variant": str(data.get("target_variant") or "").strip(),
        "notify_pending_price": bool(data.get("notify_pending_price", False)),
        "enabled": bool(data.get("enabled", True)),
    }


# 任务可编辑字段的唯一清单：创建、更新、API 序列化共用，避免多处平行维护而脱节。
TASK_FIELDS: tuple[str, ...] = (
    "name",
    "keyword",
    "max_price",
    "min_price",
    "exclude_words",
    "condition_requirement",
    "min_condition_score",
    "platform",
    "interval_minutes",
    "fetch_detail",
    "target_variant",
    "notify_pending_price",
    "enabled",
)


def task_to_dict(task) -> dict:
    """任务 API 输出：可编辑字段由 TASK_FIELDS 派生，杜绝与表单/创建参数脱节。"""
    data = {field: getattr(task, field) for field in TASK_FIELDS}
    data.update(
        {
            "id": task.id,
            "last_run_at": task.last_run_at.isoformat() if task.last_run_at else None,
            "last_error": task.last_error,
            "last_run_count": task.last_run_count,
        }
    )
    return data


class TaskService:
    def __init__(self, session_factory, default_interval_minutes: int | Callable[[], int] = 20):
        self._session_factory = session_factory
        self._default_interval_minutes = default_interval_minutes

    def list_tasks(self) -> list[WatchTask]:
        with self._session_factory() as session:
            return session.query(WatchTask).order_by(WatchTask.id).all()

    def get_task(self, task_id: int) -> Optional[WatchTask]:
        with self._session_factory() as session:
            return session.get(WatchTask, task_id)

    def create_task(self, data: dict) -> WatchTask:
        default = self._default_interval_minutes
        values = normalize_task_data(data, default() if callable(default) else default)
        task = WatchTask(**{field: values[field] for field in TASK_FIELDS})
        with self._session_factory() as session:
            session.add(task)
            session.commit()
            session.refresh(task)
            return task

    def toggle_task(self, task_id: int) -> Optional[WatchTask]:
        from goodprice.execution.store import invalidate_in_session
        with self._session_factory() as session:
            task = session.get(WatchTask, task_id)
            if task:
                task.enabled = not task.enabled
                task.version += 1
                invalidate_in_session(session, task_id)
                session.commit()
                session.refresh(task)
            return task

    def delete_task(self, task_id: int) -> bool:
        from goodprice.execution.store import invalidate_in_session
        with self._session_factory() as session:
            task = session.get(WatchTask, task_id)
            if not task:
                return False
            invalidate_in_session(session, task_id)
            session.query(Listing).filter_by(task_id=task_id).update({"task_id": None})
            session.query(Notification).filter_by(task_id=task_id).update({"task_id": None})
            session.delete(task)
            session.commit()
            return True

    def enabled_tasks(self) -> list[WatchTask]:
        with self._session_factory() as session:
            return session.query(WatchTask).filter(WatchTask.enabled.is_(True)).all()

    def update_task(self, task_id: int, data: dict) -> Optional[WatchTask]:
        from goodprice.execution.store import invalidate_in_session
        with self._session_factory() as session:
            task = session.get(WatchTask, task_id)
            if not task:
                return None
            values = normalize_task_data(
                {**{field: getattr(task, field) for field in TASK_FIELDS}, **data}
            )
            for field in TASK_FIELDS:
                if getattr(task, field) != values[field]:
                    task.version += 1
                    invalidate_in_session(session, task_id)
                    break
            for field in TASK_FIELDS:
                setattr(task, field, values[field])
            session.commit()
            session.refresh(task)
            return task
