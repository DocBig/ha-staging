"""Login (scrypt-Hash), signierte Session-Cookies, CSRF-Token, Sperre nach Fehlversuchen."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path

COOKIE = "hastage_session"
SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}
MAX_FAILS = 5
LOCK_SECONDS = 120


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(pw.encode(), salt=salt, **SCRYPT)
    return f"scrypt${SCRYPT['n']}${SCRYPT['r']}${SCRYPT['p']}${_b64(salt)}${_b64(dk)}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, dk = stored.strip().split("$")
        if algo != "scrypt":
            return False
        calc = hashlib.scrypt(pw.encode(), salt=_unb64(salt), n=int(n), r=int(r), p=int(p),
                              dklen=len(_unb64(dk)))
        return hmac.compare_digest(calc, _unb64(dk))
    except (ValueError, TypeError):
        return False


def write_password(web_dir: Path, pw: str) -> None:
    web_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = web_dir / "passwd"
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(hash_password(pw) + "\n")
    os.replace(tmp, path)


def load_secret(web_dir: Path) -> bytes:
    path = web_dir / "secret"
    if not path.exists():
        web_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(secrets.token_hex(32))
    return bytes.fromhex(path.read_text().strip())


class Auth:
    def __init__(self, web_dir: Path, session_hours: int):
        self.web_dir = web_dir
        self.secret = load_secret(web_dir)
        self.ttl = session_hours * 3600
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    @property
    def configured(self) -> bool:
        return (self.web_dir / "passwd").is_file()

    # ---------------------------------------------------------------- Fehlversuche
    def locked(self, ip: str) -> int:
        with self._lock:
            now = time.time()
            fails = [t for t in self._fails.get(ip, []) if now - t < LOCK_SECONDS]
            self._fails[ip] = fails
            if len(fails) >= MAX_FAILS:
                return int(LOCK_SECONDS - (now - fails[0])) + 1
            return 0

    def fail(self, ip: str) -> None:
        with self._lock:
            self._fails.setdefault(ip, []).append(time.time())

    def check_password(self, pw: str) -> bool:
        try:
            stored = (self.web_dir / "passwd").read_text()
        except OSError:
            return False
        return verify_password(pw, stored)

    # ---------------------------------------------------------------- Sessions
    def _sign(self, payload: bytes) -> str:
        return _b64(hmac.new(self.secret, payload, hashlib.sha256).digest())

    def new_session(self) -> tuple[str, str]:
        csrf = secrets.token_urlsafe(24)
        payload = json.dumps({"exp": int(time.time()) + self.ttl, "csrf": csrf},
                             separators=(",", ":")).encode()
        return f"{_b64(payload)}.{self._sign(payload)}", csrf

    def read_session(self, cookie: str | None) -> dict | None:
        if not cookie or "." not in cookie:
            return None
        body, sig = cookie.rsplit(".", 1)
        try:
            payload = _unb64(body)
        except ValueError:
            return None
        if not hmac.compare_digest(sig, self._sign(payload)):
            return None
        try:
            data = json.loads(payload)
        except ValueError:
            return None
        if data.get("exp", 0) < time.time():
            return None
        return data
