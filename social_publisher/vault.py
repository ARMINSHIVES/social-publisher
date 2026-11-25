"""Secrets in the OS keyring through `keyring` (Windows Credential Manager, macOS Keychain, Secret Service).

App credentials (client IDs and secrets, bucket keys) may also come from an environment variable of the same name.
OAuth tokens come only from the keyring: never from the environment, never returned by a tool, never logged.
"""
import json
import os
import time
from contextlib import contextmanager

import keyring
import keyring.errors

from . import config

SERVICE = "social_publisher"
# Credential Manager caps a blob at 2,560 bytes and keyring stores UTF-16, so 1,280 characters.
MAX_CHARS = 1280


def secret(name: str) -> str | None:
    try:
        if v := keyring.get_password(SERVICE, name):
            return v
    except keyring.errors.KeyringError:
        pass
    return os.environ.get(name) or None


def set_secret(name: str, value: str) -> None:
    keyring.set_password(SERVICE, name, value)


def get_token(platform: str) -> dict | None:
    raw = keyring.get_password(SERVICE, f"{platform}_token")
    return json.loads(raw) if raw else None


def put_token(platform: str, tok: dict) -> None:
    """One keyring write holds access and refresh token together, so a rotation is never half-stored."""
    blob = json.dumps(tok, separators=(",", ":"))
    if len(blob) > MAX_CHARS:
        raise ValueError(f"{platform} token is {len(blob)} characters; Credential Manager holds {MAX_CHARS}.")
    # A failed write after a TikTok refresh would lose the only valid refresh token, so retry before giving up.
    for attempt in range(3):
        try:
            keyring.set_password(SERVICE, f"{platform}_token", blob)
            return
        except keyring.errors.PasswordSetError:
            if attempt == 2:
                raise
            time.sleep(0.2)


def delete_token(platform: str) -> None:
    try:
        keyring.delete_password(SERVICE, f"{platform}_token")
    except keyring.errors.PasswordDeleteError:
        pass


@contextmanager
def token_lock(platform: str, timeout_s: float = 30.0):
    """Cross-process lock: the MCP server and the worker must not refresh the same rotating token at once."""
    path = config.state_dir() / f"{platform}.token.lock"
    f = open(path, "a+b")
    try:
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                _lock(f)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"{platform} token lock busy for {timeout_s:.0f} s")
                time.sleep(0.1)
        try:
            yield
        finally:
            _unlock(f)
    finally:
        f.close()


if os.name == "nt":
    import msvcrt

    def _lock(f):
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock(f):
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _lock(f):
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(f):
        fcntl.flock(f, fcntl.LOCK_UN)
