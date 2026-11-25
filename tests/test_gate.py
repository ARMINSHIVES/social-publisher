"""prepare_post validation, the hash lock, caps, spacing, quiet hours, rescheduling and dry run."""
import json
from datetime import timedelta

import pytest

from conftest import approve, prepare
from social_publisher import actions, config, db, gate
from social_publisher.gate import GateError


def later(hours: float) -> str:
    return config.iso(config.now() + timedelta(hours=hours))


def test_prepare_queues_pending_with_ai_flag_and_arms(video):
    res = gate.prepare(str(video), "instagram")
    post = db.get_post(res["post"]["id"])
    assert post["status"] == "pending_approval"
    assert post["options"]["ai_generated"] is True and post["options"]["trial_reel"] == "MANUAL"
    assert post["caption"].startswith("Forty years. One light.")          # platform override used
    assert post["arms"] == {"hook": "stakes_first", "topic": "mystery", "length": "under_30"}
    assert post["probe"]["width"] == 360 and post["probe"]["height"] == 640


def test_ai_flag_cannot_be_cleared(video):
    meta = json.loads(video.with_suffix(".json").read_text())
    meta["ai_generated"] = False
    video.with_suffix(".json").write_text(json.dumps(meta))
    res = gate.prepare(str(video), "youtube")
    assert res["post"]["options"]["ai_generated"] is True
    assert any("set anyway" in w for w in res["warnings"])


@pytest.mark.parametrize("change, msg", [
    ({"watermark_free": False}, "watermark_free"),
    ({"licences": []}, "licences"),
    ({"schema_version": 2}, "schema_version"),
])
def test_prepare_rejects_bad_metadata(video, change, msg):
    meta = {**json.loads(video.with_suffix(".json").read_text()), **change}
    video.with_suffix(".json").write_text(json.dumps(meta))
    with pytest.raises(GateError, match=msg):
        gate.prepare(str(video), "youtube")


def test_prepare_rejects_platform_limits(video):
    with pytest.raises(GateError, match="'<' and '>'"):
        gate.prepare(str(video), "youtube", title="Part <1>")
    with pytest.raises(GateError, match="2200"):
        gate.prepare(str(video), "instagram", caption="x" * 2300)
    with pytest.raises(GateError, match="Instagram only"):
        gate.prepare(str(video), "youtube", trial_reel="MANUAL")


def test_file_change_after_approval_blocks_publish(video):
    pid = prepare(video, "youtube")
    approve(pid)
    with open(video, "ab") as f:
        f.write(b"\0")
    with pytest.raises(GateError, match="video file changed"):
        actions.run(pid, dry_run=True)


def test_caption_change_after_approval_blocks_publish(video):
    pid = prepare(video, "instagram")
    approve(pid)
    db.update_post(pid, caption="a different caption")
    with pytest.raises(GateError, match="caption"):
        actions.run(pid, dry_run=True)


def test_publish_needs_approval(video):
    pid = prepare(video, "youtube")
    with pytest.raises(GateError, match="approved first"):
        actions.run(pid, dry_run=True)


def test_daily_cap_and_spacing(video):
    times = [later(3), later(6), later(9)]
    for t in times:
        pid = prepare(video, "tiktok", schedule_at=t)
        approve(pid)
    # 2 h spacing: 4 h after start collides with the 3 h post
    p = db.get_post(prepare(video, "tiktok"))
    with pytest.raises(GateError, match="minimum spacing"):
        gate.check_slot(p, config.parse_time(later(4)))
    # three posts already live in the 24 h before +12 h: the cap of 3 is full
    with pytest.raises(GateError, match="daily cap"):
        gate.check_slot(p, config.parse_time(later(12)))
    # other platforms are unaffected
    yt = db.get_post(prepare(video, "youtube"))
    gate.check_slot(yt, config.parse_time(later(4)))


def test_quiet_hours(video, env):
    cfg = env / "config.toml"
    cfg.write_text(cfg.read_text().replace("quiet_hours = [0, 0]", "quiet_hours = [0, 24]"))
    p = db.get_post(prepare(video, "youtube"))
    with pytest.raises(GateError, match="quiet hours"):
        gate.check_slot(p, config.now())


def test_reschedule_to_new_time_needs_reapproval(video):
    t1, t2 = later(5), later(8)
    pid = prepare(video, "instagram", schedule_at=t1)
    assert approve(pid)["status"] == "scheduled"
    assert gate.reschedule(db.get_post(pid), t1)["status"] == "scheduled"
    assert gate.reschedule(db.get_post(pid), t2)["status"] == "pending_approval"
    assert approve(pid)["approved_schedule_at"] == config.iso(config.parse_time(t2))


def test_dry_run_sends_nothing_and_keeps_state(video, mock_http):
    pid = prepare(video, "youtube")
    approve(pid)
    res = actions.run(pid)                       # dry_run defaults to True
    assert res["dry_run"] is True
    st = res["requests"][0]["body"]["status"]
    assert st["containsSyntheticMedia"] is True and st["privacyStatus"] == "public"
    assert db.get_post(pid)["status"] == "approved"
    assert mock_http.calls.call_count == 0


def test_dry_run_plans_flags_for_each_platform(video):
    ig, tt = prepare(video, "instagram"), prepare(video, "tiktok", schedule_at=later(5))
    approve(ig), approve(tt)
    reqs = actions.run(ig)["requests"]
    params = next(r for r in reqs if r["call"] == "POST /{ig-id}/media")["params"]
    assert params["is_ai_generated"] == "true" and json.loads(params["trial_params"]) == {
        "graduation_strategy": "MANUAL"}
    tt_plan = actions.run(tt)["requests"]
    assert "AI-generated content" in tt_plan[-1]["do"]
