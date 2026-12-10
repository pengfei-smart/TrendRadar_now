from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REPORT = ROOT / "trendradar" / "market_data" / "market_radar_execution_report.py"
TESTS = ROOT / "tests" / "market_data" / "test_market_radar_execution_report.py"


def replace_once(text: str, old: str, new: str, label: str) -> str:
    count = text.count(old)
    if count != 1:
        raise RuntimeError(f"{label}: expected exactly one match, found {count}")
    return text.replace(old, new, 1)


def main() -> None:
    for path in (REPORT, TESTS):
        if not path.is_file():
            raise SystemExit(f"目标文件不存在：{path}")

    report_text = REPORT.read_text(encoding="utf-8")
    test_text = TESTS.read_text(encoding="utf-8")

    helpers = '''def _nested_component_health(value: Any) -> str:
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
'''
    report_text = replace_once(
        report_text,
        "def build_market_radar_execution_report(\n",
        helpers,
        "insert report status helpers",
    )

    old_recording = '''    once = bool(getattr(schedule, "once_analyze", False) and period_key)
    execution_recording_status = "not_applicable"
    if reason == "execution_recording_failed":
        execution_recording_status = "failed"
    elif once and status == "completed" and result.get("scan") is not None:
        execution_recording_status = "success"
    elif once and result.get("scan") is not None:
        execution_recording_status = "not_recorded"

    report: dict[str, Any] = {
'''
    new_recording = '''    once = bool(getattr(schedule, "once_analyze", False) and period_key)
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
    if status == "partial":
        if reason is not None:
            partial_error = {
                "stage": _safe_report_text(reason, max_length=160),
                "error_type": "MarketRadarPartialResult",
                "error_message": _redact_error_message(result.get("error") or reason),
            }
        elif radar_status in {"partial", "failed", "unknown"}:
            partial_error = {
                "stage": "market_radar",
                "error_type": "MarketRadarPartialResult",
                "error_message": _redact_error_message(
                    result.get("error") or "radar execution was partial"
                ),
            }

    report: dict[str, Any] = {
'''
    report_text = replace_once(
        report_text, old_recording, new_recording, "replace execution status logic"
    )

    report_text = replace_once(
        report_text,
        '''        "status": _safe_report_text(status, max_length=64),
        "reason": _safe_report_text(reason, max_length=160) if reason is not None else None,
''',
        '''        "status": _safe_report_text(status, max_length=64),
        "radar_status": radar_status,
        "calendar_status": calendar_status,
        "reason": _safe_report_text(reason, max_length=160) if reason is not None else None,
''',
        "add independent status fields",
    )

    report_text = replace_once(
        report_text,
        '''        "error": (
            {
                "stage": "scheduler_execution",
                "error_type": _safe_report_text(type(error).__name__, max_length=128),
                "error_message": _redact_error_message(error),
            }
            if error is not None
            else (
                {
                    "stage": _safe_report_text(reason or "market_radar", max_length=160),
                    "error_type": "MarketRadarPartialResult",
                    "error_message": _redact_error_message(result.get("error") or reason),
                }
                if status == "partial"
                else None
            )
        ),
''',
        '''        "error": (
            {
                "stage": "scheduler_execution",
                "error_type": _safe_report_text(type(error).__name__, max_length=128),
                "error_message": _redact_error_message(error),
            }
            if error is not None
            else partial_error
        ),
''',
        "replace error attribution",
    )

    new_tests = '''    def test_calendar_partial_does_not_mislabel_successful_radar(self):
        report = report_module.build_market_radar_execution_report(
            result={
                "status": "partial",
                "scan": {"status": "success", "selected_count": 2},
                "refresh": {"security_master": {"status": "success"}},
                "events": {"combined": {"status": "completed"}},
                "calendar": {"status": "partial", "reason": "validation_failed"},
            },
            date_str="2026-12-09",
            schedule=self.schedule,
            started_at="2026-12-09T08:33:00+08:00",
        )
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["radar_status"], "success")
        self.assertEqual(report["calendar_status"], "partial")
        self.assertEqual(report["execution_recording_status"], "success")
        self.assertIsNone(report["error"])

    def test_calendar_execution_record_failure_is_not_attributed_to_radar(self):
        report = report_module.build_market_radar_execution_report(
            result={
                "status": "partial",
                "reason": "calendar_execution_recording_failed",
                "scan": {"status": "success"},
                "calendar": {"status": "completed"},
                "error": "scheduler write failed",
            },
            date_str="2026-12-09",
            schedule=self.schedule,
            started_at="2026-12-09T08:33:00+08:00",
        )
        self.assertEqual(report["radar_status"], "success")
        self.assertEqual(report["calendar_status"], "completed")
        self.assertEqual(report["execution_recording_status"], "not_recorded")
        self.assertEqual(report["error"]["stage"], "calendar_execution_recording_failed")

    def test_radar_failure_is_reported_separately_from_calendar(self):
        report = report_module.build_market_radar_execution_report(
            result={
                "status": "partial",
                "scan": {"status": "failed"},
                "calendar": {"status": "completed"},
            },
            date_str="2026-12-09",
            schedule=self.schedule,
            started_at="2026-12-09T08:33:00+08:00",
        )
        self.assertEqual(report["radar_status"], "failed")
        self.assertEqual(report["calendar_status"], "completed")
        self.assertEqual(report["execution_recording_status"], "not_recorded")
        self.assertEqual(report["error"]["stage"], "market_radar")

    def test_calendar_failure_without_scan_does_not_create_radar_error(self):
        report = report_module.build_market_radar_execution_report(
            result={
                "status": "partial",
                "calendar": {"status": "failed", "reason": "provider_error"},
            },
            date_str="2026-12-09",
            schedule=self.schedule,
            started_at="2026-12-09T08:33:00+08:00",
        )
        self.assertEqual(report["radar_status"], "unknown")
        self.assertEqual(report["calendar_status"], "failed")
        self.assertIsNone(report["error"])

    def test_persistence_failed_reason_remains_failed_without_upload_detail(self):
'''
    test_text = replace_once(
        test_text,
        "    def test_persistence_failed_reason_remains_failed_without_upload_detail(self):\n",
        new_tests,
        "insert report regression tests",
    )

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    report_backup = REPORT.with_name(f"{REPORT.name}.status_split_{stamp}.bak")
    tests_backup = TESTS.with_name(f"{TESTS.name}.status_split_{stamp}.bak")
    shutil.copy2(REPORT, report_backup)
    shutil.copy2(TESTS, tests_backup)

    try:
        REPORT.write_text(report_text, encoding="utf-8")
        TESTS.write_text(test_text, encoding="utf-8")
    except Exception:
        shutil.copy2(report_backup, REPORT)
        shutil.copy2(tests_backup, TESTS)
        raise

    print("market_radar_execution_report.py patched: True")
    print("test_market_radar_execution_report.py patched: True")
    print(f"备份文件：{report_backup.name}")
    print(f"备份文件：{tests_backup.name}")
    print("仅修改授权的两个文件；未执行任何 Git 操作。")


if __name__ == "__main__":
    main()
