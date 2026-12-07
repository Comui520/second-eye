from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from goodprice.models import Notification, NotificationDelivery

STATUS_LABELS = {
    "pending": "等待发送",
    "retry_requested": "等待重试",
    "sending": "正在发送",
    "sent": "已发送",
    "failed": "发送失败",
    "uncertain": "结果未知",
    "awaiting_revalidation": "等待核验商品信息",
    "cancelled": "已取消",
    "cancelled_manual": "已手动取消",
    "superseded": "商品信息已更新",
    "skipped": "已跳过",
}
CHANNEL_LABELS = {
    "log": "本地日志",
    "serverchan": "Server酱",
    "wecom_robot": "企业微信群机器人",
    "feishu": "飞书机器人",
    "gotify": "Gotify",
}
STATUS_DETAILS = {
    "failed": "请检查通知渠道设置。",
    "uncertain": "请到通知渠道核对是否收到此消息。",
    "awaiting_revalidation": "请等待任务更新商品价格或规格。",
    "cancelled": "请检查监控任务和商品状态。",
    "superseded": "请查看最新的商品信息。",
}
RETRYABLE_STATUSES = frozenset({"failed", "uncertain", "awaiting_revalidation", "cancelled", "superseded"})


@dataclass(frozen=True)
class NotificationView:
    status: str
    status_label: str
    channel_label: str
    detail: str | None
    delivery_id: int | None

    @property
    def retryable(self) -> bool:
        return self.delivery_id is not None and self.status in RETRYABLE_STATUSES

    @property
    def deletable(self) -> bool:
        return self.status != "sending"


def present_notifications(session: Session, histories: Iterable[Notification]) -> dict[int, NotificationView]:
    histories = list(histories)
    delivery_ids = {
        row.id: delivery_id
        for row in histories
        if (delivery_id := (row.event_context or {}).get("delivery_id")) is not None
    }
    states = dict(session.execute(
        select(NotificationDelivery.id, NotificationDelivery.state)
        .where(NotificationDelivery.id.in_(delivery_ids.values()))
    ).tuples().all()) if delivery_ids else {}

    views = {}
    for row in histories:
        delivery_id = delivery_ids.get(row.id)
        status = states.get(delivery_id, row.status)
        status_label = STATUS_LABELS.get(status, "状态未知")
        if status == "sent" and row.channel == "log":
            status_label = "已记录"
        # Legacy delivery failures can contain a raw provider response or URL.
        detail = STATUS_DETAILS.get(status)
        if status == "uncertain" and delivery_id in states:
            detail = "重试可能重复发送，请先到通知渠道核对。"
        elif status == "failed" and row.detail == "渠道明确拒绝请求":
            detail = "渠道拒绝了请求，请检查通知渠道设置。"
        views[row.id] = NotificationView(
            status, status_label, CHANNEL_LABELS.get(row.channel, "未知渠道"), detail,
            delivery_id if delivery_id in states else None,
        )
    return views
