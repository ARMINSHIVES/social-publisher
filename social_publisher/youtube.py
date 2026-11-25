"""YouTube Data API v3 (resumable videos.insert, publishAt scheduling) and the Analytics API for stats.

Quota (yt_quota_cost): videos.insert has its own bucket of 100 calls/day; everything else draws on 10,000 units/day.
Both reset at midnight Pacific.
"""
import socket
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httplib2
from google.oauth2.credentials import Credentials
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

from . import config, db, net, oauth

PACIFIC = ZoneInfo("America/Los_Angeles")
UNITS = {"list": 1, "delete": 50, "comments": 1}
AMBIGUOUS = (socket.timeout, TimeoutError, ConnectionError, httplib2.HttpLib2Error)


def make_http() -> httplib2.Http:
    """Authorized transport. Tests replace this with googleapiclient.http.HttpMockSequence."""
    with net.client() as h:
        token = oauth.access_token("youtube", h)
    return AuthorizedHttp(Credentials(token), http=httplib2.Http(timeout=120))


def _svc(name="youtube", version="v3", http=None):
    return build(name, version, http=http or make_http(), static_discovery=True, cache_discovery=False)


def quota_day_start() -> datetime:
    return datetime.now(PACIFIC).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def _units(n: int) -> None:
    db.record_call("youtube", "units", n)


def body(post: dict, publish_at: datetime | None) -> dict:
    status = {"privacyStatus": "private" if publish_at else "public",
              "selfDeclaredMadeForKids": post["options"]["made_for_kids"],
              "containsSyntheticMedia": True}           # always on (policy)
    if publish_at:
        status["publishAt"] = publish_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"snippet": {"title": post["title"], "description": post["caption"],
                        "tags": [t.lstrip("#") for t in post["hashtags"]],
                        "categoryId": config.load()["youtube"]["category_id"]},
            "status": status}


def plan(post: dict, publish_at: datetime | None) -> list[dict]:
    return [{"call": "videos.insert (resumable)", "part": "snippet,status", "body": body(post, publish_at),
             "file": post["video_path"], "bytes": post["probe"]["size_bytes"]}]


def publish(post: dict, publish_at: datetime | None, http=None) -> dict:
    """Upload once. If the upload dies in a way that leaves its outcome unknown, look for it in the channel's
    uploads before reporting; never re-upload blindly."""
    used = db.calls_since("youtube", "insert", quota_day_start())
    if used >= 100:
        raise net.ApiError("youtube", 403, "local count: 100 videos.insert calls already made today (Pacific)")
    yt = _svc(http=http)
    chunk = int(config.load()["youtube"]["chunk_mb"]) * 1024 * 1024
    media = MediaFileUpload(post["video_path"], mimetype="video/*", chunksize=chunk, resumable=True)
    req = yt.videos().insert(part="snippet,status", body=body(post, publish_at), media_body=media)
    db.record_call("youtube", "insert", 1)
    started = config.now()
    try:
        resp = None
        while resp is None:
            _, resp = req.next_chunk(num_retries=5)   # resumes the session on 5xx (yt_resumable_upload)
    except HttpError as e:
        raise net.ApiError("youtube", e.resp.status, e.content.decode(errors="replace")) from e
    except AMBIGUOUS as e:
        found = find_existing(post, started - timedelta(minutes=5), http=http)
        if found:
            return {"platform_id": found, "recovered": True}
        raise net.Ambiguous(f"upload interrupted ({type(e).__name__}) and no matching video found yet") from e
    return {"platform_id": resp["id"], "privacy": resp.get("status", {}).get("privacyStatus")}


def find_existing(post: dict, since: datetime, http=None) -> str | None:
    """The most recent upload with this exact title, published to the channel after `since`."""
    yt = _svc(http=http)
    ch = yt.channels().list(part="contentDetails", mine=True).execute()
    _units(1)
    uploads = ch["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
    items = yt.playlistItems().list(part="snippet", playlistId=uploads, maxResults=10).execute().get("items", [])
    _units(1)
    for it in items:
        sn = it["snippet"]
        if sn["title"] == post["title"] and config.parse_time(sn["publishedAt"]) >= since:
            return sn["resourceId"]["videoId"]
    return None


def status(video_id: str, http=None) -> dict:
    r = _svc(http=http).videos().list(part="status,processingDetails", id=video_id).execute()
    _units(1)
    if not r.get("items"):
        return {"exists": False}
    st = r["items"][0]["status"]
    return {"exists": True, "privacy": st.get("privacyStatus"), "upload": st.get("uploadStatus"),
            "publish_at": st.get("publishAt"),
            "processing": r["items"][0].get("processingDetails", {}).get("processingStatus")}


def delete(video_id: str, http=None) -> None:
    _svc(http=http).videos().delete(id=video_id).execute()
    _units(UNITS["delete"])


def stats(video_id: str, published: datetime, include_comments: bool = False, http=None,
          analytics_http=None) -> dict:
    r = _svc(http=http).videos().list(part="statistics", id=video_id).execute()
    _units(1)
    s = (r.get("items") or [{}])[0].get("statistics", {})
    out = {k: int(s[k]) for k in ("viewCount", "likeCount", "commentCount") if k in s}
    rep = _svc("youtubeAnalytics", "v2", http=analytics_http or http).reports().query(
        ids="channel==MINE", startDate=published.astimezone(PACIFIC).date().isoformat(),
        endDate=datetime.now(PACIFIC).date().isoformat(),
        metrics="views,averageViewPercentage,averageViewDuration,likes,shares,subscribersGained",
        filters=f"video=={video_id}").execute()
    if rep.get("rows"):
        names = [h["name"] for h in rep["columnHeaders"]]
        out.update(zip(names, rep["rows"][0]))
    if include_comments:
        c = _svc(http=http).commentThreads().list(part="snippet", videoId=video_id, maxResults=10,
                                                  textFormat="plainText").execute()
        _units(UNITS["comments"])
        out["comments"] = [it["snippet"]["topLevelComment"]["snippet"]["textDisplay"] for it in c.get("items", [])]
    return out
