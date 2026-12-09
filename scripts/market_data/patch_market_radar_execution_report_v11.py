#!/usr/bin/env python3
"""Apply the narrowly scoped MarketRadar execution-report V1.1 hardening patch."""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

def _find_repo_root() -> Path:
    """Find the repository by its expected source and test directories."""
    candidates = [Path.cwd().resolve(), Path(__file__).resolve().parent]
    for base in tuple(candidates):
        candidates.extend(base.parents)
    seen = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        if (
            (candidate / "trendradar/market_data/market_radar_execution_report.py").is_file()
            and (candidate / "tests/market_data/test_market_radar_execution_report.py").is_file()
        ):
            return candidate
    raise SystemExit(
        "Could not locate TrendRadar repository root. "
        f"cwd={Path.cwd().resolve()}, script={Path(__file__).resolve()}"
    )


ROOT = _find_repo_root()
REPORT = ROOT / "trendradar/market_data/market_radar_execution_report.py"
TESTS = ROOT / "tests/market_data/test_market_radar_execution_report.py"

IMPORT_OLD = "import json\nimport os\nimport re\nimport uuid\n"
IMPORT_NEW = "import contextlib\nimport json\nimport os\nimport re\nimport time\nimport uuid\n"
NOW_OLD = 'return datetime.now(_SHANGHAI).isoformat(timespec="seconds")'
NOW_NEW = 'return datetime.now(_SHANGHAI).isoformat(timespec="microseconds")'

HELPERS = r'''

_SECRET_KEY_RE = re.compile(
    r"(?i)^(?:access[_-]?key(?:[_-]?id)?|secret[_-]?key|"
    r"session[_-]?token|token|password|passwd|authorization|"
    r"credential|api[_-]?key|client[_-]?secret)$"
)
_SECRET_ASSIGNMENT_RE = re.compile(
    r"""(?i)(["']?(?:access[_-]?key(?:[_-]?id)?|secret[_-]?key|"""
    r"""session[_-]?token|token|password|passwd|authorization|"""
    r"""credential|api[_-]?key|client[_-]?secret)["']?\s*[:=]\s*)"""
    r"""(?:"[^"]*"|'[^']*'|[^\s&;,}]+)"""
)
_URL_USERINFO_RE = re.compile(r"(?i)(https?://)[^/@\s]+:[^/@\s]+@")
_BEARER_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+")
_AWS_KEY_RE = re.compile(r"\bAKIA[0-9A-Z]{16}\b")


def _redact_error_message(value: object, *, max_length: int = 2000) -> str:
    """Remove common credential forms before persisting diagnostic text."""
    text = str(value)
    text = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", text)
    text = _BEARER_RE.sub(r"\1 [REDACTED]", text)
    text = _SECRET_ASSIGNMENT_RE.sub(r"\1[REDACTED]", text)
    text = _AWS_KEY_RE.sub("[REDACTED_AWS_ACCESS_KEY]", text)
    if len(text) > max_length:
        text = text[:max_length] + "...[TRUNCATED]"
    return text


def _sanitize_report_value(value: Any, *, depth: int = 0) -> Any:
    """Recursively sanitize arbitrary diagnostic metadata before JSON output."""
    if depth > 8:
        return "[MAX_DEPTH]"
    if isinstance(value, Mapping):
        cleaned = {}
        for key, item in value.items():
            key_text = str(key)
            normalized_key = re.sub(r"[^A-Z0-9]", "", key_text.upper())
            if any(part in normalized_key for part in (
                "ACCESSKEY", "SECRETKEY", "SESSIONTOKEN", "TOKEN",
                "PASSWORD", "PASSWD", "AUTHORIZATION", "CREDENTIAL",
                "APIKEY", "CLIENTSECRET", "SIGNATURE",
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
    if value is None or isinstance(value, (bool, int, float)):
        return value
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


def _write_latest_if_newer(path: Path, payload: Mapping[str, Any]) -> bool:
    """Update latest under a process lock, never replacing a newer completion."""
    lock_path = path.with_name(f".{path.name}.lock")
    incoming_time = _parse_report_timestamp(payload.get("completed_at"))
    with _exclusive_file_lock(lock_path):
        if path.exists():
            try:
                current = json.loads(path.read_text(encoding="utf-8"))
                current_time = _parse_report_timestamp(current.get("completed_at"))
            except (OSError, ValueError, AttributeError):
                current_time = None
            if (
                incoming_time is not None
                and current_time is not None
                and current_time >= incoming_time
            ):
                return False
        _atomic_write_json(path, payload)
        return True
'''

REPLACEMENTS = [
    (
        '        "database_start": result.get("database"),',
        '        "database_start": _sanitize_report_value(result.get("database")),',
    ),
    (
        '        "persistence": result.get("persistence"),',
        '        "persistence": _sanitize_report_value(result.get("persistence")),',
    ),
    (
        '        "universe_refresh": result.get("refresh"),',
        '        "universe_refresh": _sanitize_report_value(result.get("refresh")),',
    ),
    (
        '        "event_collection": result.get("events"),',
        '        "event_collection": _sanitize_report_value(result.get("events")),',
    ),
    (
        '        "calendar_maintenance": result.get("calendar"),',
        '        "calendar_maintenance": _sanitize_report_value(result.get("calendar")),',
    ),
    (
        '"error_message": str(error),',
        '"error_message": _redact_error_message(error),',
    ),
    (
        '"error_message": str(result.get("error") or reason),',
        '"error_message": _redact_error_message(result.get("error") or reason),',
    ),
    (
        '    _atomic_write_json(latest_path, report)',
        '    _write_latest_if_newer(latest_path, report)',
    ),
]

TEST_ADDITIONS = r'''

    def test_error_and_nested_metadata_are_redacted(self):
        failure = RuntimeError(
            "request failed https://user:pass@example.test/path "
            "token=super-secret Authorization: Bearer abc.def.ghi"
        )
        with patch.object(report_module, "DEFAULT_REPORT_DIR", self.report_dir):
            report_module.write_market_radar_execution_report(
                result={
                    "status": "partial",
                    "reason": "persistence_failed",
                    "error": "upload failed secret_access_key=hidden-value",
                    "persistence": {
                        "access_key_id": "AKIA1234567890ABCDEF",
                        "detail": "password='nested-secret'",
                    },
                },
                date_str="2026-12-09",
                schedule=self.schedule,
                started_at="2026-12-09T08:33:00+08:00",
                error=failure,
            )
        history, latest = self._read_reports()
        serialized = json.dumps(latest, ensure_ascii=False)
        self.assertEqual(len(history), 1)
        for secret in (
            "user:pass",
            "super-secret",
            "abc.def.ghi",
            "hidden-value",
            "AKIA1234567890ABCDEF",
            "nested-secret",
        ):
            self.assertNotIn(secret, serialized)
        self.assertIn("[REDACTED]", serialized)

    def test_latest_report_never_moves_back_to_older_completion(self):
        latest_path = self.report_dir / "latest_scheduled_radar_report.json"
        newer = {
            "completed_at": "2026-12-09T14:34:00.000000+08:00",
            "run_id": "newer",
        }
        older = {
            "completed_at": "2026-12-09T08:34:00.000000+08:00",
            "run_id": "older",
        }
        self.assertTrue(report_module._write_latest_if_newer(latest_path, newer))
        self.assertFalse(report_module._write_latest_if_newer(latest_path, older))
        saved = json.loads(latest_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["run_id"], "newer")

    def test_secret_mapping_keys_are_redacted_recursively(self):
        cleaned = report_module._sanitize_report_value({
            "outer": {
                "client_secret": "do-not-store",
                "safe_detail": "ordinary diagnostic",
            }
        })
        serialized = json.dumps(cleaned)
        self.assertNotIn("do-not-store", serialized)
        self.assertEqual(cleaned["outer"]["client_secret"], "[REDACTED]")
        self.assertIn("ordinary diagnostic", serialized)
'''

def apply_text(source: str, old: str, new: str, label: str) -> str:
    count = source.count(old)
    if count != 1:
        raise RuntimeError(f"{label}: expected exactly one match, found {count}")
    return source.replace(old, new, 1)


def build_changes():
    report_text = REPORT.read_text(encoding="utf-8")
    test_text = TESTS.read_text(encoding="utf-8")

    report_text = apply_text(report_text, IMPORT_OLD, IMPORT_NEW, "report imports")
    report_text = apply_text(report_text, NOW_OLD, NOW_NEW, "report timestamp")
    marker = '\n\ndef _safe_component('
    if report_text.count(marker) != 1 or "_sanitize_report_value" in report_text:
        raise RuntimeError("report helper insertion point changed or patch already applied")
    report_text = report_text.replace(marker, HELPERS + marker, 1)

    for old, new in REPLACEMENTS:
        report_text = apply_text(report_text, old, new, f"replace {old[:50]!r}")

    test_marker = '\n\nif __name__ == "__main__":'
    if test_text.count(test_marker) != 1 or "test_latest_report_never_moves_back" in test_text:
        raise RuntimeError("test insertion point changed or tests already added")
    test_text = test_text.replace(test_marker, TEST_ADDITIONS + test_marker, 1)
    return report_text, test_text


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    for path in (REPORT, TESTS):
        if not path.is_file():
            raise SystemExit(f"Required target missing: {path}")

    new_report, new_tests = build_changes()
    print("PRECHECK PASSED")
    print(f"Target: {REPORT}")
    print(f"Target: {TESTS}")
    print("Scope: exactly two files; no database, config, workflow, or user data files.")
    print("Hardening: recursive diagnostic redaction and monotonic latest-report update.")
    if not args.apply:
        print("DRY RUN ONLY. Re-run with --apply to apply this patch.")
        return

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    changed = []
    try:
        for path, content in ((REPORT, new_report), (TESTS, new_tests)):
            original = path.read_bytes()
            backup = path.with_name(
                f"{path.name}.report_v11_{stamp}_{hashlib.sha256(original).hexdigest()[:8]}.bak"
            )
            shutil.copy2(path, backup)
            path.write_text(content, encoding="utf-8", newline="\n")
            changed.append((path, backup))
            print(f"Backup created: {backup}")
    except Exception:
        for path, backup in reversed(changed):
            shutil.copy2(backup, path)
        raise

    print("PATCH APPLIED")
    print("Next: python -X utf8 -m py_compile trendradar/market_data/market_radar_execution_report.py tests/market_data/test_market_radar_execution_report.py")
    print("Then: python -X utf8 -m unittest tests.market_data.test_market_radar_execution_report -v")


if __name__ == "__main__":
    main()
