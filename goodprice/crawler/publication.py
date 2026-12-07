"""Publication times are stored as UTC-naive datetimes, independently of discovery."""
import math
import re
from datetime import datetime, timedelta, timezone

CHINA_TIME = timezone(timedelta(hours=8))
THREE_DAYS_MINUTES = 3 * 24 * 60
RELATIVE_UNITS = {"秒": 1, "分钟": 60, "小时": 3600, "天": 86400}


def parse_publication_time(value, now: datetime | None = None) -> datetime | None:
    if value is None or isinstance(value, bool):
        return None
    current = now or datetime.now(timezone.utc)
    current = current.replace(tzinfo=timezone.utc) if current.tzinfo is None else current.astimezone(timezone.utc)
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if not text:
            return None
        if re.fullmatch(r"\d+(?:\.\d+)?", text):
            try:
                timestamp = float(text)
                if not math.isfinite(timestamp) or timestamp <= 0:
                    return None
                if timestamp >= 10**11:
                    timestamp /= 1000
                parsed = datetime.fromtimestamp(timestamp, timezone.utc)
            except (ValueError, OverflowError, OSError):
                return None
        elif text.startswith("刚刚"):
            parsed = current
        elif text == "昨天":
            parsed = current - timedelta(days=1)
        else:
            relative = re.fullmatch(r"(\d+)\s*(秒|分钟|小时|天)前(?:发布)?", text)
            if relative:
                try:
                    parsed = current - timedelta(seconds=int(relative[1]) * RELATIVE_UNITS[relative[2]])
                except OverflowError:
                    return None
            else:
                try:
                    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
                except ValueError:
                    return None
    # Naive dates supplied by the Chinese marketplace are local wall-clock time.
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=CHINA_TIME)
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)
