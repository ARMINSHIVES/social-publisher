"""The scheduler worker: what fires when, the re-check at fire time, and stuck publishes."""
from datetime import timedelta

import pytest

import fakes
from conftest import approve, prepare
from social_publisher import actions, config, db, worker, youtube


def at(hours: float) -> str:
    return config.iso(config.now() + timedelta(hours=hours))


@pytest.fixture(autouse=True)
def clear_inflight():
    worker._inflight.clear()


def test_due_rules(video):
    yt = prepare(video, "youtube", schedule_at=at(10))
    ig_soon = prepare(video, "instagram", schedule_at=config.iso(config.now() + timedelta(minutes=5)))
    ig_later = prepare(video, "instagram", schedule_at=at(5))
    tt_later = prepare(video, "tiktok", schedule_at=at(5))
    for p in (yt, ig_soon, ig_later, tt_later):
        approve(p)
    due = {p["id"] for p in actions.due()}
    # YouTube uploads at once (publishAt); Instagram inside its 10-minute container lead; TikTok only at its time
    assert due == {yt, ig_soon}


def test_unapproved_scheduled_post_never_fires(video):
    prepare(video, "tiktok", schedule_at=at(1))
    assert actions.due(config.now() + timedelta(hours=2)) == []


def test_tick_fires_each_due_post_once(video):
    pid = prepare(video, "youtube", schedule_at=at(3))
    approve(pid)
    started = []
    assert worker.tick(submit=started.append) == [pid]
    assert worker.tick(submit=started.append) == []           # still in flight: not started twice
    assert started == [pid]


def test_fire_publishes_scheduled_tiktok(video, tokens, mock_http, monkeypatch):
    fakes.tiktok_routes(mock_http)
    pid = prepare(video, "tiktok", schedule_at=at(1))
    approve(pid)
    db.update_post(pid, schedule_at=config.iso(config.now() - timedelta(seconds=5)),
                   approved_schedule_at=config.iso(config.now() - timedelta(seconds=5)))
    worker.tick(submit=worker.fire)
    assert db.get_post(pid)["status"] == "sent_to_inbox"


def test_fire_time_recheck_refuses_changed_file(video, tokens, monkeypatch):
    fake = fakes.FakeYouTube()
    monkeypatch.setattr(youtube, "make_http", lambda: fake)
    pid = prepare(video, "youtube", schedule_at=at(4))
    approve(pid)
    with open(video, "ab") as f:
        f.write(b"tampered")
    worker.tick(submit=worker.fire)
    post = db.get_post(pid)
    assert post["status"] == "failed" and "video file changed" in post["error"]
    assert fake.inserted == []


def test_fire_time_recheck_refuses_cap(video, tokens, monkeypatch):
    fake = fakes.FakeYouTube()
    monkeypatch.setattr(youtube, "make_http", lambda: fake)
    pid = prepare(video, "youtube", schedule_at=at(4))
    approve(pid)
    other = prepare(video, "youtube", schedule_at=at(4.5))      # slipped in 30 min later
    approve(other)
    db.update_post(other, status="awaiting_live", live_at=at(4.5))
    worker.fire(pid)
    assert "minimum spacing" in db.get_post(pid)["error"] and fake.inserted == []


def test_instagram_cancel_during_lead_stops_before_media_publish(video, tokens, mock_http, bucket):
    r = fakes.instagram_routes(mock_http, statuses=("FINISHED",))
    when = config.now() + timedelta(minutes=5)
    pid = prepare(video, "instagram", schedule_at=config.iso(when))
    approve(pid)

    def sleep_then_cancel(s):
        actions.cancel(pid)                   # the owner cancels while the worker waits for go-live
    with pytest.raises(Exception, match="cancelled"):
        actions.run(pid, dry_run=False, fire=True, bucket=bucket, sleep=sleep_then_cancel)
    assert r["publish"].call_count == 0 and db.get_post(pid)["status"] == "cancelled"


def test_stuck_publish_becomes_needs_check(video):
    pid = prepare(video, "youtube")
    approve(pid)
    db.update_post(pid, status="publishing", attempt_started_at=at(-2))
    worker.tick(submit=lambda _: None)
    assert db.get_post(pid)["status"] == "needs_check"
