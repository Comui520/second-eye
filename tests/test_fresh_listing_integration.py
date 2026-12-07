from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from goodprice.crawler.base import ListingData
from goodprice.execution.pipeline import Pipeline
from goodprice.main import build_app
from goodprice.models import Listing, TaskRun
from goodprice.services.crawl_service import CrawlService
from goodprice.services.settings_service import SettingsService
from goodprice.services.task_service import TaskService


def test_new_tasks_follow_configured_interval_without_changing_existing_tasks(session_factory, base_settings):
    app = build_app(base_settings, session_factory, with_scheduler=False)
    client = TestClient(app)
    app.state.settings_service.set_many({"default_crawl_interval_minutes": "7"})
    created = client.post("/api/tasks", json={"keyword": "fresh", "enabled": False})
    assert created.status_code == 200
    assert created.json()["interval_minutes"] == 7
    assert 'name="interval_minutes" type="number" min="1" value="7"' in client.get("/tasks").text
    app.state.settings_service.set_many({"default_crawl_interval_minutes": "9"})
    assert client.get("/api/tasks").json()[0]["interval_minutes"] == 7
    changed = client.put(f'/api/tasks/{created.json()["id"]}', json={"keyword": "renamed", "enabled": False})
    assert changed.json()["interval_minutes"] == 7


def test_cookie_renewal_cannot_replace_a_newer_login(session_factory, base_settings):
    settings = SettingsService(session_factory, base_settings)
    settings.set_many({"xianyu_cookie": "unb=old; _m_h5_tk=old_123"})
    assert settings.replace_cookie("unb=old; _m_h5_tk=old_123", "unb=old; _m_h5_tk=fresh_456")
    settings.set_many({"xianyu_cookie": "unb=new-login"})
    assert not settings.replace_cookie("unb=old; _m_h5_tk=fresh_456", "unb=old; _m_h5_tk=late_789")
    assert settings.get().xianyu_cookie == "unb=new-login"


def test_existing_listing_gets_missing_publication_time_without_moving_known_time(session_factory):
    task = TaskService(session_factory).create_task({"keyword": "fresh"})
    crawl = CrawlService(session_factory, None, None, None, [], SettingsService(session_factory))
    first = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=2)
    with session_factory() as session:
        row, _ = crawl._upsert_listing(session, task, ListingData("one", "fresh", 100, "https://example.invalid"))
        session.commit()
        updated = ListingData("one", "fresh", 100, "https://example.invalid", published_at=first)
        crawl._upsert_listing(session, task, updated)
        session.commit()
        assert row.published_at == first
        updated.published_at = first + timedelta(minutes=1)
        crawl._upsert_listing(session, task, updated)
        session.commit()
        assert row.published_at == first


def test_ten_minute_filter_uses_publication_time_and_keeps_return_context(session_factory, base_settings):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with session_factory() as session:
        for external_id, published_at in [("fresh", now-timedelta(minutes=2)), ("old", now-timedelta(minutes=30)), ("unknown", None)]:
            session.add(Listing(platform="fixture", external_id=external_id, title=external_id,
                price=100, url="https://example.invalid", published_at=published_at))
        session.commit()
    client = TestClient(build_app(base_settings, session_factory, with_scheduler=False))
    url = "/api/listings?show=all&sort=published&published_within=10"
    rows = client.get(url).json()
    assert [row["external_id"] for row in rows] == ["fresh"]
    assert rows[0]["published_at"] and rows[0]["first_seen_at"]
    html = client.get("/listings?show=all&sort=published&published_within=10").text
    assert "published_within%3D10" in html
    from bs4 import BeautifulSoup
    cards = BeautifulSoup(html, "html.parser").select("[data-listing-id]")
    assert len(cards) == 1
    assert "发布时间未知" not in cards[0].get_text()


def test_three_day_filter_keeps_known_recent_items_and_return_context(session_factory, base_settings):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with session_factory() as session:
        for key, published_at in {
            "two-days": now - timedelta(days=2),
            "four-days": now - timedelta(days=4),
            "unknown": None,
        }.items():
            session.add(Listing(platform="fixture", external_id=key, title=key, price=100,
                published_at=published_at, url="https://example.invalid"))
        session.commit()
    client = TestClient(build_app(base_settings, session_factory, with_scheduler=False))
    context = "?show=all&sort=published&published_within=4320"
    assert [row["external_id"] for row in client.get("/api/listings" + context).json()] == ["two-days"]
    html = client.get("/listings" + context).text
    assert 'value="4320" selected' in html and "published_within%3D4320" in html


@pytest.mark.parametrize("incomplete", [{"truncated": True}, {"window_minutes": 4320}])
def test_partial_search_does_not_mark_previous_hits_unseen(session_factory, base_settings, incomplete):
    task = TaskService(session_factory).create_task({"keyword": "fixture"})
    pipeline = Pipeline(session_factory, SettingsService(session_factory, base_settings))
    with session_factory() as session:
        saved_task = session.get(type(task), task.id)
        old = Listing(platform="xianyu", external_id="old", task_id=task.id,
                      title="old", price=100, url="https://example.invalid", status="active", missed_count=2)
        session.add(old)
        run = TaskRun(task_id=task.id, task_version=task.version, kind="crawl")
        session.add(run)
        session.flush()
        pipeline._search(session, run, saved_task, {"items": [], "search_info": incomplete}, base_settings)
        assert (old.status, old.missed_count) == ("active", 2)
        pipeline._search(session, run, saved_task, {"items": [], "search_info": {}}, base_settings)
        assert (old.status, old.missed_count) == ("unseen", 3)


def test_newly_discovered_candidate_gets_detail_before_carried_backlog(session_factory, base_settings):
    task = TaskService(session_factory).create_task({"keyword": "fixture"})
    settings = base_settings.model_copy(update={"execution_run_details": 1})
    pipeline = Pipeline(session_factory, SettingsService(session_factory, settings))
    with session_factory() as session:
        old = Listing(platform="xianyu", external_id="old", task_id=task.id,
            title="old", price=100, url="https://example.invalid")
        session.add(old)
        session.flush()
        run = TaskRun(task_id=task.id, task_version=task.version, cursor={"remaining_ids": [old.id]})
        session.add(run)
        session.flush()
        result = pipeline._search(session, run, task, {"items": [
            {"external_id": "old", "title": "old", "price": 100, "url": "https://example.invalid"},
            {"external_id": "new", "title": "new", "price": 100, "url": "https://example.invalid"},
        ]}, settings)
        fresh = session.query(Listing).filter_by(external_id="new").one()
        assert result["next"][0]["payload"]["listing_id"] == fresh.id
        assert old.id in run.cursor["remaining_ids"]
