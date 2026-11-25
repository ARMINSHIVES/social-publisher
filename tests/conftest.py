"""Fixtures: a fresh state dir, an in-memory keyring with fake tokens, a real tiny mp4, and HTTP mocks.

Nothing here reaches a real platform: respx intercepts every httpx request, and YouTube's googleapiclient gets a
scripted httplib2 stand-in.
"""
import json
import shutil
import subprocess
import time
from pathlib import Path

import keyring
import keyring.backend
import pytest
import respx

ROOT = Path(__file__).resolve().parent.parent
SAMPLE_META = ROOT / "samples" / "sample_story.json"


class MemoryKeyring(keyring.backend.KeyringBackend):
    priority = 1

    def __init__(self):
        super().__init__()
        self.store = {}

    def get_password(self, service, username):
        return self.store.get((service, username))

    def set_password(self, service, username, password):
        self.store[(service, username)] = password

    def delete_password(self, service, username):
        self.store.pop((service, username), None)


@pytest.fixture(scope="session")
def master_mp4(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("media") / "master.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=360x640:rate=30", "-f", "lavfi",
                    "-i", "sine=frequency=440", "-t", "4", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    "-shortest", str(out)], check=True, timeout=120)
    return out


@pytest.fixture
def env(tmp_path, monkeypatch):
    state = tmp_path / "state"
    cfg = (ROOT / "config.toml").read_text(encoding="utf-8").replace("quiet_hours = [0, 7]", "quiet_hours = [0, 0]")
    cfg = cfg.replace('endpoint_url = ""', 'endpoint_url = "https://bucket.example"')
    (tmp_path / "config.toml").write_text(cfg, encoding="utf-8")
    monkeypatch.setenv("SOCIAL_PUBLISHER_STATE", str(state))
    monkeypatch.setenv("SOCIAL_PUBLISHER_CONFIG", str(tmp_path / "config.toml"))
    kr = MemoryKeyring()
    keyring.set_keyring(kr)
    monkeypatch.setattr("time.sleep", lambda s: None)
    import googleapiclient.http
    monkeypatch.setattr(googleapiclient.http.time, "sleep", lambda s: None)
    return tmp_path


@pytest.fixture
def video(env, master_mp4) -> Path:
    """A per-test copy of the sample mp4 with the sample metadata beside it."""
    v = env / "sample_story.mp4"
    shutil.copy(master_mp4, v)
    shutil.copy(SAMPLE_META, v.with_suffix(".json"))
    return v


@pytest.fixture
def tokens(env):
    from social_publisher import vault
    now = int(time.time())
    vault.set_secret("GOOGLE_CLIENT_SECRETS", json.dumps({"installed": {"client_id": "cid", "client_secret": "cs"}}))
    vault.set_secret("TIKTOK_CLIENT_KEY", "tk")
    vault.set_secret("TIKTOK_CLIENT_SECRET", "ts")
    vault.put_token("youtube", {"access_token": "ya29.fake", "refresh_token": "1//r", "expires_at": now + 3600,
                                "account": "Example Stories"})
    vault.put_token("instagram", {"access_token": "IGfake", "issued_at": now - 3600, "expires_at": now + 59 * 86400,
                                  "user_id": "1784", "account": "example.stories"})
    vault.put_token("tiktok", {"access_token": "act.fake", "refresh_token": "rft.fake", "expires_at": now + 7000,
                               "refresh_expires_at": now + 170 * 86400, "open_id": "oid", "scope": "video.upload"})
    return vault


@pytest.fixture
def mock_http():
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        yield router


class FakeBucket:
    def __init__(self):
        self.objects, self.deleted = {}, []

    def put(self, path):
        key = f"tmp/{path.name}"
        self.objects[key] = path
        return key, f"https://bucket.example/{key}?X-Amz-Signature=sig"

    def delete(self, key):
        self.deleted.append(key)
        self.objects.pop(key, None)


@pytest.fixture
def bucket(monkeypatch):
    b = FakeBucket()
    monkeypatch.setattr("social_publisher.storage.Bucket", lambda *a, **k: b)
    return b


def approve(post_id: str) -> dict:
    from social_publisher import db, gate
    return gate.approve(db.get_post(post_id), by="test")


def prepare(video: Path, platform: str, **kw) -> str:
    from social_publisher import gate
    return gate.prepare(str(video), platform, **kw)["post"]["id"]
