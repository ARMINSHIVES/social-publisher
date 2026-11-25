"""Instagram API with Instagram Login (graph.instagram.com): REELS container -> poll status_code -> media_publish.

No API scheduling exists, so a scheduled post's container is created shortly before go-live and published by the
local worker (ig_content_publishing; containers expire after 24 h).
"""
import json
import time
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from . import config, db, net, oauth, vault

GRAPH = "https://graph.instagram.com"


def _base() -> str:
    return f"{GRAPH}/{config.load()['instagram']['graph_version']}"


def _auth(http: httpx.Client) -> tuple[str, str]:
    token = oauth.access_token("instagram", http)
    return token, vault.get_token("instagram")["user_id"]


def container_params(post: dict) -> dict:
    from .media import caption_with_tags
    p = {"media_type": "REELS", "caption": caption_with_tags(post["caption"], post["hashtags"]),
         "is_ai_generated": "true"}                       # always on (policy)
    if post["options"].get("share_to_feed") is not None:
        p["share_to_feed"] = "true" if post["options"]["share_to_feed"] else "false"
    if post["options"].get("trial_reel"):
        p["trial_params"] = json.dumps({"graduation_strategy": post["options"]["trial_reel"]})
    return p


def plan(post: dict) -> list[dict]:
    return [{"call": "GET /{ig-id}/content_publishing_limit", "fields": "quota_usage,config"},
            {"call": "upload to temporary bucket, signed URL", "file": post["video_path"]},
            {"call": "POST /{ig-id}/media", "params": {**container_params(post), "video_url": "<signed URL>"}},
            {"call": "GET /{container-id}?fields=status_code", "until": "FINISHED, once a minute, 5 min max"},
            {"call": "POST /{ig-id}/media_publish", "params": {"creation_id": "<container-id>"}}]


def publishing_limit(http: httpx.Client) -> dict:
    token, ig = _auth(http)
    r = net.request(http, "instagram", "GET", f"{_base()}/{ig}/content_publishing_limit", idempotent=True,
                    params={"fields": "quota_usage,config", "access_token": token})
    d = (r.json().get("data") or [{}])[0]
    return {"used": int(d.get("quota_usage", 0)), "total": int((d.get("config") or {}).get("quota_total", 50)),
            "window_s": int((d.get("config") or {}).get("quota_duration", 86400))}


def container_status(http: httpx.Client, container_id: str) -> str:
    token, _ = _auth(http)
    r = net.request(http, "instagram", "GET", f"{_base()}/{container_id}", idempotent=True,
                    params={"fields": "status_code", "access_token": token})
    return r.json().get("status_code", "")


def publish(post: dict, http: httpx.Client, bucket=None, sleep=None, wait_until: datetime | None = None,
            recheck=None) -> dict:
    sleep = sleep or time.sleep
    cfg = config.load()["instagram"]
    lim = publishing_limit(http)
    if lim["used"] >= lim["total"]:
        raise net.ApiError("instagram", 429, f"content_publishing_limit: {lim['used']} of {lim['total']} used")
    token, ig = _auth(http)

    container = post.get("container_id")
    if container and container_status(http, container) in ("ERROR", "EXPIRED"):
        container = None
    if not container:
        if bucket is None:
            from .storage import Bucket
            bucket = Bucket()
        key, url = bucket.put(Path(post["video_path"]))
        try:
            r = net.request(http, "instagram", "POST", f"{_base()}/{ig}/media", idempotent=True,
                            data={**container_params(post), "video_url": url, "access_token": token})
            container = r.json()["id"]
            db.update_post(post["id"], container_id=container)
            state = _poll(http, container, cfg, sleep)
        finally:
            bucket.delete(key)         # Meta has fetched it (FINISHED) or gave up; the URL isn't needed again
    else:
        state = _poll(http, container, cfg, sleep)
    if state == "PUBLISHED":
        return {"platform_id": _find_media(http, post, container), "recovered": True}
    if state != "FINISHED":
        raise net.ApiError("instagram", None, f"container {container} status {state or 'unknown'} after "
                                              f"{cfg['poll_max_s']} s")

    if wait_until:
        while (left := (wait_until - config.now()).total_seconds()) > 0:
            sleep(min(left, 30))
            if recheck:
                recheck()              # a cancel during the wait stops it at once
    if recheck:
        recheck()                      # approval, hashes and caps once more, right before going live
    started = config.now()
    try:
        r = net.request(http, "instagram", "POST", f"{_base()}/{ig}/media_publish", idempotent=False,
                        data={"creation_id": container, "access_token": token})
        media_id = r.json()["id"]
    except net.Ambiguous:
        # Check before any retry: a second media_publish could post twice.
        if container_status(http, container) == "PUBLISHED":
            return {"platform_id": _find_media(http, post, container, since=started), "recovered": True}
        raise
    return {"platform_id": media_id}


def _poll(http, container, cfg, sleep) -> str:
    polls = max(1, cfg["poll_max_s"] // cfg["poll_interval_s"]) + 1
    for i in range(polls):
        st = container_status(http, container)
        if st in ("FINISHED", "ERROR", "EXPIRED", "PUBLISHED") or i == polls - 1:
            return st
        sleep(cfg["poll_interval_s"])


def _find_media(http, post, container, since: datetime | None = None) -> str | None:
    """The account's recent media with this caption, posted after `since` (default: when the post was approved)."""
    from .media import caption_with_tags
    token, ig = _auth(http)
    since = since or config.parse_time(post.get("approved_at") or post["created_at"])
    r = net.request(http, "instagram", "GET", f"{_base()}/{ig}/media", idempotent=True,
                    params={"fields": "id,caption,timestamp", "limit": 10, "access_token": token})
    want = caption_with_tags(post["caption"], post["hashtags"])
    for m in r.json().get("data", []):
        ts = datetime.strptime(m["timestamp"], "%Y-%m-%dT%H:%M:%S%z")
        if m.get("caption") == want and ts >= since - timedelta(minutes=5):
            return m["id"]
    return None


def media_info(http: httpx.Client, media_id: str) -> dict:
    token, _ = _auth(http)
    r = net.request(http, "instagram", "GET", f"{_base()}/{media_id}", idempotent=True,
                    params={"fields": "media_product_type,permalink,timestamp", "access_token": token})
    return r.json()


def stats(http: httpx.Client, media_id: str) -> dict:
    token, _ = _auth(http)
    r = net.request(http, "instagram", "GET", f"{_base()}/{media_id}/insights", idempotent=True,
                    params={"metric": config.load()["instagram"]["insights_metrics"], "access_token": token})
    return {m["name"]: (m.get("values") or [{}])[0].get("value", m.get("total_value", {}).get("value"))
            for m in r.json().get("data", [])}
