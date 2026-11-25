"""TikTok Content Posting API, upload-to-inbox only (scope video.upload; tt_cp_upload_video).

The video lands in the account's TikTok inbox as a draft; the owner finishes it in the app (caption, AI-generated label, sound)
and taps Post. The inbox init endpoint takes only source_info, so the caption and is_aigc can't be sent from here:
the tool hands back the caption to paste and a reminder to switch on the AI label.
Limits: 6 init requests per minute per token; at most 5 pending inbox shares per 24 h; about 15 posts per day per
creator across all apps (tt_content_sharing_guidelines).
"""
import time
from datetime import timedelta
from pathlib import Path

import httpx

from . import config, db, net, oauth

API = "https://open.tiktokapis.com"
MB = 1024 * 1024
INIT_PER_MIN = 6
PENDING_PER_DAY = 5


def chunks(size: int, chunk_mb: int) -> tuple[int, int]:
    """(chunk_size, total_chunk_count) per tt_media_transfer: under 5 MB goes whole; otherwise 5-64 MB chunks,
    with the remainder merged into the last chunk."""
    if size < 5 * MB:
        return size, 1
    cs = min(max(chunk_mb, 5), 64) * MB
    return cs, max(1, size // cs)


def ranges(size: int, cs: int, n: int):
    for i in range(n):
        first = i * cs
        last = size - 1 if i == n - 1 else first + cs - 1
        yield first, last


def plan(post: dict) -> list[dict]:
    size = post["probe"]["size_bytes"]
    cs, n = chunks(size, config.load()["tiktok"]["chunk_mb"])
    return [{"call": "POST /v2/post/publish/inbox/video/init/",
             "body": {"source_info": {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": cs,
                                      "total_chunk_count": n}}},
            {"call": f"PUT upload_url x{n}", "headers": "Content-Range: bytes first-last/total"},
            {"call": "POST /v2/post/publish/status/fetch/", "until": "SEND_TO_USER_INBOX"},
            {"call": "you, in the TikTok app", "do": in_app_steps(post)}]


def in_app_steps(post: dict) -> str:
    from .media import caption_with_tags
    return ("Open TikTok > Inbox > the upload notification. Paste the caption below, switch on "
            "'AI-generated content' (More options > Content disclosure), add a sound if you want one, then Post.\n"
            "Caption: " + caption_with_tags(post["caption"], post["hashtags"]))


def _check(r: httpx.Response) -> dict:
    d = r.json()
    code = (d.get("error") or {}).get("code", "ok")
    if code != "ok":
        raise net.ApiError("tiktok", r.status_code, f"{code}: {(d.get('error') or {}).get('message', '')}")
    return d.get("data") or {}


def limits() -> dict:
    now = config.now()
    return {"init_last_minute": db.calls_since("tiktok", "init", now - timedelta(minutes=1)),
            "init_per_minute": INIT_PER_MIN,
            "inbox_last_24h": db.calls_since("tiktok", "inbox", now - timedelta(hours=24)),
            "inbox_per_24h": PENDING_PER_DAY}


def publish(post: dict, http: httpx.Client, sleep=None) -> dict:
    sleep = sleep or time.sleep
    lim = limits()
    if lim["inbox_last_24h"] >= PENDING_PER_DAY:
        raise net.ApiError("tiktok", 403, f"local count: {PENDING_PER_DAY} inbox uploads in 24 h "
                                          "(TikTok allows at most 5 pending shares)")
    while limits()["init_last_minute"] >= INIT_PER_MIN:
        sleep(10)
    token = oauth.access_token("tiktok", http)
    auth = {"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"}
    path = Path(post["video_path"])
    size = path.stat().st_size
    cs, n = chunks(size, config.load()["tiktok"]["chunk_mb"])
    db.record_call("tiktok", "init")
    # Not retried on timeout: each init that TikTok accepted is another pending draft against the cap of 5.
    r = net.request(http, "tiktok", "POST", f"{API}/v2/post/publish/inbox/video/init/", idempotent=False,
                    headers=auth, json={"source_info": {"source": "FILE_UPLOAD", "video_size": size,
                                                        "chunk_size": cs, "total_chunk_count": n}})
    data = _check(r)
    publish_id, upload_url = data["publish_id"], data["upload_url"]
    db.update_post(post["id"], container_id=publish_id)
    db.record_call("tiktok", "inbox")
    with open(path, "rb") as f:
        for first, last in ranges(size, cs, n):
            f.seek(first)
            part = f.read(last - first + 1)
            # Re-sending the same byte range is safe, so chunk PUTs retry.
            net.request(http, "tiktok", "PUT", upload_url, idempotent=True, content=part, headers={
                "Content-Type": "video/mp4", "Content-Length": str(len(part)),
                "Content-Range": f"bytes {first}-{last}/{size}"})
    st = {}
    for _ in range(10):
        st = status(http, publish_id)
        if st.get("status") in ("SEND_TO_USER_INBOX", "PUBLISH_COMPLETE", "FAILED"):
            break
        sleep(5)
    if st.get("status") == "FAILED":
        raise net.ApiError("tiktok", None, f"processing failed: {st.get('fail_reason')}")
    return {"platform_id": publish_id, "tiktok_status": st.get("status"), "next_step": in_app_steps(post)}


def status(http: httpx.Client, publish_id: str) -> dict:
    token = oauth.access_token("tiktok", http)
    r = net.request(http, "tiktok", "POST", f"{API}/v2/post/publish/status/fetch/", idempotent=True,
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"},
                    json={"publish_id": publish_id})
    return _check(r)


def video_stats(http: httpx.Client, video_ids: list[str]) -> dict[str, dict]:
    """Display API counts (no retention). Ids come from the post status once the owner has posted."""
    token = oauth.access_token("tiktok", http)
    r = net.request(http, "tiktok", "POST", f"{API}/v2/video/query/", idempotent=True,
                    params={"fields": "id,title,view_count,like_count,comment_count,share_count,create_time"},
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"},
                    json={"filters": {"video_ids": video_ids}})
    return {v["id"]: v for v in _check(r).get("videos", [])}
