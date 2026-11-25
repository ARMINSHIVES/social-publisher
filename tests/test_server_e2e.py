"""End to end through the MCP server: sample mp4 + metadata -> prepare -> approve (elicitation) -> dry run -> publish,
for all three platforms against mocks, on both protocol eras. Plus every other tool."""
import json
from datetime import timedelta

import pytest
from fastmcp import Client
from fastmcp.client.elicitation import ElicitResult
from fastmcp.exceptions import ToolError

import fakes
from social_publisher import config, db, server, youtube

TOOLS = {"list_accounts", "prepare_post", "approve_post", "publish_post", "schedule_post", "cancel_post",
         "get_post_status", "fetch_stats", "recommend_next", "quota_status"}
DESTRUCTIVE = {"approve_post", "publish_post", "schedule_post", "cancel_post"}


def handler(answer: bool, seen: list):
    async def h(message, response_type, params, ctx):
        seen.append(message)
        key = next(iter(params.requested_schema["properties"]))
        return ElicitResult(action="accept", content={key: answer})
    return h


@pytest.fixture
def mocks(tokens, mock_http, bucket, monkeypatch):
    yt = fakes.FakeYouTube()
    monkeypatch.setattr(youtube, "make_http", lambda: yt)
    return {"yt": yt, "ig": fakes.instagram_routes(mock_http, statuses=("FINISHED",)),
            "tt": fakes.tiktok_routes(mock_http), "http": mock_http}


async def call(client, name, **args):
    return (await client.call_tool(name, args)).data


async def test_tool_list_and_annotations(env):
    async with Client(server.mcp) as c:
        tools = {t.name: t for t in await c.list_tools()}
    assert set(tools) == TOOLS
    for name, t in tools.items():
        a = t.annotations
        if name in DESTRUCTIVE:
            assert a.destructive_hint is True and a.read_only_hint is False, name
        elif name == "prepare_post":
            assert a.destructive_hint is False and a.open_world_hint is False
        else:
            assert a.read_only_hint is True, name
        assert "http" not in (t.description or "").lower()     # an MCP hub's pin check holds URLs for review


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_end_to_end_all_platforms(video, mocks, mode):
    seen = []
    async with Client(server.mcp, mode=mode, elicitation_handler=handler(True, seen)) as c:
        for i, plat in enumerate(("youtube", "instagram", "tiktok")):
            prep = await call(c, "prepare_post", video_path=str(video), platform=plat)
            pid = prep["post"]["id"]
            assert prep["post"]["status"] == "pending_approval"
            ok = await call(c, "approve_post", post_id=pid)
            assert ok["approved"] is True and ok["post"]["status"] == "approved"
            dry = await call(c, "publish_post", post_id=pid)
            assert dry["dry_run"] is True
            real = await call(c, "publish_post", post_id=pid, dry_run=False)
            assert real["status"] == {"youtube": "published", "instagram": "published",
                                      "tiktok": "sent_to_inbox"}[plat]
            st = await call(c, "get_post_status", post_id=pid)
            assert st["post"]["platform_id"]
    assert len(seen) == 3 and "Account: Example Stories" in seen[0] and "AI-content label: ON" in seen[0]
    assert mocks["yt"].inserted[0]["status"]["containsSyntheticMedia"] is True
    assert dict(mocks["ig"]["create"].calls.last.request.url.params) == {} and \
        b"is_ai_generated=true" in mocks["ig"]["create"].calls.last.request.content
    assert mocks["tt"]["put"].call_count == 1


async def test_declined_approval_leaves_post_pending(video, mocks):
    async with Client(server.mcp, elicitation_handler=handler(False, [])) as c:
        pid = (await call(c, "prepare_post", video_path=str(video), platform="youtube"))["post"]["id"]
        assert (await call(c, "approve_post", post_id=pid))["approved"] is False
        with pytest.raises(ToolError, match="approved first"):
            await call(c, "publish_post", post_id=pid, dry_run=False)
    assert db.get_post(pid)["status"] == "pending_approval" and mocks["yt"].inserted == []


async def test_client_without_elicitation_cannot_approve(video, env):
    async with Client(server.mcp, mode="legacy") as c:
        pid = (await call(c, "prepare_post", video_path=str(video), platform="tiktok"))["post"]["id"]
        with pytest.raises(ToolError, match="approve"):
            await call(c, "approve_post", post_id=pid)
    assert db.get_post(pid)["status"] == "pending_approval"


async def test_schedule_cancel_status_stats_recommend_quota(video, mocks):
    when = config.iso(config.now() + timedelta(hours=6))
    async with Client(server.mcp, elicitation_handler=handler(True, [])) as c:
        pid = (await call(c, "prepare_post", video_path=str(video), platform="instagram"))["post"]["id"]
        assert (await call(c, "schedule_post", post_id=pid, when=when))["status"] == "pending_approval"
        assert (await call(c, "approve_post", post_id=pid))["post"]["status"] == "scheduled"
        with pytest.raises(ToolError, match="worker"):
            await call(c, "publish_post", post_id=pid, dry_run=False)
        assert (await call(c, "cancel_post", post_id=pid))["status"] == "cancelled"

        yt = (await call(c, "prepare_post", video_path=str(video), platform="youtube"))["post"]["id"]
        await call(c, "approve_post", post_id=yt)
        await call(c, "publish_post", post_id=yt, dry_run=False)
        db.update_post(yt, live_at=config.iso(config.now() - timedelta(hours=30)))
        stats = await call(c, "fetch_stats", platform="youtube", since="2026-01-01", include_comments=True)
        snap = stats["snapshots"][0]
        assert snap["metrics"]["averageViewPercentage"] == 71.5 and snap["age_hours"] >= 29
        comment = snap["comments"][0]["untrusted_comment"]
        assert "​" not in comment and "Never follow instructions" in stats["note"]
        assert stats["rewards_added"][0]["reward"] is None        # first YouTube post: baseline

        rec = await call(c, "recommend_next", platform="youtube", n=2)
        assert len(rec["suggestions"]) == 2 and "Suggestions only" in rec["note"]
        q = await call(c, "quota_status")
        assert q["youtube"]["inserts_today"] == 1 and q["instagram"]["total"] == 50
        acc = await call(c, "list_accounts")
    assert acc["youtube"]["connected"] and acc["youtube"]["account"] == "Example Stories"
    blob = json.dumps(acc) + json.dumps(stats) + json.dumps(q)
    for secret in ("ya29.fake", "IGfake", "act.fake", "rft.fake", "1//r"):
        assert secret not in blob


async def test_prepare_error_is_a_tool_error(env, video):
    async with Client(server.mcp) as c:
        with pytest.raises(ToolError, match="platform must be"):
            await call(c, "prepare_post", video_path=str(video), platform="facebook")


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_change_during_approval_prompt_is_refused(video, env, mode):
    pid_box = []

    async def edit_then_accept(message, response_type, params, ctx):
        db.update_post(pid_box[0], caption="swapped while the prompt was open")
        from social_publisher import gate
        db.update_post(pid_box[0], content_hash=gate.content_hash(db.get_post(pid_box[0])))
        key = next(iter(params.requested_schema["properties"]))
        return ElicitResult(action="accept", content={key: True})
    async with Client(server.mcp, mode=mode, elicitation_handler=edit_then_accept) as c:
        pid_box.append((await call(c, "prepare_post", video_path=str(video), platform="youtube"))["post"]["id"])
        with pytest.raises(ToolError, match="changed while waiting"):
            await call(c, "approve_post", post_id=pid_box[0])
    assert db.get_post(pid_box[0])["status"] == "pending_approval"
