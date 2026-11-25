"""Each platform's real publish path against mocks: flags sent, idempotent retries, limits."""
import json
from datetime import timedelta

import httpx
import pytest

import fakes
from conftest import approve, prepare
from social_publisher import actions, config, db, tiktok, youtube
from social_publisher.gate import GateError


@pytest.fixture
def yt(monkeypatch):
    fake = fakes.FakeYouTube()
    monkeypatch.setattr(youtube, "make_http", lambda: fake)
    return fake


def form(call) -> dict:
    return dict(httpx.QueryParams(call.request.content.decode()))


# ---- YouTube ----

def test_youtube_publish_now_sets_flags(video, tokens, yt):
    pid = prepare(video, "youtube")
    approve(pid)
    res = actions.run(pid, dry_run=False)
    assert res["status"] == "published" and res["platform_id"] == "vid123"
    st = yt.inserted[0]["status"]
    assert st == {"privacyStatus": "public", "selfDeclaredMadeForKids": False, "containsSyntheticMedia": True}
    assert yt.inserted[0]["snippet"]["tags"] == ["story", "mystery", "shorts"]
    post = db.get_post(pid)
    assert post["status"] == "published" and post["arms"]["slot"]


def test_youtube_schedule_uses_private_publish_at(video, tokens, yt):
    when = (config.now() + timedelta(hours=5)).replace(microsecond=0)
    pid = prepare(video, "youtube", schedule_at=config.iso(when))
    approve(pid)
    res = actions.run(pid, dry_run=False, fire=True)
    assert res["status"] == "awaiting_live"
    st = yt.inserted[0]["status"]
    assert st["privacyStatus"] == "private"
    assert st["publishAt"] == when.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_youtube_publishing_twice_uploads_once(video, tokens, yt):
    pid = prepare(video, "youtube")
    approve(pid)
    actions.run(pid, dry_run=False)
    again = actions.run(pid, dry_run=False)
    assert again["already_done"] is True and len(yt.inserted) == 1


def test_youtube_dropped_upload_is_found_before_any_retry(video, tokens, monkeypatch):
    post_title = "The Lighthouse Keeper Who Never Slept (Part 1)"
    fake = fakes.FakeYouTube(drop_puts=99, existing=[
        fakes.playlist_item(post_title, "vidFOUND", config.iso(config.now()))])
    monkeypatch.setattr(youtube, "make_http", lambda: fake)
    pid = prepare(video, "youtube")
    approve(pid)
    res = actions.run(pid, dry_run=False)
    assert res["platform_id"] == "vidFOUND" and res["recovered"] is True
    assert len(fake.inserted) == 1                    # one upload session; no second insert


def test_youtube_dropped_upload_not_found_becomes_needs_check(video, tokens, monkeypatch):
    fake = fakes.FakeYouTube(drop_puts=99)
    monkeypatch.setattr(youtube, "make_http", lambda: fake)
    pid = prepare(video, "youtube")
    approve(pid)
    with pytest.raises(GateError, match="outcome unknown"):
        actions.run(pid, dry_run=False)
    assert db.get_post(pid)["status"] == "needs_check"
    with pytest.raises(GateError, match="resolve"):
        actions.run(pid, dry_run=False)
    assert len(fake.inserted) == 1


def test_youtube_cancel_deletes_scheduled_video(video, tokens, monkeypatch):
    fake = fakes.FakeYouTube(privacy="private")
    monkeypatch.setattr(youtube, "make_http", lambda: fake)
    pid = prepare(video, "youtube", schedule_at=config.iso(config.now() + timedelta(hours=5)))
    approve(pid)
    actions.run(pid, dry_run=False, fire=True)
    assert actions.cancel(pid)["deleted_youtube_video"] == "vid123"
    assert fake.deleted == ["vid123"] and db.get_post(pid)["status"] == "cancelled"


def test_youtube_insert_bucket_limit(video, tokens, yt):
    for _ in range(100):
        db.record_call("youtube", "insert")
    pid = prepare(video, "youtube")
    approve(pid)
    with pytest.raises(GateError, match="100 videos.insert"):
        actions.run(pid, dry_run=False)
    assert yt.inserted == []


# ---- Instagram ----

def test_instagram_reel_flow(video, tokens, mock_http, bucket):
    r = fakes.instagram_routes(mock_http)
    pid = prepare(video, "instagram")
    approve(pid)
    res = actions.run(pid, dry_run=False, bucket=bucket)
    assert res["status"] == "published" and res["platform_id"] == "m1"
    assert res["info"]["media_product_type"] == "REELS"
    sent = form(r["create"].calls.last)
    assert sent["media_type"] == "REELS" and sent["is_ai_generated"] == "true"
    assert json.loads(sent["trial_params"]) == {"graduation_strategy": "MANUAL"}
    assert sent["video_url"].startswith("https://bucket.example/")
    assert form(r["publish"].calls.last)["creation_id"] == "c1"
    assert bucket.deleted and not bucket.objects                 # temp copy removed
    assert r["status"].call_count == 2                           # polled until FINISHED


def test_instagram_refuses_when_publishing_limit_used(video, tokens, mock_http, bucket):
    r = fakes.instagram_routes(mock_http, used=50)
    pid = prepare(video, "instagram")
    approve(pid)
    with pytest.raises(GateError, match="content_publishing_limit"):
        actions.run(pid, dry_run=False, bucket=bucket)
    assert r["create"].call_count == 0 and db.get_post(pid)["status"] == "failed"


def test_instagram_container_error_fails_and_cleans_up(video, tokens, mock_http, bucket):
    r = fakes.instagram_routes(mock_http, statuses=("ERROR",))
    pid = prepare(video, "instagram")
    approve(pid)
    with pytest.raises(GateError, match="status ERROR"):
        actions.run(pid, dry_run=False, bucket=bucket)
    assert r["publish"].call_count == 0 and bucket.deleted


def test_instagram_publish_timeout_checks_before_retrying(video, tokens, mock_http, bucket):
    """media_publish times out but did publish: find the media, never call media_publish again."""
    r = fakes.instagram_routes(mock_http, statuses=("FINISHED", "PUBLISHED"),
                               publish=lambda req: (_ for _ in ()).throw(httpx.ReadTimeout("slow")))
    pid = prepare(video, "instagram")
    post = db.get_post(pid)
    from social_publisher.media import caption_with_tags
    mock_http.get(f"{fakes.IG}/1784/media").respond(json={"data": [
        {"id": "m1", "caption": caption_with_tags(post["caption"], post["hashtags"]),
         "timestamp": config.now().strftime("%Y-%m-%dT%H:%M:%S+0000")}]})
    approve(pid)
    res = actions.run(pid, dry_run=False, bucket=bucket)
    assert res["platform_id"] == "m1" and res["recovered"] is True
    assert r["publish"].call_count == 1


def test_instagram_publish_timeout_not_published_is_needs_check(video, tokens, mock_http, bucket):
    r = fakes.instagram_routes(mock_http, statuses=("FINISHED",),
                               publish=lambda req: (_ for _ in ()).throw(httpx.ReadTimeout("slow")))
    pid = prepare(video, "instagram")
    approve(pid)
    with pytest.raises(GateError, match="outcome unknown"):
        actions.run(pid, dry_run=False, bucket=bucket)
    assert db.get_post(pid)["status"] == "needs_check" and r["publish"].call_count == 1


def test_instagram_retry_reuses_live_container(video, tokens, mock_http, bucket):
    r = fakes.instagram_routes(mock_http, statuses=("FINISHED",))
    pid = prepare(video, "instagram")
    approve(pid)
    db.update_post(pid, status="failed", container_id="c1")      # an earlier attempt made the container
    actions.run(pid, dry_run=False, bucket=bucket)
    assert r["create"].call_count == 0 and not bucket.deleted


# ---- TikTok ----

def test_tiktok_inbox_upload(video, tokens, mock_http):
    r = fakes.tiktok_routes(mock_http)
    pid = prepare(video, "tiktok")
    approve(pid)
    res = actions.run(pid, dry_run=False)
    assert res["status"] == "sent_to_inbox" and res["platform_id"] == "v_inbox_file~v2.1"
    assert "AI-generated content" in res["next_step"] and "Forty years she kept it lit" in res["next_step"]
    body = json.loads(r["init"].calls.last.request.content)
    size = video.stat().st_size
    assert body == {"source_info": {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": size,
                                    "total_chunk_count": 1}}
    put = r["put"].calls.last.request
    assert put.headers["Content-Range"] == f"bytes 0-{size - 1}/{size}" and len(put.content) == size
    assert r["init"].calls.last.request.headers["Authorization"] == "Bearer act.fake"


def test_tiktok_init_timeout_is_not_retried(video, tokens, mock_http):
    r = fakes.tiktok_routes(mock_http, init=lambda req: (_ for _ in ()).throw(httpx.ReadTimeout("slow")))
    pid = prepare(video, "tiktok")
    approve(pid)
    with pytest.raises(GateError, match="outcome unknown"):
        actions.run(pid, dry_run=False)
    assert r["init"].call_count == 1 and db.get_post(pid)["status"] == "needs_check"


def test_tiktok_api_error_code_surfaces_verbatim(video, tokens, mock_http):
    fakes.tiktok_routes(mock_http, init=lambda req: fakes._json(
        {"error": {"code": "spam_risk_too_many_pending_share", "message": "cap"}}, 403))
    pid = prepare(video, "tiktok")
    approve(pid)
    with pytest.raises(GateError, match="spam_risk_too_many_pending_share"):
        actions.run(pid, dry_run=False)


def test_tiktok_pending_inbox_cap(video, tokens, mock_http):
    r = fakes.tiktok_routes(mock_http)
    for _ in range(5):
        db.record_call("tiktok", "inbox")
    pid = prepare(video, "tiktok")
    approve(pid)
    with pytest.raises(GateError, match="5 inbox uploads"):
        actions.run(pid, dry_run=False)
    assert r["init"].call_count == 0


def test_tiktok_init_rate_limit_waits(video, tokens, mock_http, monkeypatch):
    fakes.tiktok_routes(mock_http)
    for _ in range(6):
        db.record_call("tiktok", "init")
    waits = []

    def fake_sleep(s):
        waits.append(s)
        with db.connect() as con:          # time passes: the minute's calls age out
            con.execute("UPDATE api_calls SET at='2000-01-01T00:00:00+00:00' WHERE kind='init'")
    pid = prepare(video, "tiktok")
    approve(pid)
    actions.run(pid, dry_run=False, sleep=fake_sleep)
    assert waits and waits[0] == 10


@pytest.mark.parametrize("size, chunks", [
    (4 * tiktok.MB, (4 * tiktok.MB, 1)),            # under 5 MB: whole file
    (50_000_123, (10 * tiktok.MB, 4)),              # remainder merged into the last chunk
    (30 * tiktok.MB, (10 * tiktok.MB, 3)),
])
def test_tiktok_chunking(size, chunks):
    assert tiktok.chunks(size, 10) == chunks
    cs, n = chunks
    rs = list(tiktok.ranges(size, cs, n))
    assert rs[0][0] == 0 and rs[-1][1] == size - 1 and len(rs) == n
    assert all(b[0] == a[1] + 1 for a, b in zip(rs, rs[1:]))
    assert all(5 * tiktok.MB <= last - first + 1 <= 128 * tiktok.MB for first, last in rs) or size < 5 * tiktok.MB


# ---- shared HTTP rules ----

def test_retry_rules(mock_http):
    from social_publisher import net
    seq = [httpx.Response(429, headers={"retry-after": "3"}), httpx.Response(503), httpx.Response(200, json={})]
    route = mock_http.get("https://api.example/read").mock(side_effect=seq)
    waits = []
    with net.client() as http:
        net.request(http, "x", "GET", "https://api.example/read", idempotent=True, sleep=waits.append)
    assert route.call_count == 3 and waits == [3.0, 2.0]
    mock_http.post("https://api.example/write").mock(return_value=httpx.Response(502))
    with net.client() as http, pytest.raises(net.Ambiguous):
        net.request(http, "x", "POST", "https://api.example/write", idempotent=False, sleep=waits.append)
    mock_http.post("https://api.example/bad").respond(400, json={"error": {"code": "invalid_param"}})
    with net.client() as http, pytest.raises(net.ApiError, match="invalid_param"):
        net.request(http, "x", "POST", "https://api.example/bad", idempotent=False)
