"""Dashboard sign-in: one administrator password, stored hashed under GUARDIAN_HOME.

A fresh install starts with a setup password (`guardian`, or GUARDIAN_SETUP_PASSWORD). It works
only from this machine, and only to choose a real password: until that is done every other page
and API answers "change the setup password first". `guardian password` sets or resets it from the
terminal.

Sessions are signed cookies (HttpOnly, SameSite=Strict), valid for 12 hours. Changing the password
rotates the signing key, which signs out every browser. Webhooks keep their own secrets and do not
use this sign-in.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_SETUP_PASSWORD = "guardian"
COOKIE = "guardian_session"
SESSION_S = 12 * 3600
MIN_LENGTH = 10
LOCAL = {"127.0.0.1", "::1", "localhost", "testclient"}


class AuthError(ValueError):
    pass


def _hash(password: str, salt: bytes) -> str:
    return hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32).hex()


@dataclass
class Account:
    user: str
    salt: str
    hash: str
    must_change: bool
    key: str  # signs session cookies; rotated on every password change
    changed_at: float = 0.0


class Auth:
    def __init__(self, home: Path, setup_password: str | None = None):
        self.path = Path(home) / "auth.json"
        self._setup = setup_password or os.environ.get("GUARDIAN_SETUP_PASSWORD") or DEFAULT_SETUP_PASSWORD
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}

    # ------------------------------------------------------------------ the account file

    def account(self) -> Account:
        try:
            data = json.loads(self.path.read_text())
            return Account(**data)
        except (OSError, ValueError, TypeError):
            return self._write(self._setup, must_change=True)

    def _write(self, password: str, must_change: bool) -> Account:
        salt = secrets.token_bytes(16)
        acct = Account("admin", salt.hex(), _hash(password, salt), must_change, secrets.token_hex(32), time.time())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(acct.__dict__))
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)
        return acct

    def check_password(self, password: str) -> bool:
        acct = self.account()
        return hmac.compare_digest(_hash(password, bytes.fromhex(acct.salt)), acct.hash)

    def set_password(self, new: str, current: str | None = None) -> Account:
        """Choose a new password. `current` is required unless called from the terminal (None)."""
        with self._lock:
            if current is not None and not self.check_password(current):
                raise AuthError("the current password is wrong")
            problem = weak(new, self._setup)
            if problem:
                raise AuthError(problem)
            return self._write(new, must_change=False)

    def reset(self) -> Account:
        """Back to the setup password (`guardian password --reset`)."""
        with self._lock:
            return self._write(self._setup, must_change=True)

    # ------------------------------------------------------------------ sign-in and sessions

    def login(self, password: str, client: str) -> str:
        """A session cookie value, or AuthError. Five wrong passwords lock the client out for a minute."""
        now = time.monotonic()
        with self._lock:
            recent = [t for t in self._failures.get(client, []) if now - t < 60]
            self._failures[client] = recent
            if len(recent) >= 5:
                raise AuthError("too many attempts; wait a minute")
        acct = self.account()
        if acct.must_change and client not in LOCAL:
            raise AuthError("the setup password only works on this machine (http://127.0.0.1); "
                            "sign in there once and choose a password, or run `guardian password`")
        if not self.check_password(password):
            with self._lock:
                self._failures.setdefault(client, []).append(now)
            raise AuthError("wrong password")
        with self._lock:
            self._failures.pop(client, None)
        return self.session(acct)

    def session(self, acct: Account | None = None) -> str:
        acct = acct or self.account()
        body = f"{int(time.time()) + SESSION_S}.{secrets.token_hex(8)}"
        return body + "." + hmac.new(acct.key.encode(), body.encode(), hashlib.sha256).hexdigest()

    def valid(self, cookie: str | None) -> bool:
        if not cookie or cookie.count(".") != 2:
            return False
        body, sig = cookie.rsplit(".", 1)
        expected = hmac.new(self.account().key.encode(), body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            return False
        try:
            return int(body.split(".")[0]) > time.time()
        except ValueError:
            return False

    def state(self, cookie: str | None) -> dict[str, Any]:
        acct = self.account()
        return {"signed_in": self.valid(cookie), "must_change": acct.must_change, "user": acct.user,
                "setup_is_default": self._setup == DEFAULT_SETUP_PASSWORD}


def weak(password: str, setup: str = DEFAULT_SETUP_PASSWORD) -> str | None:
    if len(password) < MIN_LENGTH:
        return f"use at least {MIN_LENGTH} characters"
    if password == setup or password.lower() in {"guardian", "password", "passw0rd", "1234567890", "admin12345"}:
        return "choose a password other than the setup password"
    if len(set(password)) < 4:
        return "that password is too easy to guess"
    return None
