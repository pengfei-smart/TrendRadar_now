#!/usr/bin/env python3
"""Apply the MarketRadar scheduled execution report patch.

The patch preserves the existing scheduler function's return values and exception
behavior. It adds an outer reporting wrapper and an independent JSON writer.
"""
from __future__ import annotations

import argparse
import ast
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INTEGRATION = ROOT / "trendradar/market_data/market_radar_integration.py"
REPORT_MODULE = ROOT / "trendradar/market_data/market_radar_execution_report.py"
TEST_MODULE = ROOT / "tests/market_data/test_market_radar_execution_report.py"

OLD_NAME = "run_market_radar_for_schedule"
PRIVATE_NAME = "_run_market_radar_for_schedule_without_report"

REPORT_SOURCE = r'''"""Independent JSON execution reports for scheduled MarketRadar runs."""
from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import Any, Mapping

_SHANGHAI = ZoneInfo("Asia/Shanghai")
DEFAULT_REPORT_DIR = Path("output/market")


def _now() -> str:
    return datetime.now(_SHANGHAI).isoformat(timespec="seconds")


def _safe_component(value: object, fallback: str) -> str:
    text = str(value or "").strip()
    text = re.sub(r"[^A-Za-z0-9_.-]+", "_", text)
    text = text.strip("._-")
    return text[:64] or fallback


def _scan_summary(scan: object) -> dict[str, Any] | None:
    if not isinstance(scan, Mapping):
        return None
    summary: dict[str, Any] = {}
    for key in ("status", "event_count", "security_count", "selected_count"):
        if key in scan:
            summary[key] = scan[key]
    run = scan.get("run")
    if isinstance(run, Mapping):
        summary["run"] = {
            key: run[key]
            for key in ("run_id", "candidate_count", "pushed_count")
            if key in run
        }
    return summary


def build_market_radar_execution_report(
    *,
    result: Mapping[str, Any] | None,
    date_str: str,
    schedule: object,
    started_at: str,
    error: Exception | None = None,
) -> dict[str, Any]:
    """Build a bounded, JSON-safe report without copying candidate payloads."""
    result = result if isinstance(result, Mapping) else {}
    period_key = getattr(schedule, "period_key", None)
    period = str(period_key or "")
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

    persistence_status = "not_applicable"
    if reason == "persistence_failed":
        persistence_status = "failed"
    elif "persistence" in result:
        persistence_status = "success"

    once = bool(getattr(schedule, "once_analyze", False) and period_key)
    execution_recording_status = "not_applicable"
    if reason == "execution_recording_failed":
        execution_recording_status = "failed"
    elif once and status == "completed" and result.get("scan") is not None:
        execution_recording_status = "success"
    elif once and result.get("scan") is not None:
        execution_recording_status = "not_recorded"

    report: dict[str, Any] = {
        "report_version": 1,
        "report_type": "market_radar_scheduled_execution",
        "run_id": uuid.uuid4().hex,
        "trading_date": str(date_str),
        "period_key": period or None,
        "evaluation_session": evaluation_session,
        "status": status,
        "reason": reason,
        "started_at": started_at,
        "completed_at": _now(),
        "database_start": result.get("database"),
        "database_persistence_status": persistence_status,
        "persistence": result.get("persistence"),
        "universe_refresh": result.get("refresh"),
        "event_collection": result.get("events"),
        "radar_scan": _scan_summary(result.get("scan")),
        "calendar_maintenance": result.get("calendar"),
        "execution_recording_status": execution_recording_status,
        "error": (
            {
                "stage": "scheduler_execution",
                "error_type": type(error).__name__,
                "error_message": str(error),
            }
            if error is not None
            else (
                {
                    "stage": str(reason or "market_radar"),
                    "error_type": "MarketRadarPartialResult",
                    "error_message": str(result.get("error") or reason),
                }
                if status == "partial"
                else None
            )
        ),
    }
    return report


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n",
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
) -> dict[str, str]:
    """Write one immutable history report and atomically refresh the latest copy."""
    report = build_market_radar_execution_report(
        result=result,
        date_str=date_str,
        schedule=schedule,
        started_at=started_at,
        error=error,
    )
    configured_dir = os.environ.get("TRENDRADAR_MARKET_REPORT_DIR", "").strip()
    report_dir = Path(configured_dir) if configured_dir else DEFAULT_REPORT_DIR
    date_part = _safe_component(date_str, "unknown-date")
    session_part = _safe_component(report["evaluation_session"], "unspecified")
    history_dir = report_dir / "reports"
    history_path = history_dir / (
        f"{date_part}_{session_part}_{report['run_id']}.json"
    )
    latest_path = report_dir / "latest_scheduled_radar_report.json"

    _atomic_write_json(history_path, report)
    _atomic_write_json(latest_path, report)
    return {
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
'''

TEST_SOURCE = r'''from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from trendradar.market_data import market_radar_execution_report as report_module
from trendradar.market_data.market_radar_integration import (
    run_market_radar_for_schedule,
)


class MarketRadarExecutionReportTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.report_dir = Path(self.temp_dir.name)
        self.schedule = SimpleNamespace(
            period_key="morning_decision",
            once_analyze=True,
        )

    def _read_reports(self):
        history = list((self.report_dir / "reports").glob("*.json"))
        latest = self.report_dir / "latest_scheduled_radar_report.json"
        return history, json.loads(latest.read_text(encoding="utf-8"))

    def test_success_preserves_original_result_and_writes_history_and_latest(self):
        expected = {
            "status": "completed",
            "database": {"status": "started"},
            "persistence": {"persistence": "remote"},
            "scan": {
                "status": "success",
                "event_count": 3,
                "security_count": 12,
                "selected_count": 2,
                "run": {
                    "run_id": "scan-123",
                    "candidate_count": 8,
                    "pushed_count": 2,
                },
                "candidates": [{"large": "payload must not be copied"}],
            },
            "refresh": {"security_master": {"status": "success"}},
            "events": {"combined": {"status": "completed", "event_count": 3}},
        }
        with (
            patch.object(report_module, "DEFAULT_REPORT_DIR", self.report_dir),
            patch(
                "trendradar.market_data.market_radar_integration."
                "_run_market_radar_for_schedule_without_report",
                return_value=expected,
            ),
        ):
            actual = run_market_radar_for_schedule(
                config={},
                scheduler=object(),
                schedule=self.schedule,
                date_str="2026-12-09",
            )

        self.assertIs(actual, expected)
        history, latest = self._read_reports()
        self.assertEqual(len(history), 1)
        self.assertEqual(latest["status"], "completed")
        self.assertEqual(latest["evaluation_session"], "morning_0833")
        self.assertEqual(latest["radar_scan"]["run"]["run_id"], "scan-123")
        self.assertNotIn("candidates", latest["radar_scan"])
        self.assertEqual(latest["database_persistence_status"], "success")
        self.assertEqual(latest["execution_recording_status"], "success")

    def test_partial_persistence_failure_is_recorded_without_changing_result(self):
        expected = {
            "status": "partial",
            "reason": "persistence_failed",
            "database": {"status": "started"},
            "scan": {"status": "success", "selected_count": 1},
            "error": "OSError: remote upload failed",
        }
        with (
            patch.object(report_module, "DEFAULT_REPORT_DIR", self.report_dir),
            patch(
                "trendradar.market_data.market_radar_integration."
                "_run_market_radar_for_schedule_without_report",
                return_value=expected,
            ),
        ):
            actual = run_market_radar_for_schedule(
                config={},
                scheduler=object(),
                schedule=self.schedule,
                date_str="2026-12-09",
            )

        self.assertIs(actual, expected)
        _, latest = self._read_reports()
        self.assertEqual(latest["status"], "partial")
        self.assertEqual(latest["reason"], "persistence_failed")
        self.assertEqual(latest["database_persistence_status"], "failed")

    def test_exception_is_reported_and_original_exception_is_reraised(self):
        failure = RuntimeError("remote database object is missing")
        with (
            patch.object(report_module, "DEFAULT_REPORT_DIR", self.report_dir),
            patch(
                "trendradar.market_data.market_radar_integration."
                "_run_market_radar_for_schedule_without_report",
                side_effect=failure,
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "remote database object is missing"):
                run_market_radar_for_schedule(
                    config={},
                    scheduler=object(),
                    schedule=self.schedule,
                    date_str="2026-12-09",
                )

        history, latest = self._read_reports()
        self.assertEqual(len(history), 1)
        self.assertEqual(latest["status"], "failed")
        self.assertEqual(latest["error"]["error_type"], "RuntimeError")
        self.assertIn("remote database object is missing", latest["error"]["error_message"])

    def test_skipped_result_is_also_recorded(self):
        expected = {"status": "skipped", "reason": "analyze_disabled"}
        with (
            patch.object(report_module, "DEFAULT_REPORT_DIR", self.report_dir),
            patch(
                "trendradar.market_data.market_radar_integration."
                "_run_market_radar_for_schedule_without_report",
                return_value=expected,
            ),
        ):
            actual = run_market_radar_for_schedule(
                config={},
                scheduler=object(),
                schedule=self.schedule,
                date_str="2026-12-09",
            )

        self.assertIs(actual, expected)
        _, latest = self._read_reports()
        self.assertEqual(latest["status"], "skipped")
        self.assertEqual(latest["reason"], "analyze_disabled")

    def test_report_write_failure_does_not_replace_successful_scan_result(self):
        expected = {"status": "completed", "scan": {"status": "success"}}
        with (
            patch(
                "trendradar.market_data.market_radar_integration."
                "_run_market_radar_for_schedule_without_report",
                return_value=expected,
            ),
            patch(
                "trendradar.market_data.market_radar_execution_report."
                "write_market_radar_execution_report",
                side_effect=OSError("disk full"),
            ),
        ):
            actual = run_market_radar_for_schedule(
                config={},
                scheduler=object(),
                schedule=self.schedule,
                date_str="2026-12-09",
            )
        self.assertIs(actual, expected)


if __name__ == "__main__":
    unittest.main()
'''

WRAPPER_SOURCE = r'''

def run_market_radar_for_schedule(
    *,
    config: Mapping[str, Any],
    scheduler: object,
    schedule: object,
    date_str: str,
    raw_rss_items=None,
    hot_results=None,
    id_to_name=None,
    context_factory=None,
    lifecycle_factory=None,
    quote_fetcher_factory=None,
    refresh_func=None,
    collect_func=None,
    run_once_func=None,
    enable_calendar_maintenance=False,
    calendar_storage_factory=None,
    calendar_service_factory=None,
) -> dict[str, Any]:
    """Run the scheduled MarketRadar flow and persist an independent JSON report.

    The original return value and exception behavior are intentionally preserved.
    Report-write failures are logged but never mask a scan result or its exception.
    """
    from .market_radar_execution_report import (
        write_market_radar_execution_report,
    )
    from datetime import datetime
    from zoneinfo import ZoneInfo

    started_at = datetime.now(
        ZoneInfo("Asia/Shanghai")
    ).isoformat(timespec="seconds")

    kwargs = {
        "config": config,
        "scheduler": scheduler,
        "schedule": schedule,
        "date_str": date_str,
        "raw_rss_items": raw_rss_items,
        "hot_results": hot_results,
        "id_to_name": id_to_name,
        "context_factory": context_factory,
        "lifecycle_factory": lifecycle_factory,
        "quote_fetcher_factory": quote_fetcher_factory,
        "refresh_func": refresh_func,
        "collect_func": collect_func,
        "run_once_func": run_once_func,
        "enable_calendar_maintenance": enable_calendar_maintenance,
        "calendar_storage_factory": calendar_storage_factory,
        "calendar_service_factory": calendar_service_factory,
    }

    try:
        result = _run_market_radar_for_schedule_without_report(**kwargs)
    except Exception as exc:
        try:
            saved = write_market_radar_execution_report(
                result=None,
                date_str=date_str,
                schedule=schedule,
                started_at=started_at,
                error=exc,
            )
            print(
                "[MarketRadar] execution report="
                f"{saved['history_path']} status={saved['status']}"
            )
        except Exception as report_error:
            print(
                "[MarketRadar] execution report write failed: "
                f"{type(report_error).__name__}: {report_error}"
            )
        raise

    try:
        saved = write_market_radar_execution_report(
            result=result,
            date_str=date_str,
            schedule=schedule,
            started_at=started_at,
        )
        print(
            "[MarketRadar] execution report="
            f"{saved['history_path']} status={saved['status']}"
        )
    except Exception as report_error:
        print(
            "[MarketRadar] execution report write failed: "
            f"{type(report_error).__name__}: {report_error}"
        )

    return result
'''


def prepare() -> tuple[str, str, str]:
    if not INTEGRATION.is_file():
        raise RuntimeError(f"Target integration file not found: {INTEGRATION}")
    if REPORT_MODULE.exists():
        raise RuntimeError(f"Refusing to overwrite existing file: {REPORT_MODULE}")
    if TEST_MODULE.exists():
        raise RuntimeError(f"Refusing to overwrite existing file: {TEST_MODULE}")

    original = INTEGRATION.read_text(encoding="utf-8")
    tree = ast.parse(original)
    matches = [
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == OLD_NAME
    ]
    if len(matches) != 1:
        raise RuntimeError(
            f"Expected exactly one top-level {OLD_NAME} definition; found {len(matches)}"
        )
    if PRIVATE_NAME in original:
        raise RuntimeError(f"Private wrapper target already exists: {PRIVATE_NAME}")

    updated = original.replace(
        f"def {OLD_NAME}(",
        f"def {PRIVATE_NAME}(",
        1,
    )
    updated += WRAPPER_SOURCE
    ast.parse(updated)
    ast.parse(REPORT_SOURCE)
    ast.parse(TEST_SOURCE)
    return original, updated, str(matches[0].lineno)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    try:
        original, updated, line = prepare()
    except Exception as exc:
        print(f"PRECHECK FAILED: {type(exc).__name__}: {exc}")
        return 2

    print("PRECHECK PASSED")
    print(f"Target: {INTEGRATION}")
    print(f"Existing function definition: line {line}")
    print(f"New file: {REPORT_MODULE}")
    print(f"New test: {TEST_MODULE}")
    print("Existing return dictionaries and exception propagation are preserved.")
    print("No database, configuration, workflow, or user data files are touched.")

    if not args.apply:
        print("DRY RUN ONLY. Re-run with --apply to apply this patch.")
        return 0

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = INTEGRATION.with_name(
        f"{INTEGRATION.name}.market_radar_report_v1_{stamp}.bak"
    )
    shutil.copy2(INTEGRATION, backup)
    print(f"Backup created: {backup}")

    # Stage new files first. Exclusive creation prevents overwriting user files.
    try:
        REPORT_MODULE.write_text(REPORT_SOURCE, encoding="utf-8")
        TEST_MODULE.write_text(TEST_SOURCE, encoding="utf-8")
        INTEGRATION.write_text(updated, encoding="utf-8")
    except Exception as exc:
        print(
            "APPLY INCOMPLETE. No existing user files were deleted. "
            f"Inspect the created files and backup {backup} before retrying."
        )
        print(f"{type(exc).__name__}: {exc}")
        return 3

    print("PATCH APPLIED")
    print("Next: python -m py_compile "
          "trendradar/market_data/market_radar_integration.py "
          "trendradar/market_data/market_radar_execution_report.py "
          "tests/market_data/test_market_radar_execution_report.py")
    print("Then: python -m unittest "
          "tests.market_data.test_market_radar_execution_report -v")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
