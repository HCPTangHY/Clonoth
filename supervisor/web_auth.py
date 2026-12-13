"""Web JWT authentication for Clonoth Studio admin panel.

Stores credentials in data/web_auth.json, separate from the machine-to-machine
admin token. Web UI credential leaks do not compromise the internal API token.

Dependencies: bcrypt, PyJWT (both optional — falls back to token-only mode).
"""
from __future__ import annotations

import copy
import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any

_HAS_DEPS = True
try:
    import bcrypt
    import jwt as pyjwt
except ImportError:
    _HAS_DEPS = False


class WebAuthManager:
    """Manages data/web_auth.json: users, JWT secret, setup state."""

    def __init__(self, data_dir: Path):
        self._path = data_dir / "web_auth.json"
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {}
        self.available = _HAS_DEPS
        if _HAS_DEPS:
            self._load()

    def _load(self) -> None:
        with self._lock:
            if self._path.exists():
                try:
                    loaded = json.loads(self._path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        self._data = loaded
                    else:
                        raise ValueError("web_auth.json root must be a JSON object")
                except Exception as exc:
                    print(
                        f"[admin] ERROR: {self._path} 解析失败 ({exc})，已锁定初始化接口；请使用 CLONOTH_ADMIN_TOKEN 修复",
                        flush=True,
                    )
                    self._data = {"setup_completed": True, "users": []}
            else:
                self._data = {}

    def _save_data(self, data: dict[str, Any]) -> None:
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(
                f"{self._path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            try:
                tmp.write_text(
                    json.dumps(data, indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
                try:
                    os.chmod(tmp, 0o600)
                except OSError:
                    pass
                tmp.replace(self._path)
                self._data = data
            except Exception:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
                raise

    def _save(self) -> None:
        with self._lock:
            self._save_data(self._data)

    @property
    def setup_completed(self) -> bool:
        with self._lock:
            return bool(self._data.get("setup_completed", False))

    @property
    def jwt_secret(self) -> str:
        with self._lock:
            return str(self._data.get("jwt_secret", ""))

    @property
    def jwt_expire_hours(self) -> int:
        # [AutoC 2026-06-30] Hardcode 720h (30 days). The per-file value written
        # by old setup() defaults was 24h which is too short, and there is no UI
        # to configure this, so reading from data is pointless.
        return 720

    def setup(
        self, username: str, password: str, jwt_expire_hours: int = 720,
    ) -> dict[str, Any]:
        """Initial setup: create first user and generate JWT secret.

        Returns {"ok": True, "token": "<jwt>", "expires_in": N} on success.
        Only works once — subsequent calls return an error.
        """
        clean_user = username.strip()
        if self.setup_completed:
            return {"ok": False, "error": "already configured"}
        if not clean_user or not password:
            return {"ok": False, "error": "username and password required"}
        if len(password) < 8:
            return {"ok": False, "error": "password must be at least 8 characters"}

        # Run CPU-intensive bcrypt outside the state lock.
        pw_hash = bcrypt.hashpw(
            password.encode("utf-8"), bcrypt.gensalt(),
        ).decode("utf-8")

        with self._lock:
            if self.setup_completed:
                return {"ok": False, "error": "already configured"}
            new_data = {
                "jwt_secret": secrets.token_urlsafe(32),
                "jwt_expire_hours": jwt_expire_hours,
                "setup_completed": True,
                "users": [{"username": clean_user, "password_hash": pw_hash}],
            }
            self._save_data(new_data)
            token = self.generate_jwt(clean_user)
        return {"ok": True, "token": token, "expires_in": self.jwt_expire_hours * 3600}

    def login(self, username: str, password: str) -> dict[str, Any]:
        """Authenticate and return JWT.

        Returns {"ok": True, "token": "<jwt>", "expires_in": N} on success.
        """
        with self._lock:
            if not self.setup_completed:
                return {"ok": False, "error": "setup not completed"}
            pw_hash_str: str | None = None
            for user in self._data.get("users", []):
                if isinstance(user, dict) and user.get("username") == username:
                    pw_hash_str = str(user.get("password_hash") or "")
                    break

        if not pw_hash_str:
            return {"ok": False, "error": "invalid credentials"}

        try:
            ok = bcrypt.checkpw(
                password.encode("utf-8"),
                pw_hash_str.encode("utf-8"),
            )
        except Exception:
            ok = False

        if not ok:
            return {"ok": False, "error": "invalid credentials"}

        with self._lock:
            if not self.setup_completed:
                return {"ok": False, "error": "setup not completed"}
            still_valid = any(
                isinstance(u, dict)
                and u.get("username") == username
                and u.get("password_hash") == pw_hash_str
                for u in self._data.get("users", [])
            )
            if not still_valid:
                return {"ok": False, "error": "invalid credentials"}
            token = self.generate_jwt(username)
            expires_in = self.jwt_expire_hours * 3600
        return {"ok": True, "token": token, "expires_in": expires_in}

    def generate_jwt(self, username: str) -> str:
        """Sign a JWT for the given username."""
        with self._lock:
            secret = self.jwt_secret
            exp_hours = self.jwt_expire_hours
        now_ts = int(time.time())
        return pyjwt.encode(
            {
                "sub": username,
                "iss": "clonoth",
                "iat": now_ts,
                "exp": now_ts + exp_hours * 3600,
            },
            secret,
            algorithm="HS256",
        )

    def verify_jwt(self, token: str) -> dict[str, Any] | None:
        """Decode and verify a JWT. Returns payload dict or None on failure."""
        with self._lock:
            secret = self.jwt_secret
        if not secret:
            return None
        try:
            payload = pyjwt.decode(
                token,
                secret,
                algorithms=["HS256"],
                options={"require": ["sub", "exp"]},
            )
            if payload.get("iss") != "clonoth":
                return None
            return payload
        except Exception:
            return None

    def change_password(
        self,
        username: str,
        new_password: str,
        *,
        old_password: str | None = None,
        require_old: bool = False,
        rotate_jwt_secret: bool = True,
    ) -> bool:
        """Change password for an existing user.

        When ``require_old`` is True, verifies ``old_password`` first and
        raises ValueError on mismatch or weak password.
        """
        if require_old and len(new_password) < 8:
            raise ValueError("new password must be at least 8 characters")
        if require_old and not old_password:
            raise ValueError("old_password required")

        with self._lock:
            current_hash: str | None = None
            for user in self._data.get("users", []):
                if isinstance(user, dict) and user.get("username") == username:
                    current_hash = str(user.get("password_hash") or "")
                    break
        if current_hash is None:
            return False

        if require_old:
            try:
                ok = bcrypt.checkpw(
                    (old_password or "").encode("utf-8"),
                    current_hash.encode("utf-8"),
                )
            except Exception:
                ok = False
            if not ok:
                raise ValueError("invalid old password")

        new_hash = bcrypt.hashpw(
            new_password.encode("utf-8"), bcrypt.gensalt(),
        ).decode("utf-8")

        with self._lock:
            updated = copy.deepcopy(self._data)
            matched = False
            for user in updated.get("users", []):
                if isinstance(user, dict) and user.get("username") == username:
                    if require_old and str(user.get("password_hash") or "") != current_hash:
                        raise ValueError("password changed concurrently; retry")
                    user["password_hash"] = new_hash
                    matched = True
                    break
            if not matched:
                return False
            if rotate_jwt_secret:
                updated["jwt_secret"] = secrets.token_urlsafe(32)
            self._save_data(updated)
            return True
