from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
import time
from collections import defaultdict, deque
from typing import Any

from .config import ConfigStore, now_ms
from .db import Database

PBKDF2_ITERATIONS = 600_000
SESSION_COOKIE = "log_session"


class RateLimited(Exception):
    pass


def hash_password(password: str, iterations: int = PBKDF2_ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algo, iterations, salt_hex, digest_hex = encoded.split("$")
        if algo != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations))
        return hmac.compare_digest(digest.hex(), digest_hex)
    except Exception:  # noqa: BLE001
        return False


def validate_password(password: str, username: str) -> None:
    if len(password) < 12:
        raise ValueError("密码至少需要 12 位")
    if password.lower() == username.lower():
        raise ValueError("密码不能与用户名相同")
    classes = sum(
        [
            any(c.islower() for c in password),
            any(c.isupper() for c in password),
            any(c.isdigit() for c in password),
            any(not c.isalnum() for c in password),
        ]
    )
    if classes < 3:
        raise ValueError("密码至少包含大小写字母、数字、符号中的三类")


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class AuthService:
    def __init__(self, store: ConfigStore, db: Database):
        self.store = store
        self.db = db
        self._rate_lock = threading.Lock()
        self._requests: dict[str, deque[float]] = defaultdict(deque)
        self._failures: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])  # count, locked_until

    def ensure_bootstrap_admin(self) -> None:
        row = self.db.query_one("SELECT COUNT(*) AS c FROM users")
        if row and int(row["c"]) > 0:
            return
        username = (os_getenv("LOG_BOOTSTRAP_ADMIN_USER") or "").strip()
        password = os_getenv("LOG_BOOTSTRAP_ADMIN_PASSWORD") or ""
        if not username or not password:
            raise RuntimeError("数据库没有用户，且未设置 LOG_BOOTSTRAP_ADMIN_USER / LOG_BOOTSTRAP_ADMIN_PASSWORD")
        validate_password(password, username)
        now = now_ms()
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO users(username, password_hash, role, disabled, created_at, updated_at) VALUES (?, ?, 'admin', 0, ?, ?)",
                (username, hash_password(password), now, now),
            )

    def _session_secret(self) -> bytes:
        value = self.db.get_state("session_secret")
        if isinstance(value, str) and len(value) >= 32:
            return bytes.fromhex(value)
        secret = secrets.token_bytes(32)
        self.db.set_state("session_secret", secret.hex())
        return secret

    def csrf_token(self, session_token: str) -> str:
        return hmac.new(self._session_secret(), session_token.encode("utf-8"), hashlib.sha256).hexdigest()

    def check_csrf(self, session_token: str, provided: str | None) -> bool:
        if not provided:
            return False
        return hmac.compare_digest(self.csrf_token(session_token), provided)

    # ---------- 限流 ----------
    def check_rate_limit(self, ip: str, now: float | None = None) -> None:
        now = now or time.time()
        limit_per_min = 5
        try:
            text = str(self.store.config.auth_cfg.get("login_rate_limit", "5/min"))
            limit_per_min = int(text.split("/")[0])
        except Exception:  # noqa: BLE001
            pass
        with self._rate_lock:
            fails = self._failures[ip]
            if fails[1] > now:
                raise RateLimited("登录失败次数过多，请稍后再试")
            dq = self._requests[ip]
            while dq and now - dq[0] > 60:
                dq.popleft()
            if len(dq) >= limit_per_min:
                raise RateLimited("登录请求过于频繁，请稍后再试")
            dq.append(now)

    def record_login_failure(self, ip: str) -> None:
        now = time.time()
        max_failed = int(self.store.config.auth_cfg.get("max_failed_logins", 10))
        lockout_min = int(self.store.config.auth_cfg.get("lockout_minutes", 15))
        with self._rate_lock:
            state = self._failures[ip]
            state[0] += 1
            if state[0] >= max_failed:
                state[1] = now + lockout_min * 60
                state[0] = 0

    def record_login_success(self, ip: str) -> None:
        with self._rate_lock:
            self._failures.pop(ip, None)

    # ---------- 用户/会话 ----------
    def authenticate(self, token: str | None) -> dict[str, Any] | None:
        if not token:
            return None
        row = self.db.query_one(
            "SELECT u.id, u.username, u.role, u.disabled, s.expires_at, s.token_hash "
            "FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token_hash = ?",
            (_token_hash(token),),
        )
        if not row or int(row["disabled"]) or int(row["expires_at"]) < now_ms():
            return None
        return {
            "id": row["id"],
            "username": row["username"],
            "role": row["role"],
            "token": token,
            "csrf_token": self.csrf_token(token),
        }

    def create_session(self, user_id: int, ip: str | None, user_agent: str | None) -> tuple[str, str, int]:
        ttl_hours = float(self.store.config.auth_cfg.get("session_ttl_hours", 12))
        token = secrets.token_urlsafe(32)
        expires = now_ms() + int(ttl_hours * 3600 * 1000)
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO sessions(token_hash, user_id, created_at, expires_at, ip, user_agent) VALUES (?, ?, ?, ?, ?, ?)",
                (_token_hash(token), user_id, now_ms(), expires, ip, (user_agent or "")[:300]),
            )
        return token, self.csrf_token(token), expires

    def delete_session(self, token: str) -> None:
        self.db.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))

    def create_user(self, username: str, password: str, role: str) -> dict[str, Any]:
        username = username.strip()
        if not username:
            raise ValueError("用户名不能为空")
        if role not in {"admin", "operator", "viewer"}:
            raise ValueError("角色非法")
        validate_password(password, username)
        now = now_ms()
        try:
            with self.db.transaction() as conn:
                cur = conn.execute(
                    "INSERT INTO users(username, password_hash, role, disabled, created_at, updated_at) VALUES (?, ?, ?, 0, ?, ?)",
                    (username, hash_password(password), role, now, now),
                )
                user_id = int(cur.lastrowid)
        except Exception as exc:  # noqa: BLE001
            if "UNIQUE" in str(exc).upper():
                raise ValueError("用户名已存在") from exc
            raise
        return {"id": user_id, "username": username, "role": role, "disabled": False, "created_at": now}

    def list_users(self) -> list[dict[str, Any]]:
        return self.db.query_all("SELECT id, username, role, disabled, created_at, updated_at FROM users ORDER BY id")

    def update_user(self, user_id: int, role: str | None = None, disabled: bool | None = None) -> dict[str, Any] | None:
        row = self.db.query_one("SELECT * FROM users WHERE id = ?", (user_id,))
        if not row:
            return None
        new_role = role if role is not None else row["role"]
        if new_role not in {"admin", "operator", "viewer"}:
            raise ValueError("角色非法")
        new_disabled = int(disabled) if disabled is not None else int(row["disabled"])
        with self.db.transaction() as conn:
            conn.execute("UPDATE users SET role = ?, disabled = ?, updated_at = ? WHERE id = ?", (new_role, new_disabled, now_ms(), user_id))
            if new_disabled:
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        return self.db.query_one("SELECT id, username, role, disabled, created_at, updated_at FROM users WHERE id = ?", (user_id,))

    def reset_password(self, user_id: int) -> tuple[str, dict[str, Any] | None]:
        row = self.db.query_one("SELECT * FROM users WHERE id = ?", (user_id,))
        if not row:
            return "", None
        password = secrets.token_urlsafe(12) + "aA1!"
        with self.db.transaction() as conn:
            conn.execute("UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?", (hash_password(password), now_ms(), user_id))
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        return password, {"id": user_id, "username": row["username"]}

    def audit(self, action: str, username: str | None = None, user_id: int | None = None, target: str | None = None, result: str = "ok", ip: str | None = None, detail: Any = None) -> None:
        try:
            self.db.execute(
                "INSERT INTO audit_logs(ts, user_id, username, action, target, ip, result, detail_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (now_ms(), user_id, username, action, target, ip, result, json.dumps(detail, ensure_ascii=False) if detail is not None else None),
            )
        except Exception:  # noqa: BLE001
            pass


def os_getenv(name: str) -> str | None:
    import os

    return os.environ.get(name)
