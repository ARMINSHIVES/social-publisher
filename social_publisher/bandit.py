"""Feedback loop (report section 9): one binary reward per post, factored Beta-Bernoulli Thompson sampling.

Reward = 1 if the post's 24-48 h primary metric beats the median of the platform's previous 20 rewarded posts.
Separate small bandits for hook, length, slot and topic, all updated from that reward. Old evidence decays by
`discount_per_week` (0.97) so the posteriors follow drifting trends; 20% of picks per dimension are uniform.
"""
import math
import random
import statistics
from contextlib import closing
from datetime import datetime

from . import config, db

DIMENSIONS = ("hook", "length", "slot", "topic")


def primary_metric(platform: str, m: dict) -> float | None:
    """YouTube: average view % x log(views). Instagram: sends (shares) per reach. TikTok: shares per view."""
    try:
        if platform == "youtube":
            return float(m["averageViewPercentage"]) * math.log1p(float(m.get("views", m.get("viewCount", 0))))
        if platform == "instagram":
            return float(m["shares"]) / float(m["reach"]) if float(m["reach"]) else 0.0
        return float(m["share_count"]) / float(m["view_count"]) if float(m["view_count"]) else 0.0
    except (KeyError, TypeError, ValueError):
        return None


def slot_of(t: datetime, slots: dict) -> str | None:
    h = t.astimezone().hour
    for name, (lo, hi) in slots.items():
        if (lo <= h < hi) if lo < hi else (h >= lo or h < hi):
            return name
    return None


def _discounted(alpha: float, beta: float, updated: str, rate: float, now: datetime) -> tuple[float, float]:
    """Shrink the evidence (not the Beta(1,1) prior) by rate^weeks since the last update."""
    weeks = max(0.0, (now - config.parse_time(updated)).total_seconds() / (7 * 86400))
    f = rate ** weeks
    return 1 + (alpha - 1) * f, 1 + (beta - 1) * f


def update(platform: str, arms: dict, reward: int, now: datetime | None = None) -> None:
    now = now or config.now()
    rate = config.load()["bandit"]["discount_per_week"]
    with closing(db.connect()) as con:
        for dim in DIMENSIONS:
            arm = arms.get(dim)
            if not arm:
                continue
            r = con.execute("SELECT alpha, beta, updated_at FROM arm_stats WHERE platform=? AND dimension=? AND arm=?",
                            (platform, dim, arm)).fetchone()
            a, b = _discounted(r["alpha"], r["beta"], r["updated_at"], rate, now) if r else (1.0, 1.0)
            con.execute("INSERT OR REPLACE INTO arm_stats VALUES (?,?,?,?,?,?)",
                        (platform, dim, arm, a + reward, b + (1 - reward), config.iso(now)))


def score_posts(platform: str | None = None) -> list[dict]:
    """Give every post with a 24-48 h snapshot its reward, oldest first, and feed it to the bandits. Idempotent."""
    window = config.load()["bandit"]["median_window"]
    done = []
    with closing(db.connect()) as con:
        scored = {r["post_id"] for r in con.execute("SELECT post_id FROM rewards")}
    todo = [p for p in db.posts("platform_id IS NOT NULL AND live_at IS NOT NULL" +
                                (" AND platform=?" if platform else ""), (platform,) if platform else ())
            if p["id"] not in scored]
    todo.sort(key=lambda p: p["live_at"])
    for p in todo:
        snap = next((s for s in db.snapshots(p["id"]) if 24 <= s["age_hours"] <= 48), None)
        value = primary_metric(p["platform"], snap["metrics"]) if snap else None
        if value is None:
            continue
        with closing(db.connect()) as con:
            prev = [r["value"] for r in con.execute(
                "SELECT value FROM rewards WHERE platform=? ORDER BY rowid DESC LIMIT ?", (p["platform"], window))]
            med = statistics.median(prev) if prev else None
            reward = None if med is None else int(value > med)   # the first post sets the baseline only
            con.execute("INSERT INTO rewards VALUES (?,?,?,?,?,?)",
                        (p["id"], p["platform"], value, med, reward, config.iso(config.now())))
        if reward is not None:
            update(p["platform"], p["arms"] or {}, reward)
        done.append({"post_id": p["id"], "value": round(value, 4), "median": med, "reward": reward})
    return done


def recommend(platform: str, n: int = 3, rng: random.Random | None = None) -> list[dict]:
    rng = rng or random.Random()
    cfg = config.load()["bandit"]
    now = config.now()
    candidates = {"hook": list(cfg["hooks"]), "length": list(cfg["lengths"]), "slot": list(cfg["slots"]),
                  "topic": list(cfg.get("topics", []))}
    post = {}
    with closing(db.connect()) as con:
        for r in con.execute("SELECT * FROM arm_stats WHERE platform=?", (platform,)):
            post[(r["dimension"], r["arm"])] = _discounted(r["alpha"], r["beta"], r["updated_at"],
                                                           cfg["discount_per_week"], now)
            if r["arm"] not in candidates[r["dimension"]]:
                candidates[r["dimension"]].append(r["arm"])
    out = []
    for _ in range(max(1, n)):
        pick = {}
        for dim, arms in candidates.items():
            if not arms:
                continue
            if rng.random() < cfg["explore"]:
                arm, why = rng.choice(arms), "exploration (uniform pick)"
            else:
                draws = {a: rng.betavariate(*post.get((dim, a), (1.0, 1.0))) for a in arms}
                arm, why = max(draws, key=draws.get), "Thompson sample"
            a, b = post.get((dim, arm), (1.0, 1.0))
            pick[dim] = {"arm": arm, "why": why, "posterior_mean": round(a / (a + b), 3),
                         "evidence": round(a + b - 2, 2)}
        out.append(pick)
    return out
