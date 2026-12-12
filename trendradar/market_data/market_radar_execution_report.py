"""Independent JSON execution reports for scheduled MarketRadar runs."""
from __future__ import annotations

import contextlib
import json
import os
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import Any, Mapping

_SHANGHAI = ZoneInfo("Asia/Shanghai")
DEFAULT_REPORT_DIR = Path("output/market")


def _now() -> str:
    return datetime.now(_SHANGHAI).isoformat(timespec="microseconds")


_SECRET_ASSIGNMENT_RE = re.compile(
    r"""(?i)(?P<prefix>["']?(?:aws[_-]?secret[_-]?access[_-]?key|"""
    r"""secret[_-]?access[_-]?key|aws[_-]?session[_-]?token|"""
    r"""x-amz-(?:signature|security-token)|access[_-]?key(?:[_-]?id)?|"""
    r"""secret[_-]?key|session[_-]?token|refresh[_-]?token|"""
    r"""private[_-]?key|signature|sig|token|password|passwd|"""
    r"""authorization|credential|api[_-]?key|client[_-]?secret)["']?\s*[:=]\s*)"""
    r"""(?:"[^"]*"|'[^']*'|[^\s&;,}]+)"""
)
_URL_USERINFO_RE = re.compile(r"(?i)(https?://)[^/@\s]+:[^/@\s]+@")
_BEARER_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+")
_AWS_KEY_RE = re.compile(r"\bAKIA[0-9A-Z]{16}\b")


def _redact_error_message(value: object, *, max_length: int = 2000) -> str:
    """Remove common credential and signed-URL forms before persisting text."""
    text = str(value)
    text = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", text)
    text = _BEARER_RE.sub(r"\1 [REDACTED]", text)
    text = _SECRET_ASSIGNMENT_RE.sub(
        lambda match: match.group("prefix") + "[REDACTED]", text
    )
    text = _AWS_KEY_RE.sub("[REDACTED_AWS_ACCESS_KEY]", text)
    if len(text) > max_length:
        text = text[:max_length] + "...[TRUNCATED]"
    return text


def _safe_report_text(value: object, *, max_length: int = 256) -> str:
    """Sanitize and bound a dynamic string used in a report field."""
    return _redact_error_message(value, max_length=max_length)


def _sanitize_report_value(value: Any, *, depth: int = 0) -> Any:
    """Recursively sanitize bounded diagnostic metadata and JSON numbers."""
    import math

    if depth > 8:
        return "[MAX_DEPTH]"
    if isinstance(value, Mapping):
        cleaned = {}
        for key, item in list(value.items())[:200]:
            key_text = _safe_report_text(key, max_length=128)
            normalized_key = re.sub(r"[^A-Z0-9]", "", str(key).upper())
            if any(part in normalized_key for part in (
                "ACCESSKEY", "SECRETKEY", "SECRETACCESSKEY", "SESSIONTOKEN",
                "REFRESHTOKEN", "TOKEN", "PASSWORD", "PASSWD",
                "AUTHORIZATION", "CREDENTIAL", "APIKEY", "CLIENTSECRET",
                "SIGNATURE", "PRIVATEKEY",
            )):
                cleaned[key_text] = "[REDACTED]"
            else:
                cleaned[key_text] = _sanitize_report_value(item, depth=depth + 1)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [
            _sanitize_report_value(item, depth=depth + 1)
            for item in value[:200]
        ]
    if isinstance(value, str):
        return _redact_error_message(value)
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return _redact_error_message(value)


@contextlib.contextmanager
def _exclusive_file_lock(path: Path):
    """Cross-platform advisory lock; keep the lock file to avoid inode races."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def _parse_report_timestamp(value: object):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed
    except (TypeError, ValueError):
        return None


def _update_latest(path: Path, payload: Mapping[str, Any]) -> str:
    """Distinguish a valid concurrent update from an unreadable latest file."""
    lock_path = path.with_name(f".{path.name}.lock")
    incoming_time = _parse_report_timestamp(payload.get("completed_at"))
    if incoming_time is None:
        return "blocked"

    with _exclusive_file_lock(lock_path):
        if path.exists():
            try:
                current = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                # An unreadable existing latest is preserved rather than overwritten.
                return "blocked"
            if not isinstance(current, Mapping):
                return "blocked"
            current_time = _parse_report_timestamp(current.get("completed_at"))
            if current_time is None:
                return "blocked"
            if current_time >= incoming_time:
                return "kept_newer"

        _atomic_write_json(path, payload)
        return "updated"


def _write_latest_if_newer(path: Path, payload: Mapping[str, Any]) -> bool:
    return _update_latest(path, payload) == "updated"


def _safe_component(value: object, fallback: str) -> str:
    text = str(value or "").strip()
    text = re.sub(r"[^A-Za-z0-9_.-]+", "_", text)
    text = text.strip("._-")
    return text[:64] or fallback


def _scan_summary(scan: object) -> dict[str, Any] | None:
    if not isinstance(scan, Mapping):
        return None
    summary: dict[str, Any] = {}
    for key in ("status",):
        if key in scan and isinstance(scan[key], str):
            summary[key] = _safe_report_text(scan[key], max_length=64)
    for key in ("event_count", "security_count", "selected_count"):
        value = scan.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            summary[key] = value
    run = scan.get("run")
    if isinstance(run, Mapping):
        run_summary: dict[str, Any] = {}
        run_id = run.get("run_id")
        if isinstance(run_id, (str, int)):
            run_summary["run_id"] = _safe_report_text(run_id, max_length=128)
        for key in ("candidate_count", "pushed_count"):
            value = run.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                run_summary[key] = value
        for key in ("quote_source", "quote_data_at", "run_type"):
            if isinstance(run.get(key), str):
                run_summary[key] = _safe_report_text(run[key])
        if run_summary:
            summary["run"] = run_summary
    return summary




def _quote_diagnostics_summary(value: object) -> dict[str, Any] | None:
    """Strict allowlist for quote diagnostics; never serialize raw provider data."""
    if not isinstance(value, Mapping):
        return None
    result: dict[str, Any] = {}
    status = value.get("status")
    if isinstance(status, str) and status in {"success", "partial", "failed", "not_run", "unknown"}:
        result["status"] = status
    for key in ("requested_count", "returned_count", "provider_count",
                "failed_provider_count"):
        number = value.get(key)
        if isinstance(number, int) and not isinstance(number, bool) and number >= 0:
            result[key] = min(number, 1000000)
    providers = value.get("providers")
    if isinstance(providers, list):
        safe_providers = []
        for item in providers[:20]:
            if not isinstance(item, Mapping):
                continue
            entry: dict[str, Any] = {}
            source = item.get("source")
            if isinstance(source, str):
                entry["source"] = _safe_report_text(source, max_length=80)
            for key in ("requested_count", "returned_count", "requested_batches",
                        "successful_batches", "failed_batches",
                        "invalid_security_code_count"):
                number = item.get(key)
                if isinstance(number, int) and not isinstance(number, bool) and number >= 0:
                    entry[key] = min(number, 1000000)
            state = item.get("status")
            if isinstance(state, str) and state in {"success", "failed"}:
                entry["status"] = state
            error_type = item.get("error_type")
            if isinstance(error_type, str):
                entry["error_type"] = _safe_report_text(error_type, max_length=80)
            batch_types = item.get("batch_error_types")
            if isinstance(batch_types, list):
                entry["batch_error_types"] = [
                    _safe_report_text(x, max_length=80)
                    for x in batch_types[:20] if isinstance(x, str)
                ]
            safe_providers.append(entry)
        result["providers"] = safe_providers
    return result or None


def _nested_component_health(value: Any) -> str:
    """Summarize nested refresh/event component statuses conservatively."""
    if isinstance(value, Mapping):
        states = []
        raw_status = value.get("status")
        if isinstance(raw_status, str):
            normalized = raw_status.strip().lower()
            if normalized in {"failed", "error"}:
                states.append("failed")
            elif normalized == "partial":
                states.append("partial")
        for key, child in value.items():
            if key != "status":
                child_state = _nested_component_health(child)
                if child_state in {"failed", "partial"}:
                    states.append(child_state)
        if "failed" in states:
            return "failed"
        if "partial" in states:
            return "partial"
        return "success" if isinstance(raw_status, str) else "unknown"
    if isinstance(value, (list, tuple)):
        states = [_nested_component_health(item) for item in value]
        if "failed" in states:
            return "failed"
        if "partial" in states:
            return "partial"
    return "unknown"


def _radar_status(result: Mapping[str, Any], error: Exception | None) -> str:
    if error is not None:
        return "failed"
    scan = result.get("scan")
    if not isinstance(scan, Mapping):
        return "not_run" if result.get("status") == "skipped" else "unknown"
    raw_scan_status = scan.get("status")
    if not isinstance(raw_scan_status, str):
        return "unknown"
    normalized = raw_scan_status.strip().lower()
    if normalized in {"failed", "error"}:
        return "failed"
    if normalized == "partial":
        return "partial"
    if normalized not in {"success", "completed"}:
        return "unknown"
    for key in ("refresh", "events"):
        component_state = _nested_component_health(result.get(key))
        if component_state in {"failed", "partial"}:
            return "partial"
    return "success"


def build_market_radar_execution_report(
    *,
    result: Mapping[str, Any] | None,
    date_str: str,
    schedule: object,
    started_at: str,
    error: Exception | None = None,
    quote_diagnostics: object | None = None,
) -> dict[str, Any]:
    """Build a bounded, JSON-safe report without copying candidate payloads."""
    result = result if isinstance(result, Mapping) else {}
    period_key = getattr(schedule, "period_key", None)
    period = _safe_report_text(period_key or "", max_length=80)
    if "morning" in period:
        evaluation_session = "morning_0833"
    elif "afternoon" in period:
        evaluation_session = "afternoon_1433"
    else:
        evaluation_session = period or "unspecified"

    reason = result.get("reason")
    status = "failed" if error is not None else str(result.get("status", "unknown"))
    if error is not None:
        reason = "scheduler_execution_exception"

    persistence_payload = result.get("persistence")
    persistence_mode = "unknown"
    persistence_status = "not_applicable"
    upload_status = "not_applicable"
    snapshot_cleanup_status = "not_applicable"

    if reason == "persistence_failed":
        persistence_status = "failed"
        upload_status = "unknown"
        snapshot_cleanup_status = "unknown"

    if isinstance(persistence_payload, Mapping):
        raw_mode = persistence_payload.get("persistence")
        if raw_mode in {"remote", "local_only"}:
            persistence_mode = raw_mode
        else:
            persistence_mode = "unknown"

        raw_status = persistence_payload.get("status")
        if raw_status == "failed":
            persistence_status = "failed"
        elif (
            raw_status == "success"
            and persistence_mode in {"remote", "local_only"}
            and reason != "persistence_failed"
        ):
            persistence_status = "success"
        elif reason != "persistence_failed":
            persistence_status = "unknown"

        if persistence_mode == "remote":
            upload = persistence_payload.get("upload")
            if isinstance(upload, Mapping):
                if upload.get("status") == "success":
                    upload_status = "success"
                elif upload.get("status") == "failed":
                    upload_status = "failed"
                else:
                    upload_status = "unknown"
            else:
                upload_status = "unknown"

            cleanup = persistence_payload.get("snapshot_cleanup")
            if isinstance(cleanup, Mapping):
                cleanup_value = cleanup.get("status")
                if cleanup_value in {"removed", "pending"}:
                    snapshot_cleanup_status = cleanup_value
                else:
                    snapshot_cleanup_status = "unknown"
            else:
                snapshot_cleanup_status = "unknown"

            if upload_status == "failed":
                persistence_status = "failed"
            elif persistence_status == "success" and upload_status != "success":
                persistence_status = "unknown"
        elif persistence_mode == "local_only":
            upload_status = "not_applicable"
            snapshot_cleanup_status = "not_applicable"
    elif persistence_payload is not None:
        persistence_mode = "unknown"
        persistence_status = (
            "failed" if reason == "persistence_failed" else "unknown"
        )
        upload_status = "unknown"
        snapshot_cleanup_status = "unknown"

    if reason == "persistence_failed":
        persistence_status = "failed"

    once = bool(getattr(schedule, "once_analyze", False) and period_key)
    radar_status = _radar_status(result, error)
    calendar_payload = result.get("calendar")
    calendar_status = (
        _safe_report_text(calendar_payload.get("status"), max_length=64)
        if isinstance(calendar_payload, Mapping)
        and isinstance(calendar_payload.get("status"), str)
        else "unknown"
    )

    execution_recording_status = "not_applicable"
    if reason == "execution_recording_failed":
        execution_recording_status = "failed"
    elif reason in {"persistence_failed", "calendar_execution_recording_failed"}:
        execution_recording_status = "not_recorded"
    elif once and radar_status == "success":
        if status == "completed" or (
            status == "partial"
            and calendar_status in {"partial", "failed"}
            and reason is None
        ):
            execution_recording_status = "success"
        else:
            execution_recording_status = "unknown"
    elif once and radar_status in {"partial", "failed", "not_run"}:
        execution_recording_status = "not_recorded"

    partial_error = None
    if status == "failed" and error is None:
        partial_error = {
            "stage": _safe_report_text(reason or "workflow"),
            "error_type": _safe_report_text(result.get("error_type") or "WorkflowFailure"),
            "error_message": _redact_error_message(result.get("error") or "workflow failed"),
        }
    elif status == "partial":
        if reason is not None:
            partial_error = {
                "stage": _safe_report_text(reason, max_length=160),
                "error_type": "MarketRadarPartialResult",
                "error_message": _redact_error_message(result.get("error") or reason),
            }
        elif radar_status in {"partial", "failed"}:
            partial_error = {
                "stage": "market_radar",
                "error_type": "MarketRadarPartialResult",
                "error_message": _redact_error_message(
                    result.get("error") or "radar execution was partial"
                ),
            }

    report: dict[str, Any] = {
        "report_version": 1,
        "report_type": "market_radar_scheduled_execution",
        "run_id": uuid.uuid4().hex,
        "trading_date": _safe_report_text(date_str, max_length=32),
        "period_key": period or None,
        "evaluation_session": evaluation_session,
        "status": _safe_report_text(status, max_length=64),
        "radar_status": radar_status,
        "calendar_status": calendar_status,
        "reason": _safe_report_text(reason, max_length=160) if reason is not None else None,
        "started_at": _safe_report_text(started_at, max_length=80),
        "completed_at": _now(),
        "database_start": _sanitize_report_value(result.get("database")),
        "database_persistence_status": persistence_status,
        "database_persistence_mode": persistence_mode,
        "database_upload_status": upload_status,
        "database_snapshot_cleanup_status": snapshot_cleanup_status,
        "persistence": _sanitize_report_value(result.get("persistence")),
        "universe_refresh": _sanitize_report_value(result.get("refresh")),
        "event_collection": _sanitize_report_value(result.get("events")),
        "radar_scan": _scan_summary(result.get("scan")),
        "quote_diagnostics": _quote_diagnostics_summary(
            (
                (result.get("scan") or {}).get("quote_diagnostics")
                if isinstance(result.get("scan"), Mapping)
                else result.get("quote_diagnostics")
            ) or quote_diagnostics
        ),
        "calendar_maintenance": _sanitize_report_value(result.get("calendar")),
        "execution_recording_status": execution_recording_status,
        "error": (
            {
                "stage": "scheduler_execution",
                "error_type": _safe_report_text(type(error).__name__, max_length=128),
                "error_message": _redact_error_message(error),
            }
            if error is not None
            else partial_error
        ),
    }
    return report


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
    finally:
        # Only the uniquely named temporary file created by this call is eligible
        # for cleanup. Existing reports and user files are never removed.
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def write_market_radar_execution_report(
    *,
    result: Mapping[str, Any] | None,
    date_str: str,
    schedule: object,
    started_at: str,
    error: Exception | None = None,
    quote_diagnostics: object | None = None,
    default_dir: Path | None = None,
) -> dict[str, str]:
    """Write one immutable history report and atomically refresh the latest copy."""
    report = build_market_radar_execution_report(
        result=result,
        date_str=date_str,
        schedule=schedule,
        started_at=started_at,
        error=error,
        quote_diagnostics=quote_diagnostics,
    )
    configured_dir = os.environ.get("TRENDRADAR_MARKET_REPORT_DIR", "").strip()
    report_dir = Path(configured_dir) if configured_dir else (default_dir or DEFAULT_REPORT_DIR)
    date_part = _safe_component(date_str, "unknown-date")
    session_part = _safe_component(report["evaluation_session"], "unspecified")
    history_dir = report_dir / "reports"
    history_path = history_dir / (
        f"{date_part}_{session_part}_{report['run_id']}.json"
    )
    latest_path = report_dir / "latest_scheduled_radar_report.json"

    _atomic_write_json(history_path, report)
    latest_status = _update_latest(latest_path, report)
    return {
        "latest_status": latest_status,
        "history_path": str(history_path),
        "latest_path": str(latest_path),
        "run_id": str(report["run_id"]),
        "status": str(report["status"]),
    }


__all__ = [
    "DEFAULT_REPORT_DIR",
    "build_market_radar_execution_report",
    "write_market_radar_execution_report",
]
