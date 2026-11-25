"""HTTP with backoff, error text passed through verbatim, and tokens kept out of every message."""
import re
import time

import httpx

TIMEOUT = httpx.Timeout(30.0, connect=10.0)
RETRY_STATUS = {429, 500, 502, 503, 504}
_SECRET = re.compile(r"(access_token|refresh_token|client_secret|upload_token)=[^&\s\"']+", re.I)


class ApiError(Exception):
    def __init__(self, platform: str, status: int | None, body: str):
        self.platform, self.status, self.body = platform, status, redact(body)
        super().__init__(f"{platform} API error {status}: {self.body[:800]}")


class Ambiguous(Exception):
    """A write timed out or the connection dropped: the platform may or may not have done it."""


def redact(text: str) -> str:
    return _SECRET.sub(r"\1=[redacted]", text or "")


def client() -> httpx.Client:
    return httpx.Client(timeout=TIMEOUT, follow_redirects=False)


def request(http: httpx.Client, platform: str, method: str, url: str, *, idempotent: bool, tries: int = 3,
            sleep=time.sleep, **kw) -> httpx.Response:
    """Retry 429/5xx with exponential backoff. A non-idempotent call that times out raises Ambiguous instead of
    retrying, so the caller can look on the platform before trying again."""
    for attempt in range(tries):
        wait = 2.0 ** attempt
        try:
            r = http.request(method, url, **kw)
        except (httpx.TimeoutException, httpx.NetworkError) as e:
            if not idempotent:
                raise Ambiguous(f"{platform} {method} timed out or dropped: {type(e).__name__}") from e
            if attempt == tries - 1:
                raise ApiError(platform, None, f"{type(e).__name__} after {tries} tries") from e
        else:
            last = attempt == tries - 1
            if r.status_code not in RETRY_STATUS or last:
                if r.status_code >= 400:
                    raise ApiError(platform, r.status_code, r.text)
                return r
            # 429 means the platform refused before acting; a 5xx on a write may have acted.
            if not idempotent and r.status_code != 429:
                raise Ambiguous(f"{platform} {method} returned {r.status_code}; the write may have happened")
            wait = max(wait, float(r.headers.get("retry-after") or 0))
        sleep(wait)
    raise AssertionError("unreachable")
