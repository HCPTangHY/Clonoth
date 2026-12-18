"""Instance-bound storage for automatically issued device credentials."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from pathlib import Path


def _device_token(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"cln_dev_[A-Za-z0-9_-]{1,512}", value):
        raise ValueError("Invalid worker device credential")
    return value


class Credentials:
    def __init__(self, origin: str, worker_id: str, namespace: str, path: str | Path | None):
        key = json.dumps([origin, worker_id, namespace], separators=(",", ":")).encode()
        self.scope = hashlib.sha256(key).hexdigest()
        self.path = (Path(path).expanduser() if path is not None else
                     Path.home() / ".clonoth" / "workers" / f"{self.scope}.json")

    def load(self, supplied: str) -> str:
        # Never silently re-enrol a device if a cached token is revoked or corrupt.
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            if not supplied:
                raise ValueError("No cached credential; provide a Worker join key on first use") from None
            return supplied
        if not stat.S_ISREG(info.st_mode) or info.st_size > 2048:
            raise ValueError("Invalid worker credential file")
        if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise PermissionError("Worker credential must be owned by the current user and private (0600)")
        record = json.loads(self.path.read_bytes())
        if not isinstance(record, dict) or record.get("scope") != self.scope:
            raise ValueError("Worker credential belongs to another server, worker or namespace")
        return _device_token(record.get("token"))

    def save(self, value: object) -> str:
        token = _device_token(value)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"scope": self.scope, "token": token}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, self.path)
        finally:
            Path(temp).unlink(missing_ok=True)
        return token
