from datetime import datetime, timedelta, timezone

import pytest

NOW = datetime(2026, 11, 8, 4, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("value, expected", [
    (1794110340, datetime(2026, 11, 8, 3, 59)),
    ("1794110340000", datetime(2026, 11, 8, 3, 59)),
    ("2026-11-08T11:59:00+08:00", datetime(2026, 11, 8, 3, 59)),
    ("2026-11-08 11:59:00", datetime(2026, 11, 8, 3, 59)),
    ("1分钟前发布", datetime(2026, 11, 8, 3, 59)),
    ("刚刚发布", datetime(2026, 11, 8, 4, 0)),
    ("2小时前", datetime(2026, 11, 8, 2, 0)),
    ("昨天", datetime(2026, 11, 7, 4, 0)),
    (None, None), ("未知", None), ("", None), (0, None),
    (True, None), (float("nan"), None), ("999999999999999999999", None),
])
def test_publication_time_has_utc_naive_value_or_stays_unknown(value, expected):
    from goodprice.crawler.publication import parse_publication_time

    assert parse_publication_time(value, NOW) == expected


def test_relative_time_uses_injected_utc_naive_clock():
    from goodprice.crawler.publication import parse_publication_time

    assert parse_publication_time("5分钟前", NOW.replace(tzinfo=None)) == (
        NOW - timedelta(minutes=5)).replace(tzinfo=None)
