"""Private atomic state and bounded process locks for analytical monitors."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def state_lock(path: Path, timeout: float = 20):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Another analytical refresh is still running") from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def load_state(path: Path, schema: int = 1) -> dict:
    if not path.exists():
        return {"schema_version": schema}
    if path.is_symlink():
        raise ValueError("Analytical state must not be a symlink")
    try:
        value = json.loads(path.read_bytes())
        if not isinstance(value, dict) or value.get("schema_version") != schema:
            raise ValueError
        return value
    except (ValueError, OSError):
        raise ValueError(
            "Analytical state is invalid; do not reset protective references"
        ) from None


def save_state(path: Path, value: dict):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise ValueError("Analytical state must not be a symlink")
    fd, name = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(value, stream, ensure_ascii=False, indent=2, default=str)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
