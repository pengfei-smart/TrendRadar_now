"""Offline tests of the public quote probe. Mock only HTTP and retry delays."""
from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime, timezone
import io
import json
import unittest
from unittest.mock import Mock, patch

import requests

from scripts.market_data import live_quote_smoke as smoke


def record(**changes):
    return dict({"f12": "600000", "f2": 10.5, "f3": 0.0, "f6": 1250,
                 "f124": int(datetime.now(timezone.utc).timestamp()) - 2}, **changes)


def reply(*records):
    response = Mock()
    response.json.return_value = {"data": {"diff": list(records)}}
    return response


class LiveQuoteProbeTests(unittest.TestCase):
    def setUp(self):
        session = patch("trendradar.market_data.quote_fetcher.requests.Session")
        self.http = session.start().return_value
        self.addCleanup(session.stop)
        wait = patch.object(smoke.time, "sleep")
        self.wait = wait.start()
        self.addCleanup(wait.stop)

    def test_bound_and_validate_codes(self):
        self.assertEqual(smoke.parse_codes("600000, 600000, 000001"), ["600000", "000001"])
        for s in ("", "１２３４５６", "bad", ",".join(f"{n:06d}" for n in range(11))):
            with self.subTest(value=s), self.assertRaises(ValueError):
                smoke.parse_codes(s)

    def test_valid_fields_and_timeouts(self):
        self.http.get.return_value = reply(record())
        result = smoke.probe(["600000"], 180)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["freshness_counts"]["fresh"], 1)
        self.assertIsNone(result["quotes"][0]["volume_ratio"])
        self.assertEqual(self.http.get.call_args.kwargs["timeout"], (5.0, 20.0))
        self.http.close.assert_called_once()

    def test_missing_bad_or_future_timestamp_never_uses_collection_time(self):
        for stamp in (None, "-", "bad", 0, int(datetime.now(timezone.utc).timestamp()) + 3600):
            with self.subTest(stamp=stamp):
                self.http.get.return_value = reply(record(f124=stamp))
                report = smoke.probe(["600000"], 180)
                self.assertEqual(report["status"], "partial")
                self.assertEqual(report["freshness_status"], "invalid")
                self.assertIsNone(report["quotes"][0]["provider_timestamp"])
                self.assertIsNone(report["quotes"][0]["quote_age_seconds"])
                self.assertEqual(report["data_quality_status"], "failed")

    def test_missing_code_or_required_fields_not_full_pass(self):
        self.http.get.return_value = reply(record(f6=None, f3="-"))
        report = smoke.probe(["600000", "000001"], 180)
        self.assertEqual(report["missing_codes"], ["000001"])
        self.assertEqual(report["coverage"], 0.5)
        self.assertEqual(report["quotes"][0]["missing_or_invalid"], ["change_pct", "turnover"])
        self.assertEqual(report["status"], "partial")
        self.assertEqual(self.http.get.call_count, 1)

    def test_timeout_then_recovery_retains_both_attempts(self):
        self.http.get.side_effect = [requests.ReadTimeout("private-error"), reply(record())]
        report = smoke.probe(["600000"], 180)
        self.assertEqual([r["status"] for r in report["attempts"]], ["failed", "success"])
        self.assertEqual(report["attempts"][0]["batch_error_types"], ["ReadTimeout"])
        self.assertNotIn("private-error", json.dumps(report))
        self.wait.assert_called_once_with(1.0)

    def test_timeout_budget_is_two_requests(self):
        self.http.get.side_effect = requests.ConnectTimeout("private-error")
        report = smoke.probe(["600000"], 180)
        self.assertEqual(self.http.get.call_count, 2)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["freshness_status"], "not_available")
        self.assertNotIn("private-error", json.dumps(report))
        self.http.close.assert_called_once()

    def test_http_error_does_not_retry_or_expose_error_message(self):
        self.http.get.side_effect = requests.HTTPError("private-error")
        output = io.StringIO()
        with patch("sys.argv", ["smoke"]), redirect_stdout(output):
            self.assertEqual(smoke.main(), 1)
        self.assertEqual(self.http.get.call_count, 1)
        self.assertEqual(json.loads(output.getvalue())["attempts"][0]["batch_error_types"], ["HTTPError"])
        self.assertNotIn("private-error", output.getvalue())

    def test_stale_complete_snapshot_explicitly_warns(self):
        self.http.get.return_value = reply(record(f124=1600000000))
        output, warnings = io.StringIO(), io.StringIO()
        with patch("sys.argv", ["smoke", "--codes", "600000"]), redirect_stdout(output), redirect_stderr(warnings):
            self.assertEqual(smoke.main(), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report["data_quality_status"], "passed")
        self.assertEqual(report["status"], "stale")
        self.assertEqual(report["freshness_counts"]["stale"], 1)
        self.assertIn("freshness not verified", warnings.getvalue())
