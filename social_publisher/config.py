"""Paths and settings. Everything lives under the repository folder unless SOCIAL_PUBLISHER_STATE says otherwise."""
import os
import tomllib
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLATFORMS = ("youtube", "instagram", "tiktok")
# Platform ceilings from the docs (TikTok's Content Posting API allows 5 pending inbox shares).
HARD_DAILY = {"youtube": 100, "instagram": 50, "tiktok": 5}


def state_dir() -> Path:
    p = Path(os.environ.get("SOCIAL_PUBLISHER_STATE", ROOT / "state"))
    p.mkdir(parents=True, exist_ok=True)
    return p


def load(path: Path | None = None) -> dict:
    path = path or Path(os.environ.get("SOCIAL_PUBLISHER_CONFIG", ROOT / "config.toml"))
    cfg = tomllib.loads(path.read_text(encoding="utf-8"))
    for plat in PLATFORMS:
        caps = cfg.setdefault("caps", {}).setdefault(plat, {})
        caps["daily"] = max(0, min(int(caps.get("daily", 3)), HARD_DAILY[plat]))
        caps.setdefault("min_gap_hours", 2)
    cfg.setdefault("quiet_hours", [0, 0])
    return cfg


def now() -> datetime:
    return datetime.now(timezone.utc)


def parse_time(value: str) -> datetime:
    """ISO 8601. A time without an offset is taken as the laptop's local time."""
    t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = t.astimezone()
    return t.astimezone(timezone.utc)


def iso(t: datetime | None) -> str | None:
    return t.astimezone(timezone.utc).isoformat(timespec="seconds") if t else None
