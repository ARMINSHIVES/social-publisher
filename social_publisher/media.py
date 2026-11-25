"""Video probing, file hashing, the story-video metadata format (samples/sample_story.json), and per-platform limits."""
import hashlib
import json
import shutil
import subprocess
from pathlib import Path

# Limits from the saved official docs (YouTube Data API, Instagram Graph API media reference, TikTok media transfer and direct post guides).
LIMITS = {
    "youtube": {"max_bytes": 256 * 1024**3, "title_chars": 100, "description_bytes": 5000, "tags_chars": 500},
    "instagram": {"max_bytes": 300 * 1024**2, "min_s": 3, "max_s": 900, "fps": (23, 60), "caption_chars": 2200,
                  "hashtags": 30, "codecs": {"h264", "hevc"}},
    "tiktok": {"max_bytes": 4 * 1024**3, "max_s": 600, "fps": (23, 60), "px": (360, 4096),
               "caption_utf16": 2200, "codecs": {"h264", "hevc", "vp8", "vp9"}},
}
SCHEMA_VERSION = 1


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def probe(path: Path) -> dict:
    exe = shutil.which("ffprobe")
    if not exe:
        raise RuntimeError("ffprobe not found on PATH; install FFmpeg (winget install Gyan.FFmpeg).")
    out = subprocess.run([exe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
                         capture_output=True, text=True, timeout=60)
    if out.returncode != 0:
        raise ValueError(f"ffprobe can't read {path.name}: {out.stderr.strip()[:300]}")
    data = json.loads(out.stdout)
    v = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    if v is None:
        raise ValueError(f"{path.name} has no video stream")
    num, _, den = (v.get("avg_frame_rate") or "0/1").partition("/")
    fps = float(num) / float(den or 1) if float(den or 1) else 0.0
    return {"duration_s": round(float(data["format"].get("duration", 0)), 2), "width": int(v["width"]),
            "height": int(v["height"]), "codec": v.get("codec_name", ""), "fps": round(fps, 2),
            "size_bytes": path.stat().st_size,
            "has_audio": any(s.get("codec_type") == "audio" for s in data.get("streams", []))}


def length_bucket(seconds: float) -> str:
    for limit, name in ((30, "under_30"), (60, "30_60"), (90, "60_90"), (180, "90_180")):
        if seconds < limit:
            return name
    return "long"


def load_metadata(path: Path) -> dict:
    meta = json.loads(path.read_text(encoding="utf-8"))
    if meta.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"{path.name}: schema_version must be {SCHEMA_VERSION}")
    for key in ("title", "description"):
        if not isinstance(meta.get(key), str) or not meta[key].strip():
            raise ValueError(f"{path.name}: '{key}' is required")
    return meta


def for_platform(meta: dict, platform: str) -> dict:
    """Top-level fields with the platform's overrides from meta['platforms'][platform] on top."""
    merged = {k: v for k, v in meta.items() if k != "platforms"}
    merged.update((meta.get("platforms") or {}).get(platform) or {})
    return merged


def check(platform: str, info: dict, title: str, caption: str, hashtags: list[str], meta: dict) -> tuple[list, list]:
    """(errors, warnings). Errors block prepare_post; warnings go in the preview."""
    lim, errs, warns = LIMITS[platform], [], []
    if info["size_bytes"] > lim["max_bytes"]:
        errs.append(f"file is {info['size_bytes'] / 1e6:.0f} MB; {platform} allows {lim['max_bytes'] / 1e6:.0f} MB")
    if meta.get("watermark_free") is not True:
        errs.append("metadata must state watermark_free: true (no logos or other apps' watermarks)")
    if not meta.get("licences"):
        errs.append("metadata 'licences' is empty: list every music, SFX, font and footage asset with its licence")
    if not meta.get("decision_log"):
        warns.append("no decision_log: YouTube's inauthentic-content policy favours a record of human creative choices")
    if meta.get("ai_generated") is False:
        warns.append("metadata says ai_generated=false; the AI-content flag is set anyway (policy: always on)")
    lo, hi = lim.get("fps", (0, 1000))
    if not lo <= info["fps"] <= hi:
        errs.append(f"{info['fps']} fps; {platform} needs {lo}-{hi}")
    if "codecs" in lim and info["codec"] not in lim["codecs"]:
        errs.append(f"codec {info['codec']}; {platform} accepts {', '.join(sorted(lim['codecs']))}")
    if "min_s" in lim and info["duration_s"] < lim["min_s"]:
        errs.append(f"{info['duration_s']} s is shorter than {lim['min_s']} s")
    if "max_s" in lim and info["duration_s"] > lim["max_s"]:
        errs.append(f"{info['duration_s']} s is longer than {lim['max_s']} s")
    if platform == "youtube":
        if not title or len(title) > lim["title_chars"]:
            errs.append(f"title must be 1-{lim['title_chars']} characters (has {len(title)})")
        if len(caption.encode()) > lim["description_bytes"]:
            errs.append(f"description is {len(caption.encode())} bytes; limit {lim['description_bytes']}")
        if "<" in title + caption or ">" in title + caption:
            errs.append("YouTube rejects '<' and '>' in titles and descriptions")
        if sum(len(t) for t in hashtags) > lim["tags_chars"]:
            errs.append(f"tags exceed {lim['tags_chars']} characters in total")
        if info["duration_s"] <= 180 and info["height"] > info["width"]:
            warns.append("vertical and at most 3 minutes: YouTube should file it as a Short; check in Studio")
    elif platform == "instagram":
        text = caption_with_tags(caption, hashtags)
        if len(text) > lim["caption_chars"]:
            errs.append(f"caption is {len(text)} characters; limit {lim['caption_chars']}")
        if text.count("#") > lim["hashtags"]:
            errs.append(f"more than {lim['hashtags']} hashtags")
        if abs(info["width"] / info["height"] - 9 / 16) > 0.02:
            warns.append("not 9:16; Instagram will crop or pad the Reel")
    else:
        text = caption_with_tags(caption, hashtags)
        if len(text.encode("utf-16-le")) // 2 > lim["caption_utf16"]:
            errs.append(f"caption exceeds {lim['caption_utf16']} UTF-16 units")
        px_lo, px_hi = lim["px"]
        if not (px_lo <= min(info["width"], info["height"]) and max(info["width"], info["height"]) <= px_hi):
            errs.append(f"{info['width']}x{info['height']}; TikTok needs {px_lo}-{px_hi} px per side")
        if info["duration_s"] > 180:
            warns.append("over 3 minutes: only some TikTok accounts can post this length")
    return errs, warns


def caption_with_tags(caption: str, hashtags: list[str]) -> str:
    tags = " ".join(t if t.startswith("#") else f"#{t}" for t in hashtags)
    return f"{caption}\n\n{tags}".strip() if tags else caption
