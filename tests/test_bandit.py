"""Reward against the trailing median, Beta updates, weekly discounting, and Thompson sampling picks."""
import math
import random
from contextlib import closing
from datetime import timedelta

import pytest

from social_publisher import bandit, config, db


def make_post(pid: str, platform: str, hours_ago: float, arms: dict, metrics: dict) -> None:
    live = config.now() - timedelta(hours=hours_ago)
    now = config.iso(config.now())
    db.insert_post({"id": pid, "platform": platform, "status": "published", "video_path": "x.mp4",
                    "file_sha256": "0", "probe": {}, "content_hash": "0", "idempotency_key": pid,
                    "platform_id": f"plat-{pid}", "live_at": config.iso(live), "arms": arms, "options": {},
                    "created_at": now, "updated_at": now})
    db.add_snapshot(pid, 30.0, metrics)


def arm(platform, dim, name):
    with closing(db.connect()) as con:
        r = con.execute("SELECT alpha, beta FROM arm_stats WHERE platform=? AND dimension=? AND arm=?",
                        (platform, dim, name)).fetchone()
    return (r["alpha"], r["beta"]) if r else None


def test_primary_metrics():
    assert bandit.primary_metric("youtube", {"averageViewPercentage": 50, "views": 99}) == pytest.approx(
        50 * math.log(100))
    assert bandit.primary_metric("instagram", {"shares": 30, "reach": 600}) == pytest.approx(0.05)
    assert bandit.primary_metric("tiktok", {"share_count": 5, "view_count": 0}) == 0.0
    assert bandit.primary_metric("youtube", {"views": 10}) is None


def test_reward_beats_trailing_median(env):
    # shares per reach: 0.01, 0.03, 0.05 -> then 0.04 vs median(0.01, 0.03, 0.05)=0.03 is a win; 0.02 is a loss
    for i, rate in enumerate((0.01, 0.03, 0.05, 0.04, 0.02)):
        make_post(f"p{i}", "instagram", 100 - i, {"hook": "stakes_first" if i == 3 else "question"},
                  {"shares": rate * 1000, "reach": 1000})
    out = {r["post_id"]: r for r in bandit.score_posts("instagram")}
    assert out["p0"]["reward"] is None                       # first post only sets the baseline
    assert out["p1"]["reward"] == 1 and out["p2"]["reward"] == 1
    assert out["p3"]["median"] == pytest.approx(0.03) and out["p3"]["reward"] == 1
    assert out["p4"]["reward"] == 0
    assert arm("instagram", "hook", "stakes_first") == (2.0, 1.0)
    assert bandit.score_posts("instagram") == []             # each post is scored once


def test_snapshot_outside_24_48h_is_not_scored(env):
    make_post("early", "tiktok", 10, {}, {"share_count": 1, "view_count": 10})
    with closing(db.connect()) as con:
        con.execute("UPDATE stats_snapshots SET age_hours=12")
    assert bandit.score_posts() == []


def test_median_window_is_last_20(env):
    for i in range(25):
        make_post(f"q{i:02d}", "tiktok", 200 - i, {}, {"share_count": i, "view_count": 100})
    rows = bandit.score_posts("tiktok")
    last = rows[-1]
    assert last["median"] == pytest.approx(statistics_median([j / 100 for j in range(4, 24)]))


def statistics_median(xs):
    import statistics
    return statistics.median(xs)


def test_weekly_discount():
    now = config.now()
    two_weeks_ago = config.iso(now - timedelta(weeks=2))
    a, b = bandit._discounted(11.0, 5.0, two_weeks_ago, 0.97, now)
    assert a == pytest.approx(1 + 10 * 0.97 ** 2) and b == pytest.approx(1 + 4 * 0.97 ** 2)


def test_update_applies_discount_before_adding(env):
    now = config.now()
    bandit.update("youtube", {"length": "30_60"}, 1, now=now - timedelta(weeks=1))
    bandit.update("youtube", {"length": "30_60"}, 0, now=now)
    a, b = arm("youtube", "length", "30_60")
    assert a == pytest.approx(1 + 1 * 0.97) and b == pytest.approx(2.0)


def test_recommend_prefers_the_winning_arm(env, monkeypatch):
    for _ in range(30):
        bandit.update("youtube", {"hook": "cold_open"}, 1)
        bandit.update("youtube", {"hook": "question"}, 0)
    rng = random.Random(7)
    picks = [s["hook"]["arm"] for s in bandit.recommend("youtube", 200, rng)]
    share = picks.count("cold_open") / len(picks)
    # 80% exploit (nearly always cold_open) + 20% uniform over 4 hooks (5% each) -> about 0.85
    assert 0.75 < share < 0.95
    assert "question" in picks                               # the exploration floor still tries the loser


def test_recommend_shape_and_new_arms(env):
    bandit.update("tiktok", {"topic": "ghost-ships"}, 1)
    s = bandit.recommend("tiktok", 2, random.Random(1))
    assert len(s) == 2 and set(s[0]) == {"hook", "length", "slot", "topic"}
    assert s[0]["topic"]["arm"] == "ghost-ships"             # learned arms join the candidate list


def test_slots():
    slots = config.load(config.ROOT / "config.toml")["bandit"]["slots"]
    t = config.now().astimezone().replace(hour=23)
    assert bandit.slot_of(t, slots) == "night"
    assert bandit.slot_of(t.replace(hour=8), slots) == "morning"
