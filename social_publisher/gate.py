"""The approval gate: queueing, the file + caption hash lock, daily caps, spacing and quiet hours."""
import hashlib
import json
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from . import config, db, media


class GateError(Exception):
    """A publish or approval refused by a rule. The message is shown to the model and to the account owner verbatim."""


def content_hash(post: dict) -> str:
    """Everything the audience sees apart from the video bytes: title, caption, tags, flags, Trial Reel setting."""
    blob = {k: post.get(k) for k in ("platform", "title", "caption", "hashtags", "options")}
    return hashlib.sha256(json.dumps(blob, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def prepare(video_path: str, platform: str, metadata_path: str | None = None, title: str | None = None,
            caption: str | None = None, hashtags: list[str] | None = None, schedule_at: str | None = None,
            series_id: str | None = None, variant_tags: dict | None = None, trial_reel: str | None = None,
            made_for_kids: bool | None = None) -> dict:
    if platform not in config.PLATFORMS:
        raise GateError(f"platform must be one of {', '.join(config.PLATFORMS)}")
    video = Path(video_path).resolve()
    if not video.is_file():
        raise GateError(f"no file at {video}")
    meta_file = Path(metadata_path).resolve() if metadata_path else video.with_suffix(".json")
    if not meta_file.is_file():
        raise GateError(f"no metadata JSON at {meta_file} (see README, 'Input format')")
    try:
        meta = media.for_platform(media.load_metadata(meta_file), platform)
        info = media.probe(video)
    except (ValueError, RuntimeError) as e:
        raise GateError(str(e)) from e

    title = (title or meta.get("title") or "").strip()
    caption = (caption if caption is not None else meta.get("caption") or meta.get("description") or "").strip()
    hashtags = list(hashtags if hashtags is not None else meta.get("tags") or [])
    trial = trial_reel or meta.get("trial_reel")
    if trial is not None and (platform != "instagram" or trial not in ("MANUAL", "SS_PERFORMANCE")):
        raise GateError("trial_reel is Instagram only and must be MANUAL or SS_PERFORMANCE")
    errs, warns = media.check(platform, info, title, caption, hashtags, meta)
    if errs:
        raise GateError("; ".join(errs))

    cfg = config.load()
    variant = {**(meta.get("variant") or {}), **(variant_tags or {})}
    arms = {"hook": variant.get("hook"), "topic": variant.get("topic"),
            "length": variant.get("length_bucket") or media.length_bucket(info["duration_s"])}
    options = {"ai_generated": True,   # policy: always on; the metadata can't clear it
               "made_for_kids": bool(made_for_kids if made_for_kids is not None else meta.get("made_for_kids", False)),
               "trial_reel": trial,
               "share_to_feed": cfg["instagram"].get("share_to_feed", True) if platform == "instagram" else None}
    sched = config.iso(config.parse_time(schedule_at)) if schedule_at else None
    if sched and config.parse_time(sched) <= config.now():
        raise GateError("schedule_at is in the past")
    now = config.iso(config.now())
    post = {"id": "p_" + uuid.uuid4().hex[:10], "platform": platform, "status": "pending_approval",
            "video_path": str(video), "file_sha256": media.sha256_file(video), "probe": info, "title": title,
            "caption": caption, "hashtags": hashtags, "options": options,
            "meta": {"metadata_file": str(meta_file), "series_id": series_id or meta.get("series_id"),
                     "part": meta.get("part"), "licences": meta.get("licences"), "decision_log": meta.get("decision_log"),
                     "variant": variant},
            "arms": arms, "schedule_at": sched, "idempotency_key": uuid.uuid4().hex, "created_at": now,
            "updated_at": now}
    post["content_hash"] = content_hash(post)
    db.insert_post(post)
    db.audit("prepared", post["id"], platform=platform, file_sha256=post["file_sha256"])
    return {"post": public(post), "warnings": warns}


def public(post: dict) -> dict:
    """The fields a tool returns; nothing secret is stored on a post, this just keeps replies short."""
    keep = ("id", "platform", "status", "title", "caption", "hashtags", "options", "schedule_at", "live_at",
            "approved_at", "platform_id", "error", "probe", "arms")
    return {k: post.get(k) for k in keep if post.get(k) is not None}


def check_unchanged(post: dict) -> None:
    """Refuse if the video file or the caption changed since approval."""
    path = Path(post["video_path"])
    if not path.is_file():
        raise GateError(f"video file is gone: {path}")
    if media.sha256_file(path) != post["approved_file_hash"]:
        raise GateError("the video file changed after approval; run prepare_post again and re-approve")
    if content_hash(post) != post["approved_content_hash"]:
        raise GateError("the title, caption, tags or flags changed after approval; re-approve")


def check_slot(post: dict, live_at: datetime) -> None:
    """Daily cap (rolling 24 h of go-live times), minimum spacing, quiet hours."""
    cfg = config.load()
    caps = cfg["caps"][post["platform"]]
    lo, hi = cfg["quiet_hours"]
    hour = live_at.astimezone().hour
    if lo != hi and (lo <= hour < hi if lo < hi else hour >= lo or hour < hi):
        raise GateError(f"{live_at.astimezone():%H:%M} local is inside quiet hours {lo:02d}:00-{hi:02d}:00")
    gap = timedelta(hours=caps["min_gap_hours"])
    if close := db.live_times(post["platform"], post["id"], live_at, gap):
        raise GateError(f"another {post['platform']} post goes live at {config.iso(min(close))}; "
                        f"minimum spacing is {caps['min_gap_hours']} h")
    day = [t for t in db.live_times(post["platform"], post["id"], live_at, timedelta(hours=24)) if t <= live_at]
    if len(day) >= caps["daily"]:
        raise GateError(f"{post['platform']} daily cap reached: {len(day)} of {caps['daily']} in the 24 h "
                        f"before {config.iso(live_at)}")


def approve(post: dict, by: str) -> dict:
    """Record approval: the hashes, who, when, and the go-live time it covers."""
    if post["status"] != "pending_approval":
        raise GateError(f"post is {post['status']}, not pending_approval")
    path = Path(post["video_path"])
    if not path.is_file() or media.sha256_file(path) != post["file_sha256"]:
        raise GateError("the video file changed since prepare_post; prepare it again")
    if content_hash(post) != post["content_hash"]:
        raise GateError("the post text changed since prepare_post; prepare it again")
    status = "scheduled" if post["schedule_at"] else "approved"
    fields = {"status": status, "approved_at": config.iso(config.now()), "approved_by": by,
              "approved_file_hash": post["file_sha256"], "approved_content_hash": post["content_hash"],
              "approved_schedule_at": post["schedule_at"]}
    if not db.update_post(post["id"], expect_status=("pending_approval",), **fields):
        raise GateError("post changed state during approval; check get_post_status")
    db.audit("approved", post["id"], by=by, schedule_at=post["schedule_at"])
    return {**post, **fields}


def reschedule(post: dict, when: str) -> dict:
    """Set the go-live time. A time other than the one approved sends the post back for approval."""
    if post["status"] not in ("pending_approval", "approved", "scheduled"):
        raise GateError(f"can't schedule a post that is {post['status']}")
    t = config.parse_time(when)
    if t <= config.now():
        raise GateError("that time is in the past")
    check_slot(post, t)
    sched = config.iso(t)
    if post["status"] == "pending_approval":
        status = "pending_approval"
    elif sched == post["approved_schedule_at"]:
        status = "scheduled"
    else:
        status = "pending_approval"
    db.update_post(post["id"], status=status, schedule_at=sched)
    db.audit("scheduled", post["id"], schedule_at=sched, status=status)
    return {**post, "status": status, "schedule_at": sched}


def summary(post: dict, account: str | None) -> str:
    """What the owner confirms when approving: destination, text, labels, time, and which exact file."""
    o, p = post["options"], post["probe"]
    when = post["schedule_at"] or "when publish_post runs"
    lines = [f"Approve this {post['platform']} post?",
             f"Account: {account or 'not connected yet'}",
             f"Go-live: {when}",
             f"File: {Path(post['video_path']).name} ({p['duration_s']} s, {p['width']}x{p['height']}, "
             f"sha256 {post['file_sha256'][:12]})",
             f"Title: {post['title']}" if post["platform"] == "youtube" else None,
             f"Caption: {post['caption']}",
             f"Tags: {' '.join(post['hashtags']) or '(none)'}",
             "AI-content label: ON" + (" (TikTok: switch it on in the app; the inbox API can't set it)"
                                       if post["platform"] == "tiktok" else ""),
             f"Made for kids: {'yes' if o['made_for_kids'] else 'no'}" if post["platform"] == "youtube" else None,
             f"Trial Reel: {o['trial_reel']}" if o.get("trial_reel") else None]
    return "\n".join(x for x in lines if x)
