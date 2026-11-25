"""Long-running worker: fires scheduled posts, recovers stuck publishes, pulls 24-48 h stats.

The MCP server only runs while a client is connected, so scheduled Instagram and TikTok posts need this process
(start it at login, for example with Task Scheduler; see the README). The SQLite posts table is the job store; APScheduler only ticks.
YouTube's publishAt is server-side and doesn't need the laptop on after the upload.
"""
import threading
from datetime import timedelta

from apscheduler.schedulers.blocking import BlockingScheduler

from . import actions, config, db
from .gate import GateError

STUCK_AFTER = timedelta(hours=1)
_inflight: set[str] = set()
_lock = threading.Lock()


def fire(post_id: str) -> None:
    try:
        res = actions.run(post_id, dry_run=False, fire=True)
        db.audit("worker_fired", post_id, status=res.get("status"))
    except GateError as e:
        # A gate refusal at fire time (changed file, cap, cancelled) leaves the reason on the post.
        db.update_post(post_id, expect_status=("scheduled",), status="failed", error=f"at fire time: {e}")
        db.audit("worker_refused", post_id, reason=str(e))
    finally:
        with _lock:
            _inflight.discard(post_id)


def tick(submit=None) -> list[str]:
    """One pass: start due posts (each in its own thread, since an Instagram post may wait for its minute), and mark
    publishes stuck for over an hour as needs_check."""
    submit = submit or (lambda pid: threading.Thread(target=fire, args=(pid,), daemon=True).start())
    now = config.now()
    for p in db.posts("status='publishing'"):
        if p["attempt_started_at"] and now - config.parse_time(p["attempt_started_at"]) > STUCK_AFTER:
            db.update_post(p["id"], expect_status=("publishing",), status="needs_check",
                           error="publish attempt stopped without a result (process ended?)")
    started = []
    for p in actions.due(now):
        with _lock:
            if p["id"] in _inflight:
                continue
            _inflight.add(p["id"])
        submit(p["id"])
        started.append(p["id"])
    return started


def collect_stats() -> None:
    try:
        actions.stats(None, config.iso(config.now() - timedelta(hours=60)))
    except Exception as e:   # a stats failure must not stop the scheduler; the next run retries
        db.audit("stats_failed", None, error=str(e)[:300])


def main() -> None:
    sched = BlockingScheduler()
    sched.add_job(tick, "interval", seconds=60, max_instances=1, coalesce=True, next_run_time=config.now())
    sched.add_job(collect_stats, "interval", hours=3, max_instances=1, coalesce=True)
    print("social-publisher worker running; Ctrl+C stops it.")
    try:
        sched.start()
    except (KeyboardInterrupt, SystemExit):
        pass
