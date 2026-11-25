"""SQLite store: posts, stats snapshots, rewards, bandit arms, API call counters, audit log."""
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS posts (
    id TEXT PRIMARY KEY, platform TEXT NOT NULL, status TEXT NOT NULL,
    video_path TEXT NOT NULL, file_sha256 TEXT NOT NULL, probe TEXT NOT NULL,
    title TEXT, caption TEXT, hashtags TEXT, options TEXT, meta TEXT, arms TEXT,
    content_hash TEXT NOT NULL, schedule_at TEXT, live_at TEXT,
    approved_at TEXT, approved_by TEXT, approved_file_hash TEXT, approved_content_hash TEXT, approved_schedule_at TEXT,
    idempotency_key TEXT NOT NULL, platform_id TEXT, container_id TEXT, attempt_started_at TEXT, error TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS stats_snapshots (
    post_id TEXT NOT NULL, fetched_at TEXT NOT NULL, age_hours REAL NOT NULL, metrics TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rewards (
    post_id TEXT PRIMARY KEY, platform TEXT NOT NULL, value REAL NOT NULL, median REAL, reward INTEGER,
    decided_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS arm_stats (
    platform TEXT NOT NULL, dimension TEXT NOT NULL, arm TEXT NOT NULL,
    alpha REAL NOT NULL, beta REAL NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY (platform, dimension, arm)
);
CREATE TABLE IF NOT EXISTS api_calls (at TEXT NOT NULL, platform TEXT NOT NULL, kind TEXT NOT NULL, units INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS audit_log (at TEXT NOT NULL, event TEXT NOT NULL, post_id TEXT, detail TEXT);
"""
JSON_FIELDS = ("probe", "hashtags", "options", "meta", "arms")


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(config.state_dir() / "publisher.db", timeout=30, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    return con


def _row(r: sqlite3.Row | None) -> dict | None:
    if r is None:
        return None
    d = dict(r)
    for k in JSON_FIELDS:
        if d.get(k) is not None:
            d[k] = json.loads(d[k])
    return d


def _enc(fields: dict) -> dict:
    return {k: json.dumps(v) if k in JSON_FIELDS and v is not None else v for k, v in fields.items()}


def insert_post(post: dict) -> None:
    p = _enc(post)
    with closing(connect()) as con:
        con.execute(f"INSERT INTO posts ({','.join(p)}) VALUES ({','.join('?' * len(p))})", list(p.values()))


def get_post(post_id: str) -> dict | None:
    with closing(connect()) as con:
        return _row(con.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone())


def posts(where: str = "1=1", args: tuple = ()) -> list[dict]:
    with closing(connect()) as con:
        return [_row(r) for r in con.execute(f"SELECT * FROM posts WHERE {where} ORDER BY created_at", args)]


def update_post(post_id: str, expect_status: tuple[str, ...] | None = None, **fields) -> bool:
    """Update fields; with expect_status, only if the post is in one of those states (a compare-and-set, so the
    worker and the MCP server can't both start the same publish)."""
    fields["updated_at"] = config.iso(config.now())
    p = _enc(fields)
    sql = f"UPDATE posts SET {','.join(f'{k}=?' for k in p)} WHERE id=?"
    args = [*p.values(), post_id]
    if expect_status:
        sql += f" AND status IN ({','.join('?' * len(expect_status))})"
        args += list(expect_status)
    with closing(connect()) as con:
        return con.execute(sql, args).rowcount == 1


def audit(event: str, post_id: str | None = None, **detail) -> None:
    with closing(connect()) as con:
        con.execute("INSERT INTO audit_log VALUES (?,?,?,?)",
                    (config.iso(config.now()), event, post_id, json.dumps(detail, default=str)))


def record_call(platform: str, kind: str, units: int = 1) -> None:
    with closing(connect()) as con:
        con.execute("INSERT INTO api_calls VALUES (?,?,?,?)", (config.iso(config.now()), platform, kind, units))


def calls_since(platform: str, kind: str, since: datetime) -> int:
    with closing(connect()) as con:
        r = con.execute("SELECT COALESCE(SUM(units),0) FROM api_calls WHERE platform=? AND kind=? AND at>=?",
                        (platform, kind, config.iso(since))).fetchone()
    return int(r[0])


def add_snapshot(post_id: str, age_hours: float, metrics: dict) -> None:
    with closing(connect()) as con:
        con.execute("INSERT INTO stats_snapshots VALUES (?,?,?,?)",
                    (post_id, config.iso(config.now()), age_hours, json.dumps(metrics)))


def snapshots(post_id: str) -> list[dict]:
    with closing(connect()) as con:
        rows = con.execute("SELECT * FROM stats_snapshots WHERE post_id=? ORDER BY fetched_at", (post_id,))
        return [dict(r, metrics=json.loads(r["metrics"])) for r in rows]


def live_times(platform: str, exclude: str, around, window: timedelta) -> list[datetime]:
    """Go-live times of other posts on this platform that are live or will go live, within +-window of `around`."""
    with closing(connect()) as con:
        rows = con.execute(
            "SELECT live_at, schedule_at FROM posts WHERE platform=? AND id<>? AND status IN "
            "('scheduled','publishing','awaiting_live','published','sent_to_inbox','needs_check')",
            (platform, exclude)).fetchall()
    out = []
    for r in rows:
        if t := (r["live_at"] or r["schedule_at"]):
            t = config.parse_time(t)
            if abs(t - around) < window:
                out.append(t)
    return out
