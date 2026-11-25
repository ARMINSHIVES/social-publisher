"""Token refresh per platform, TikTok refresh-token rotation, the cross-process lock, and keeping tokens out of
tool output."""
import threading
import time

import httpx
import pytest

from social_publisher import net, oauth, vault


def expire(platform, **fields):
    tok = vault.get_token(platform)
    vault.put_token(platform, {**tok, **fields})


def test_valid_tokens_are_used_without_refresh(tokens, mock_http):
    with net.client() as http:
        assert oauth.access_token("tiktok", http) == "act.fake"
        assert oauth.access_token("youtube", http) == "ya29.fake"
    assert mock_http.calls.call_count == 0


def test_tiktok_refresh_rotates_and_stores_new_refresh_token(tokens, mock_http):
    expire("tiktok", expires_at=int(time.time()) + 10)
    route = mock_http.post(oauth.TT_TOKEN_URL).respond(json={
        "access_token": "act.new", "refresh_token": "rft.new", "expires_in": 7200, "refresh_expires_in": 15552000,
        "open_id": "oid", "scope": "video.upload"})
    with net.client() as http:
        assert oauth.access_token("tiktok", http) == "act.new"
    sent = dict(httpx.QueryParams(route.calls.last.request.content.decode()))
    assert sent["refresh_token"] == "rft.fake" and sent["grant_type"] == "refresh_token"
    stored = vault.get_token("tiktok")
    assert stored["refresh_token"] == "rft.new" and stored["access_token"] == "act.new"
    # the next refresh must send the rotated token, not the old one
    expire("tiktok", expires_at=int(time.time()) + 10)
    route.respond(json={"access_token": "act.3", "refresh_token": "rft.3", "expires_in": 7200,
                        "refresh_expires_in": 15552000})
    with net.client() as http:
        oauth.access_token("tiktok", http)
    assert dict(httpx.QueryParams(route.calls.last.request.content.decode()))["refresh_token"] == "rft.new"


def test_concurrent_refresh_happens_once(tokens, mock_http):
    """Two callers find the token due at the same time; the lock lets one refresh and the other reuse it."""
    expire("tiktok", expires_at=int(time.time()) + 10)
    gate = threading.Event()

    def slow(req):
        gate.wait(2)
        return httpx.Response(200, json={"access_token": "act.once", "refresh_token": "rft.once",
                                         "expires_in": 7200, "refresh_expires_in": 15552000})
    route = mock_http.post(oauth.TT_TOKEN_URL).mock(side_effect=slow)
    got = []

    def call():
        with net.client() as http:
            got.append(oauth.access_token("tiktok", http))
    threads = [threading.Thread(target=call) for _ in range(2)]
    for t in threads:
        t.start()
    gate.set()
    for t in threads:
        t.join(10)
    assert got == ["act.once", "act.once"]
    assert route.call_count == 1


def test_tiktok_refresh_timeout_is_not_retried(tokens, mock_http):
    expire("tiktok", expires_at=int(time.time()) + 10)
    route = mock_http.post(oauth.TT_TOKEN_URL).mock(side_effect=httpx.ReadTimeout("slow"))
    with net.client() as http, pytest.raises(oauth.ReauthNeeded, match="interrupted"):
        oauth.access_token("tiktok", http)
    assert route.call_count == 1
    assert vault.get_token("tiktok")["refresh_token"] == "rft.fake"


def test_tiktok_expired_refresh_token_needs_reauth(tokens):
    expire("tiktok", expires_at=0, refresh_expires_at=0)
    with net.client() as http, pytest.raises(oauth.ReauthNeeded, match="180 days"):
        oauth.access_token("tiktok", http)


def test_google_refresh_and_invalid_grant(tokens, mock_http):
    expire("youtube", expires_at=int(time.time()))
    route = mock_http.post(oauth.GOOGLE_TOKEN_URL).respond(json={"access_token": "ya29.new", "expires_in": 3599})
    with net.client() as http:
        assert oauth.access_token("youtube", http) == "ya29.new"
    assert vault.get_token("youtube")["refresh_token"] == "1//r"       # kept when Google doesn't rotate
    expire("youtube", expires_at=int(time.time()))
    route.respond(400, json={"error": "invalid_grant"})
    with net.client() as http, pytest.raises(oauth.ReauthNeeded, match="revoked"):
        oauth.access_token("youtube", http)


def test_instagram_refreshes_after_30_days_not_before_24_hours(tokens, mock_http):
    route = mock_http.get(f"{oauth.IG_GRAPH}/refresh_access_token").respond(
        json={"access_token": "IGnew", "token_type": "bearer", "expires_in": 5183944})
    with net.client() as http:
        assert oauth.access_token("instagram", http) == "IGfake"          # 1 h old: not due
        expire("instagram", issued_at=int(time.time()) - 31 * 86400)
        assert oauth.access_token("instagram", http) == "IGnew"
    assert route.call_count == 1
    assert vault.get_token("instagram")["expires_at"] > time.time() + 59 * 86400
    expire("instagram", expires_at=int(time.time()) - 1)
    with net.client() as http, pytest.raises(oauth.ReauthNeeded, match="expired"):
        oauth.access_token("instagram", http)


def test_missing_token_says_how_to_connect(env):
    with net.client() as http, pytest.raises(oauth.ReauthNeeded, match="auth youtube"):
        oauth.access_token("youtube", http)


def test_oversized_token_is_refused(env):
    with pytest.raises(ValueError, match="Credential Manager"):
        vault.put_token("youtube", {"access_token": "x" * 2000})


def test_errors_are_redacted():
    e = net.ApiError("instagram", 400, "bad request for ...?access_token=IGsecret123&x=1")
    assert "IGsecret123" not in str(e)
