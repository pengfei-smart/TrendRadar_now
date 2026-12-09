#!/usr/bin/env python3
"""Apply the narrowly scoped MarketRadar execution-report V1.2.1 hardening patch with multiprocessing regression coverage."""
from __future__ import annotations

import argparse
import hashlib
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path


def _find_repo_root() -> Path:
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

REDACTION_BLOCK = r'''_SECRET_ASSIGNMENT_RE = re.compile(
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


'''

LATEST_BLOCK = r'''def _write_latest_if_newer(path: Path, payload: Mapping[str, Any]) -> bool:
    """Update latest only when both timestamps prove the incoming report is newer."""
    lock_path = path.with_name(f".{path.name}.lock")
    incoming_time = _parse_report_timestamp(payload.get("completed_at"))
    if incoming_time is None:
        return False

    with _exclusive_file_lock(lock_path):
        if path.exists():
            try:
                current = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                # An unreadable existing latest is preserved rather than overwritten.
                return False
            if not isinstance(current, Mapping):
                return False
            current_time = _parse_report_timestamp(current.get("completed_at"))
            if current_time is None or current_time >= incoming_time:
                return False

        _atomic_write_json(path, payload)
        return True
'''

SCAN_BLOCK = r'''def _scan_summary(scan: object) -> dict[str, Any] | None:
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
        if run_summary:
            summary["run"] = run_summary
    return summary
'''

TEST_ADDITIONS = r'''

    def test_invalid_incoming_timestamp_cannot_overwrite_valid_latest(self):
        latest_path = self.report_dir / "latest_scheduled_radar_report.json"
        current = {
            "completed_at": "2026-12-09T14:34:00.000000+08:00",
            "run_id": "valid-current",
        }
        latest_path.write_text(json.dumps(current), encoding="utf-8")
        invalid = {"completed_at": "not-a-timestamp", "run_id": "invalid-incoming"}
        self.assertFalse(report_module._write_latest_if_newer(latest_path, invalid))
        saved = json.loads(latest_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["run_id"], "valid-current")

    def test_invalid_existing_timestamp_is_preserved_fail_closed(self):
        latest_path = self.report_dir / "latest_scheduled_radar_report.json"
        current = {"completed_at": "broken", "run_id": "unknown-current"}
        latest_path.write_text(json.dumps(current), encoding="utf-8")
        incoming = {
            "completed_at": "2026-12-09T15:00:00.000000+08:00",
            "run_id": "valid-incoming",
        }
        self.assertFalse(report_module._write_latest_if_newer(latest_path, incoming))
        saved = json.loads(latest_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["run_id"], "unknown-current")

    def test_aws_secret_and_signed_url_values_are_redacted(self):
        value = (
            "AWS_SECRET_ACCESS_KEY=aws-secret-value "
            "https://example.test/object?X-Amz-Signature=signed-value&ok=1 "
            "X-Amz-Security-Token=session-secret"
        )
        cleaned = report_module._redact_error_message(value)
        for secret in ("aws-secret-value", "signed-value", "session-secret"):
            self.assertNotIn(secret, cleaned)
        self.assertIn("[REDACTED]", cleaned)

    def test_dynamic_report_fields_and_scan_summary_are_sanitized(self):
        report = report_module.build_market_radar_execution_report(
            result={
                "status": "partial token=leak-status",
                "reason": "failed password=leak-reason",
                "scan": {
                    "status": "completed api_key=leak-scan",
                    "event_count": 12,
                    "security_count": float("nan"),
                    "selected_count": True,
                    "run": {
                        "run_id": "run-token=leak-run",
                        "candidate_count": 4,
                        "pushed_count": -1,
                    },
                },
            },
            date_str="2026-12-09",
            schedule=self.schedule,
            started_at="2026-12-09T08:33:00+08:00 token=leak-start",
        )
        serialized = json.dumps(report, ensure_ascii=False)
        for secret in ("leak-status", "leak-reason", "leak-scan", "leak-run", "leak-start"):
            self.assertNotIn(secret, serialized)
        self.assertEqual(report["radar_scan"]["event_count"], 12)
        self.assertNotIn("security_count", report["radar_scan"])
        self.assertNotIn("selected_count", report["radar_scan"])
        self.assertEqual(report["radar_scan"]["run"]["candidate_count"], 4)
        self.assertNotIn("pushed_count", report["radar_scan"]["run"])

    def test_multiprocess_latest_updates_preserve_newest_timestamp(self):
        import multiprocessing

        latest_path = self.report_dir / "latest_scheduled_radar_report.json"
        older = {
            "completed_at": "2026-12-09T08:34:00.000000+08:00",
            "run_id": "multiprocess-older",
        }
        newer = {
            "completed_at": "2026-12-09T14:34:00.000000+08:00",
            "run_id": "multiprocess-newer",
        }
        context = multiprocessing.get_context("spawn")
        processes = [
            context.Process(
                target=report_module._write_latest_if_newer,
                args=(latest_path, payload),
            )
            for payload in (older, newer)
        ]
        for process in processes:
            process.start()
        for process in processes:
            process.join(15)
            if process.is_alive():
                process.terminate()
                process.join()
                self.fail("latest-report writer process did not finish")
            self.assertEqual(process.exitcode, 0)

        saved = json.loads(latest_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["run_id"], "multiprocess-newer")

    def test_non_finite_values_are_json_safe(self):
        cleaned = report_module._sanitize_report_value({
            "nan": float("nan"),
            "positive_infinity": float("inf"),
            "negative_infinity": float("-inf"),
            "finite": 1.25,
        })
        self.assertIsNone(cleaned["nan"])
        self.assertIsNone(cleaned["positive_infinity"])
        self.assertIsNone(cleaned["negative_infinity"])
        self.assertEqual(cleaned["finite"], 1.25)
        json.dumps(cleaned, allow_nan=False)
'''

def replace_region(source: str, start: str, end: str, replacement: str, label: str) -> str:
    if source.count(start) != 1 or source.count(end) != 1:
        raise RuntimeError(f"{label}: expected unique region markers")
    left = source.index(start)
    right = source.index(end, left)
    if right <= left:
        raise RuntimeError(f"{label}: invalid region order")
    return source[:left] + replacement + source[right:]


def replace_once(source: str, old: str, new: str, label: str) -> str:
    count = source.count(old)
    if count != 1:
        raise RuntimeError(f"{label}: expected exactly one match, found {count}")
    return source.replace(old, new, 1)


def build_changes():
    report_text = REPORT.read_text(encoding="utf-8")
    test_text = TESTS.read_text(encoding="utf-8")

    if "_safe_report_text" in report_text or "test_invalid_incoming_timestamp_cannot_overwrite_valid_latest" in test_text:
        raise RuntimeError("V1.2 patch appears to be already applied")

    report_text = replace_region(
        report_text,
        "_SECRET_KEY_RE = re.compile(",
        "@contextlib.contextmanager",
        REDACTION_BLOCK,
        "redaction helpers",
    )
    report_text = replace_region(
        report_text,
        "def _write_latest_if_newer(",
        "def _safe_component(",
        LATEST_BLOCK + "\n\n",
        "latest writer",
    )
    report_text = replace_region(
        report_text,
        "def _scan_summary(",
        "def build_market_radar_execution_report(",
        SCAN_BLOCK + "\n\n",
        "scan summary",
    )

    replacements = [
        ('    period = str(period_key or "")',
         '    period = _safe_report_text(period_key or "", max_length=80)'),
        ('        "status": status,',
         '        "status": _safe_report_text(status, max_length=64),'),
        ('        "reason": reason,',
         '        "reason": _safe_report_text(reason, max_length=160) if reason is not None else None,'),
        ('        "trading_date": str(date_str),',
         '        "trading_date": _safe_report_text(date_str, max_length=32),'),
        ('        "period_key": period or None,',
         '        "period_key": period or None,'),
        ('        "started_at": started_at,',
         '        "started_at": _safe_report_text(started_at, max_length=80),'),
        ('                "stage": "scheduler_execution",',
         '                "stage": "scheduler_execution",'),
        ('                "error_type": type(error).__name__,',
         '                "error_type": _safe_report_text(type(error).__name__, max_length=128),'),
        ('                    "stage": str(reason or "market_radar"),',
         '                    "stage": _safe_report_text(reason or "market_radar", max_length=160),'),
        ('                    "error_type": "MarketRadarPartialResult",',
         '                    "error_type": "MarketRadarPartialResult",'),
        ('json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\\n"',
         'json.dumps(payload, ensure_ascii=False, indent=2, default=str, allow_nan=False) + "\\n"'),
    ]
    for old, new in replacements:
        report_text = replace_once(report_text, old, new, f"replace {old[:48]!r}")

    test_marker = '\n\nif __name__ == "__main__":'
    if test_text.count(test_marker) != 1:
        raise RuntimeError("test insertion point changed")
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
    print("Hardening: fail-closed latest timestamp checks, expanded credential/signed-URL redaction, bounded scan summaries, and strict JSON numbers.")
    if not args.apply:
        print("DRY RUN ONLY. Re-run with --apply to apply this patch.")
        return

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    changed = []
    try:
        for path, content in ((REPORT, new_report), (TESTS, new_tests)):
            original = path.read_bytes()
            backup = path.with_name(
                f"{path.name}.report_v12_{stamp}_{hashlib.sha256(original).hexdigest()[:8]}.bak"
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
