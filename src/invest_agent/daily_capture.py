"""One read-only daily observation. Publishing it to history is a separate step."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .history import MOSCOW, _validate, decode, encoded, timestamp

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MAX_AGE = timedelta(hours=2)
CLOCK_SKEW = timedelta(seconds=5)
# Also reject common credentials embedded in error messages rather than JSON keys.
SENSITIVE = re.compile(
    rb'(?i)\bbearer\s+\S+|(?:access|refresh|trade)[_-]?token"\s*:'
    rb"|[?&](?:token|sig|signature|x-amz-signature|api_key)="
)


def _now() -> datetime:
    return datetime.now(UTC)


def _write(path: Path, content: bytes) -> None:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def _replace(path: Path, content: bytes) -> None:
    """Atomically replace private metadata while preserving the previous record."""
    temporary = path.with_name(f".{path.name}.tmp")
    _write(temporary, content)
    os.replace(temporary, path)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _private_bytes(path: Path) -> bytes:
    fd = os.open(path, os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDONLY)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise ValueError("Expected a private capture file")
        return stream.read()


def _inspect(raw: bytes, start: datetime, end: datetime, checks: dict) -> str:
    """Validate the same bytes and coverage that history-report will consume."""
    data = decode(raw)
    checks["json_valid"] = True
    if SENSITIVE.search(raw):
        raise ValueError("Sensitive output")
    observed = timestamp(data["portfolio_as_of"])
    generated = timestamp(data["generated_at"])
    checks["fresh_portfolio"] = (
        start <= end
        and start - CLOCK_SKEW <= observed <= generated <= end + CLOCK_SKEW
        and timestamp(data["sources"]["bcs_as_of"]) == observed
    )
    if not checks["fresh_portfolio"]:
        raise ValueError("Observation does not belong to this collection")
    gate = data["trade_gate"]
    if not (
        data.get("status", "success") == "success"
        and gate["state"] == "RECOMMENDATION_ONLY"
        and gate["orders_created"] is False
        and isinstance(data["primary_action"], str)
        and data["primary_action"].strip()
        and isinstance(data["data_failures"], list)
    ):
        raise ValueError("Expected a read-only recommendation")
    checks["data_failures_count"] = len(data["data_failures"])
    point = _validate(data, end, MAX_AGE)
    if timestamp(point["observed_at"]) != observed or not point["coverage"]["all_assets"]:
        raise ValueError("Incomplete portfolio coverage")
    checks["coverage"] = point["coverage"]
    checks["nonempty_holdings"] = True
    checks["critical_business_fields_present"] = True
    return observed.isoformat()


def _collect(start: datetime, result: dict) -> bytes | None:
    """Keep stderr and arbitrary exception text out of every persistent artifact."""
    raw = stderr = b""
    try:
        child = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "invest_agent.cli",
                "recommend",
                "--format",
                "json",
                "--paper",
            ],
            cwd=PROJECT_ROOT,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=1800,
            check=False,
        )
        raw, stderr = child.stdout, child.stderr
        result["exit_code"] = child.returncode
        if type(child.returncode) is not int or child.returncode != 0:
            result["error_type"] = "RecommendationFailed"
    except subprocess.TimeoutExpired as exc:
        raw, stderr = exc.stdout or b"", exc.stderr or b""
        result["error_type"] = "Timeout"
    except (OSError, subprocess.SubprocessError):
        result["error_type"] = "ProcessError"
    end = _now()
    checks = {
        "recommend_exit_code_confirmed_zero": (
            type(result["exit_code"]) is int and result["exit_code"] == 0
        ),
        "stderr_empty": not stderr,
        "json_valid": False,
    }
    result.update(
        finished_at=end.isoformat(),
        stdout_bytes=len(raw),
        recommendation_sha256=hashlib.sha256(raw).hexdigest(),
        stderr_bytes=len(stderr),
        stderr_sha256=hashlib.sha256(stderr).hexdigest(),
        checks=checks,
    )
    try:
        result["observed_at"] = _inspect(raw, start, end, checks)
    except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError, RecursionError):
        # Unvalidated stdout may contain credentials or non-JSON diagnostics.
        result.setdefault(
            "error_type", "InvalidSnapshot" if checks["json_valid"] else "InvalidJSON"
        )
        return None
    if not checks["recommend_exit_code_confirmed_zero"]:
        return None
    result["review_required"] = bool(stderr or checks["data_failures_count"])
    return raw


def capture_daily(history_root: Path | None = None) -> dict:
    """Claim the Moscow date before launch. Even a crash must not cause a second fetch."""
    start = _now()
    day = start.astimezone(MOSCOW).date().isoformat()
    root = history_root or PROJECT_ROOT / ".local" / "portfolio-history"
    captures = root / "captures"
    stage = captures / f".{day}.pending"
    final = captures / day
    result = {
        "status": "failed",
        "directory": str(final),
        "started_at": start.isoformat(),
        "exit_code": None,
        "history_report_run": False,
        "files": {},
        "checks": {},
    }
    try:
        for directory in (root.parent, root, captures):
            if directory.is_symlink():
                raise OSError("Captured data cannot be written through symlinks")
            directory.mkdir(mode=0o700, exist_ok=True)
        if captures.stat().st_mode & 0o077:
            raise OSError("Capture root must be private")
        try:
            stage.mkdir(mode=0o700)
        except FileExistsError:
            return {**result, "status": "already_started"}
        # Check *after* claiming the date, so a concurrent rename cannot race the check.
        if final.exists() or final.is_symlink():
            stage.rmdir()
            return {**result, "status": "already_started"}
        result["files"]["run"] = str(final / "run.json")
        # Persist the claim before any network work. If the controller is killed,
        # the date remains non-repeatable and the interrupted run is still auditable.
        collecting = encoded({**result, "status": "collecting"})
        _write(stage / "run.json", collecting)
        if _private_bytes(stage / "run.json") != collecting:
            raise OSError("Capture claim readback mismatch")
        raw = _collect(start, result)
        if raw is not None:
            path = stage / "recommendation.json"
            _write(path, raw)
            if _private_bytes(path) != raw:
                raise OSError("Capture readback mismatch")
            result["files"]["recommendation"] = str(final / path.name)
            result["status"] = "captured"
        metadata = encoded(result)
        _replace(stage / "run.json", metadata)
        if _private_bytes(stage / "run.json") != metadata:
            raise OSError("Capture metadata readback mismatch")
        stage.rename(final)
    except OSError:
        # Retain an incomplete claim for local recovery. It can never enter history.
        result.update(status="failed", error_type="CaptureStorageError", files={})
    return result


def read_verified_capture(path: Path) -> bytes:
    """Return checked original bytes or fail closed. Never refresh or archive here."""
    folder = path.parent
    if (
        path.name != "recommendation.json"
        or folder.parent.name != "captures"
        or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", folder.name)
        or folder.parent.is_symlink()
        or folder.is_symlink()
        or folder.stat().st_mode & 0o077
    ):
        raise ValueError("Not a published daily capture")
    run = decode(_private_bytes(folder / "run.json"))
    if (
        run.get("status") != "captured"
        or type(run.get("exit_code")) is not int
        or run["exit_code"] != 0
        or "error_type" in run
        or run.get("history_report_run") is not False
    ):
        raise ValueError("Collection did not complete successfully")
    raw = _private_bytes(path)
    if len(raw) != run.get("stdout_bytes") or hashlib.sha256(raw).hexdigest() != run.get(
        "recommendation_sha256"
    ):
        raise ValueError("Capture integrity check failed")
    try:
        start, end = timestamp(run["started_at"]), timestamp(run["finished_at"])
        checks = {
            "recommend_exit_code_confirmed_zero": True,
            "stderr_empty": not run["stderr_bytes"],
        }
        observed = _inspect(raw, start, end, checks)
        now = _now()
        if (
            folder.name != start.astimezone(MOSCOW).date().isoformat()
            or end > now + CLOCK_SKEW
            or now - timestamp(observed) > MAX_AGE
            or observed != run["observed_at"]
            or run["checks"] != checks
            or run["review_required"] != bool(run["stderr_bytes"] or checks["data_failures_count"])
        ):
            raise ValueError("Stale or inconsistent capture")
    except (KeyError, TypeError, AttributeError, ArithmeticError, RecursionError) as exc:
        raise ValueError("Invalid daily capture") from exc
    return raw
