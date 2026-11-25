"""OAuth: first sign-in through a loopback redirect, then refresh. Tokens go only to the keyring (vault).

Lifetimes (from the platforms' OAuth docs, 2026-11): Google access 1 h, refresh until revoked (Personal audience); Instagram long-lived 60 days,
refreshable once at least 24 h old; TikTok access 2 h, refresh 180 days, and every refresh returns a NEW refresh token
that replaces the old one (tt_oauth_token_mgmt).
"""
import hashlib
import http.server
import json
import secrets
import threading
import time
import urllib.parse
import webbrowser

import httpx

from . import net, vault

GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
                 "https://www.googleapis.com/auth/youtube.force-ssl",       # videos.list/delete, comments
                 "https://www.googleapis.com/auth/yt-analytics.readonly"]
IG_AUTHORIZE = "https://www.instagram.com/oauth/authorize"
IG_CODE_URL = "https://api.instagram.com/oauth/access_token"
IG_GRAPH = "https://graph.instagram.com"
IG_SCOPES = "instagram_business_basic,instagram_business_content_publish"
TT_AUTHORIZE = "https://www.tiktok.com/v2/auth/authorize/"
TT_TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
TT_SCOPES = "user.info.basic,video.upload,video.list"
IG_REFRESH_AFTER_S = 30 * 86400      # refresh at day 30 of 60
IG_MIN_AGE_S = 86400                 # Meta refuses to refresh a token younger than 24 h
EARLY_S = 300                        # refresh access tokens 5 minutes before they expire


class ReauthNeeded(Exception):
    pass


def access_token(platform: str, http: httpx.Client) -> str:
    """A valid access token, refreshed if due. Raises ReauthNeeded when only a new sign-in can help."""
    tok = vault.get_token(platform)
    if not tok:
        raise ReauthNeeded(f"{platform} is not connected: run `python -m social_publisher auth {platform}`")
    if not _due(platform, tok):
        return tok["access_token"]
    with vault.token_lock(platform):
        tok = vault.get_token(platform)    # another process may have refreshed while we waited for the lock
        if _due(platform, tok):
            tok = {"youtube": _refresh_google, "instagram": _refresh_instagram, "tiktok": _refresh_tiktok}[platform](
                tok, http)
            vault.put_token(platform, tok)
    return tok["access_token"]


def _due(platform: str, tok: dict) -> bool:
    now = time.time()
    if platform == "instagram":
        if now >= tok["expires_at"]:
            raise ReauthNeeded("Instagram token expired (60 days without refresh): run `auth instagram` again")
        return now - tok["issued_at"] > IG_REFRESH_AFTER_S
    return now >= tok["expires_at"] - EARLY_S


def _refresh_google(tok: dict, http: httpx.Client) -> dict:
    client = _google_client()
    try:
        r = net.request(http, "youtube", "POST", GOOGLE_TOKEN_URL, idempotent=True, data={
            "client_id": client["client_id"], "client_secret": client["client_secret"],
            "refresh_token": tok["refresh_token"], "grant_type": "refresh_token"})
    except net.ApiError as e:
        if "invalid_grant" in e.body:
            raise ReauthNeeded("Google refresh token was revoked or expired: run `auth youtube` again") from e
        raise
    d = r.json()
    return {**tok, "access_token": d["access_token"], "expires_at": int(time.time()) + int(d.get("expires_in", 3600)),
            # Google may rotate too; keep whichever is newest.
            "refresh_token": d.get("refresh_token", tok["refresh_token"])}


def _refresh_instagram(tok: dict, http: httpx.Client) -> dict:
    if time.time() - tok["issued_at"] < IG_MIN_AGE_S:
        return tok
    r = net.request(http, "instagram", "GET", f"{IG_GRAPH}/refresh_access_token", idempotent=True,
                    params={"grant_type": "ig_refresh_token", "access_token": tok["access_token"]})
    d = r.json()
    now = int(time.time())
    return {**tok, "access_token": d["access_token"], "issued_at": now, "expires_at": now + int(d["expires_in"])}


def _refresh_tiktok(tok: dict, http: httpx.Client) -> dict:
    now = int(time.time())
    if now >= tok["refresh_expires_at"]:
        raise ReauthNeeded("TikTok refresh token expired (180 days): run `auth tiktok` again")
    # Not retried on timeout: a refresh TikTok processed but we never saw has already invalidated the old token.
    try:
        r = net.request(http, "tiktok", "POST", TT_TOKEN_URL, idempotent=False, data={
            "client_key": _need("TIKTOK_CLIENT_KEY"), "client_secret": _need("TIKTOK_CLIENT_SECRET"),
            "grant_type": "refresh_token", "refresh_token": tok["refresh_token"]})
    except net.Ambiguous as e:
        raise ReauthNeeded(f"TikTok token refresh was interrupted ({e}); if the next call fails, run `auth tiktok`") \
            from e
    d = r.json()
    if "access_token" not in d:
        raise net.ApiError("tiktok", r.status_code, r.text)
    return _tiktok_token(d, tok)


def _tiktok_token(d: dict, old: dict | None = None) -> dict:
    now = int(time.time())
    return {"access_token": d["access_token"], "refresh_token": d.get("refresh_token") or old["refresh_token"],
            "expires_at": now + int(d["expires_in"]),
            "refresh_expires_at": now + int(d["refresh_expires_in"]) if "refresh_expires_in" in d
            else old["refresh_expires_at"],
            "open_id": d.get("open_id") or (old or {}).get("open_id"), "scope": d.get("scope") or (old or {}).get("scope")}


def _need(name: str) -> str:
    v = vault.secret(name)
    if not v:
        raise ReauthNeeded(f"{name} is missing: store it with `python -m social_publisher secret set {name}`")
    return v


def _google_client() -> dict:
    raw = json.loads(_need("GOOGLE_CLIENT_SECRETS"))
    return raw.get("installed") or raw


# ---- first sign-in (interactive, run from a terminal) ----

def _loopback(auth_url: str, port: int, state: str, path: str = "/callback") -> dict:
    """Open the browser, wait for the one redirect to 127.0.0.1:port, return its query parameters."""
    got: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            if u.path.rstrip("/") != path.rstrip("/"):
                self.send_response(404)
                self.end_headers()
                return
            got.update({k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Signed in. You can close this tab and go back to the terminal.")

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", port), Handler)
    t = threading.Thread(target=srv.handle_request, daemon=True)
    t.start()
    print(f"Opening the browser. If it doesn't open, visit:\n{auth_url}")
    webbrowser.open(auth_url)
    t.join(timeout=600)
    srv.server_close()
    if not got:
        raise ReauthNeeded("no redirect received within 10 minutes")
    if got.get("state") != state:
        raise ReauthNeeded("state mismatch in the redirect; sign-in refused")
    if "error" in got:
        raise ReauthNeeded(f"sign-in refused: {got.get('error')} {got.get('error_description', '')}")
    return got


def login_youtube() -> dict:
    from google_auth_oauthlib.flow import InstalledAppFlow
    flow = InstalledAppFlow.from_client_config({"installed": _google_client()}, GOOGLE_SCOPES,
                                               autogenerate_code_verifier=True)   # PKCE
    creds = flow.run_local_server(host="127.0.0.1", port=0, open_browser=True, access_type="offline",
                                  prompt="consent")
    tok = {"access_token": creds.token, "refresh_token": creds.refresh_token,
           "expires_at": int(creds.expiry.timestamp()) if creds.expiry else int(time.time()) + 3600}
    with net.client() as http:
        r = net.request(http, "youtube", "GET", "https://www.googleapis.com/youtube/v3/channels", idempotent=True,
                        params={"part": "snippet", "mine": "true"},
                        headers={"Authorization": f"Bearer {tok['access_token']}"})
        items = r.json().get("items") or [{}]
        tok["account"] = items[0].get("snippet", {}).get("title")
    vault.put_token("youtube", tok)
    return {"account": tok["account"]}


def login_instagram(port: int = 8753, pasted_token: str | None = None) -> dict:
    """Loopback sign-in, or a long-lived token generated in the Meta App Dashboard (pasted_token)."""
    with net.client() as http:
        if pasted_token:
            long_tok, expires_in = pasted_token, 60 * 86400
        else:
            state = secrets.token_urlsafe(16)
            # Meta may insist on https redirects; if the dashboard refuses this one, use the pasted-token path.
            redirect = f"http://localhost:{port}/callback"
            q = {"client_id": _need("IG_APP_ID"), "redirect_uri": redirect, "response_type": "code",
                 "scope": IG_SCOPES, "state": state, "enable_fb_login": "false"}
            got = _loopback(f"{IG_AUTHORIZE}?{urllib.parse.urlencode(q)}", port, state)
            code = got["code"].split("#")[0]
            r = net.request(http, "instagram", "POST", IG_CODE_URL, idempotent=False, data={
                "client_id": _need("IG_APP_ID"), "client_secret": _need("IG_APP_SECRET"),
                "grant_type": "authorization_code", "redirect_uri": redirect, "code": code})
            d = r.json()
            short = (d.get("data") or [d])[0]["access_token"]
            r = net.request(http, "instagram", "GET", f"{IG_GRAPH}/access_token", idempotent=True, params={
                "grant_type": "ig_exchange_token", "client_secret": _need("IG_APP_SECRET"), "access_token": short})
            long_tok, expires_in = r.json()["access_token"], int(r.json()["expires_in"])
        me = net.request(http, "instagram", "GET", f"{IG_GRAPH}/me", idempotent=True,
                         params={"fields": "user_id,username", "access_token": long_tok}).json()
    now = int(time.time())
    vault.put_token("instagram", {"access_token": long_tok, "issued_at": now, "expires_at": now + expires_in,
                                  "user_id": str(me["user_id"]), "account": me.get("username")})
    return {"account": me.get("username")}


def login_tiktok(port: int = 8754) -> dict:
    verifier = secrets.token_urlsafe(48)
    # TikTok's desktop PKCE takes the hex SHA-256 of the verifier, not base64url (from TikTok's desktop Login Kit
    # page, which is not in the saved docs; if sign-in fails with invalid code_challenge, switch to S256 base64url).
    challenge = hashlib.sha256(verifier.encode()).hexdigest()
    state = secrets.token_urlsafe(16)
    redirect = f"http://localhost:{port}/callback"
    q = {"client_key": _need("TIKTOK_CLIENT_KEY"), "response_type": "code", "scope": TT_SCOPES,
         "redirect_uri": redirect, "state": state, "code_challenge": challenge, "code_challenge_method": "S256"}
    got = _loopback(f"{TT_AUTHORIZE}?{urllib.parse.urlencode(q)}", port, state)
    with net.client() as http:
        r = net.request(http, "tiktok", "POST", TT_TOKEN_URL, idempotent=False, data={
            "client_key": _need("TIKTOK_CLIENT_KEY"), "client_secret": _need("TIKTOK_CLIENT_SECRET"),
            "code": got["code"], "grant_type": "authorization_code", "redirect_uri": redirect,
            "code_verifier": verifier})
    tok = _tiktok_token(r.json())
    vault.put_token("tiktok", tok)
    return {"open_id": tok["open_id"], "scope": tok["scope"]}

