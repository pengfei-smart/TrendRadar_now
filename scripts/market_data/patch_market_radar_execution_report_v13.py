from __future__ import annotations

import shutil
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REPORT = ROOT / "trendradar/market_data/market_radar_execution_report.py"
TESTS = ROOT / "tests/market_data/test_market_radar_execution_report.py"

OLD_LOGIC = '''    persistence_status = "not_applicable"
    if reason == "persistence_failed":
        persistence_status = "failed"
    elif "persistence" in result:
        persistence_status = "success"
'''
NEW_LOGIC = '''    persistence_payload = result.get("persistence")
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
'''
OLD_FIXTURE = '''            "persistence": {"persistence": "remote"},
'''
NEW_FIXTURE = '''            "persistence": {
                "status": "success",
                "persistence": "remote",
                "upload": {"status": "success"},
                "snapshot_cleanup": {"status": "removed"},
            },
'''
NEW_TESTS = '''
    def test_persistence_observability_distinguishes_remote_upload_and_cleanup(self):
        report = report_module.build_market_radar_execution_report(
            result={
                "status": "completed",
                "persistence": {
                    "status": "success",
                    "persistence": "remote",
                    "upload": {"status": "success"},
                    "snapshot_cleanup": {"status": "pending"},
                },
            },
            date_str="2026-12-09",
            schedule=self.schedule,
            started_at="2026-12-09T08:33:00+08:00",
        )
        self.assertEqual(report["database_persistence_status"], "success")
        self.assertEqual(report["database_persistence_mode"], "remote")
        self.assertEqual(report["database_upload_status"], "success")
        self.assertEqual(report["database_snapshot_cleanup_status"], "pending")

    def test_local_only_persistence_marks_upload_and_cleanup_not_applicable(self):
        report = report_module.build_market_radar_execution_report(
            result={
                "status": "completed",
                "persistence": {
                    "status": "success",
                    "persistence": "local_only",
                },
            },
            date_str="2026-12-09",
            schedule=self.schedule,
            started_at="2026-12-09T08:33:00+08:00",
        )
        self.assertEqual(report["database_persistence_status"], "success")
        self.assertEqual(report["database_persistence_mode"], "local_only")
        self.assertEqual(report["database_upload_status"], "not_applicable")
        self.assertEqual(
            report["database_snapshot_cleanup_status"], "not_applicable"
        )

    def test_missing_or_incomplete_persistence_is_not_assumed_successful(self):
        report = report_module.build_market_radar_execution_report(
            result={
                "status": "completed",
                "persistence": {"persistence": "remote"},
            },
            date_str="2026-12-09",
            schedule=self.schedule,
            started_at="2026-12-09T08:33:00+08:00",
        )
        self.assertEqual(report["database_persistence_status"], "unknown")
        self.assertEqual(report["database_persistence_mode"], "remote")
        self.assertEqual(report["database_upload_status"], "unknown")
        self.assertEqual(
            report["database_snapshot_cleanup_status"], "unknown"
        )

    def test_persistence_failed_reason_remains_failed_without_upload_detail(self):
        report = report_module.build_market_radar_execution_report(
            result={
                "status": "partial",
                "reason": "persistence_failed",
                "database": {"status": "started"},
            },
            date_str="2026-12-09",
            schedule=self.schedule,
            started_at="2026-12-09T08:33:00+08:00",
        )
        self.assertEqual(report["database_persistence_status"], "failed")
        self.assertEqual(report["database_persistence_mode"], "unknown")
        self.assertEqual(report["database_upload_status"], "unknown")
        self.assertEqual(
            report["database_snapshot_cleanup_status"], "unknown"
        )

    def test_explicit_upload_failure_overrides_overall_persistence_success(self):
        report = report_module.build_market_radar_execution_report(
            result={
                "status": "completed",
                "persistence": {
                    "status": "success",
                    "persistence": "remote",
                    "upload": {"status": "failed"},
                    "snapshot_cleanup": {"status": "removed"},
                },
            },
            date_str="2026-12-09",
            schedule=self.schedule,
            started_at="2026-12-09T08:33:00+08:00",
        )
        self.assertEqual(report["database_persistence_status"], "failed")
        self.assertEqual(report["database_upload_status"], "failed")
'''
def replace_once(text: str, old: str, new: str, label: str) -> str:
    count = text.count(old)
    if count != 1:
        raise RuntimeError(f"{label}: expected exactly one match, found {count}")
    return text.replace(old, new, 1)

def main() -> int:
    if not REPORT.is_file() or not TESTS.is_file():
        print("ERROR: run this script from the TrendRadar repository root.")
        return 2

    report_text = REPORT.read_text(encoding="utf-8")
    tests_text = TESTS.read_text(encoding="utf-8")

    if '"database_persistence_mode"' in report_text:
        print("ERROR: OBS V1.3 fields already exist; refusing duplicate patch.")
        return 3
    if "test_persistence_observability_distinguishes_remote_upload_and_cleanup" in tests_text:
        print("ERROR: OBS V1.3 tests already exist; refusing duplicate patch.")
        return 3

    try:
        new_report = replace_once(report_text, OLD_LOGIC, NEW_LOGIC, "report logic")
        new_report = replace_once(
            new_report,
            '        "database_persistence_status": persistence_status,\n',
            '        "database_persistence_status": persistence_status,\n'
            '        "database_persistence_mode": persistence_mode,\n'
            '        "database_upload_status": upload_status,\n'
            '        "database_snapshot_cleanup_status": snapshot_cleanup_status,\n',
            "report fields",
        )
        new_tests = replace_once(tests_text, OLD_FIXTURE, NEW_FIXTURE, "success fixture")
        new_tests = replace_once(
            new_tests,
            '\n\nif __name__ == "__main__":\n',
            NEW_TESTS + '\n\nif __name__ == "__main__":\n',
            "test insertion point",
        )
    except RuntimeError as exc:
        print(f"ERROR: preflight failed: {exc}")
        return 4

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backups = [
        (REPORT, REPORT.with_name(REPORT.name + f".obs_v13_{stamp}.bak")),
        (TESTS, TESTS.with_name(TESTS.name + f".obs_v13_{stamp}.bak")),
    ]
    written = []
    try:
        for source, backup in backups:
            shutil.copy2(source, backup)
        REPORT.write_text(new_report, encoding="utf-8", newline="\n")
        written.append(REPORT)
        TESTS.write_text(new_tests, encoding="utf-8", newline="\n")
        written.append(TESTS)
    except Exception as exc:
        for path in reversed(written):
            original = next(src for src, _ in backups if src == path)
            backup = next(dst for src, dst in backups if src == path)
            shutil.copy2(backup, original)
        print(f"ERROR: patch failed and modified files were rolled back: {exc}")
        return 5

    print("OBS V1.3 patch applied.")
    print("Modified:")
    print(f"  {REPORT.relative_to(ROOT)}")
    print(f"  {TESTS.relative_to(ROOT)}")
    print("Backups:")
    for _, backup in backups:
        print(f"  {backup.name}")
    print("No Git, database, or remote-storage operations were performed.")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
