from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from trendradar.market_data import market_radar_execution_report as report_module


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

    def test_calendar_partial_does_not_mislabel_successful_radar(self):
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




class QuoteDiagnosticsReportTests(unittest.TestCase):
    def test_quote_diagnostics_report_uses_allowlist(self):
        result = report_module._quote_diagnostics_summary({
            "status": "partial", "requested_count": 5, "returned_count": 3,
            "raw_payload": "do-not-copy",
            "providers": [{"source": "eastmoney", "status": "failed",
                           "error_type": "Timeout", "error_message": "secret"}],
        })
        self.assertEqual(result["status"], "partial")
        self.assertNotIn("raw_payload", repr(result))
        self.assertNotIn("secret", repr(result))


class QuoteDiagnosticsReportInputTests(unittest.TestCase):
    def test_explicit_quote_diagnostics_are_included_in_exception_report(self):
        diagnostics = {
            "status": "partial",
            "requested_count": 4,
            "returned_count": 2,
            "provider_count": 1,
            "providers": [{
                "source": "eastmoney",
                "status": "failed",
                "error_type": "Timeout",
                "error_message": "must-not-leak",
            }],
            "raw_payload": "must-not-copy",
        }
        report = report_module.build_market_radar_execution_report(
            result=None,
            date_str="2026-12-11",
            schedule=SimpleNamespace(
                period_key="morning_decision",
                once_analyze=True,
            ),
            started_at="2026-12-11T08:33:00+08:00",
            error=RuntimeError("scan failed"),
            quote_diagnostics=diagnostics,
        )
        self.assertEqual(report["quote_diagnostics"]["status"], "partial")
        self.assertEqual(
            report["quote_diagnostics"]["requested_count"], 4
        )
        self.assertNotIn("must-not-leak", repr(report["quote_diagnostics"]))
        self.assertNotIn("raw_payload", repr(report["quote_diagnostics"]))


if __name__ == "__main__":
    unittest.main()
