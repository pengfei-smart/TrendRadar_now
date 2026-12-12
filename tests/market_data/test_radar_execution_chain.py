"""Exercise provider parsing, event mapping, ranking, SQLite and scheduled JSON together."""
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

from trendradar.market_data.models import MarketEvent, Security
from trendradar.market_data.quote_fetcher import EastmoneyBatchQuoteProvider, QuoteFetcher
from trendradar.market_data.runner import run_once
from trendradar.market_data.storage import MarketStorage
from trendradar.market_data.workflow import run_market_workflow
from trendradar.market_data.workflow_context import MarketWorkflowContext
from tests.market_data.test_v15_migration import make_v14


class Feed:
    def __init__(self, *events):
        self.events = events

    def fetch(self, *, limit_per_feed):
        return self.events[:limit_per_feed]


def response(*records):
    result = Mock()
    result.json.return_value = {"data": {"diff": list(records)}}
    return result


def row(code, change=1.25, age=2):
    return {"f12": code, "f2": 12, "f3": change, "f6": 10000000,
            "f124": int(datetime.now(timezone.utc).timestamp()) - age,
            "ignored": "raw-provider-data"}


def provider(*responses, name="eastmoney_ulist", batch_size=100):
    session = Mock()
    session.get.side_effect = responses
    source = EastmoneyBatchQuoteProvider(session=session, batch_size=batch_size)
    source.source_name = name
    return source


class RadarExecutionChainTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "market.db"
        self.env = patch.dict(os.environ, {"TRENDRADAR_MARKET_REPORT_DIR": str(self.root)})
        self.env.start()
        self.addCleanup(self.env.stop)
        make_v14(self.db)
        storage = MarketStorage(str(self.db))
        storage.upsert_securities([Security(code, "fixture", "SH", "active")
                                   for code in ("600000", "600001")])
        with storage.connect() as db:
            db.execute("UPDATE security_master SET listing_status_source='fixture'")
            db.execute("INSERT INTO sector_master(sector_code,sector_name) VALUES('半导体','半导体')")
            db.executemany("INSERT INTO sector_membership(security_code,sector_code) VALUES(?,'半导体')",
                           [("600000",), ("600001",)])
        self.event = MarketEvent("synthetic", "offline", "GPU semiconductor demand",
                                 datetime.now(timezone.utc).isoformat())
        self.context = MarketWorkflowContext({"STORAGE": {"BACKEND": "local"}}, db_path=self.db)

    def scheduled(self, fetcher, empty=False):
        events = [] if empty else [self.event]
        with patch.object(self.context, "get_ai_request_guard") as guard:
            guard.return_value.is_allowed.return_value = False
            result = run_market_workflow(
                context=self.context, us_fetcher=Feed(*events), macro_fetcher=Feed(*events),
                quote_fetcher=fetcher, push_limit=1,
            )
        self.assertFalse(Path(str(self.db) + ".workflow.lock").exists())
        return result

    def check_result(self, result, status, count, expected_id=88):
        self.assertEqual(result["status"], status, result.get("errors"))
        files = result["metadata"]["execution_report"]
        history = json.loads(Path(files["history_path"]).read_text(encoding="utf-8"))
        latest = json.loads(Path(files["latest_path"]).read_text(encoding="utf-8"))
        self.assertEqual(latest, history)
        self.assertEqual(history["status"], "completed" if status == "success" else status)
        self.assertEqual(history["radar_status"], status)
        self.assertEqual(history["database_persistence_status"], "success")
        self.assertEqual(history["database_persistence_mode"], "local_only")
        self.assertEqual(history["database_upload_status"], "not_applicable")
        self.assertEqual(history["quote_diagnostics"], result["metadata"]["quote_diagnostics"])
        self.assertNotIn("raw-provider-data", json.dumps(history))
        self.assertNotIn("candidates", history["radar_scan"])
        self.assertEqual(history["radar_scan"]["run"]["run_id"], str(expected_id))
        with closing(sqlite3.connect(self.db)) as db:
            run = db.execute("""SELECT status,run_type,candidate_count,pushed_count,quote_source,
                              quote_data_at FROM radar_runs WHERE run_id=?""", (expected_id,)).fetchone()
            self.assertEqual(run[:4], (status, "scheduled", count, min(count, 1)))
            if status != "failed":
                self.assertEqual(history["radar_scan"]["run"]["quote_data_at"], run[5])
            self.assertEqual(db.execute("SELECT count(*) FROM radar_candidates WHERE run_id=?",
                                       (expected_id,)).fetchone()[0], count)
            self.assertEqual(db.execute("SELECT count(*) FROM radar_runs WHERE run_id IN (3,12)").fetchone()[0], 2)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        return history

    def test_success_ranks_all_and_links_exact_run(self):
        primary = provider(response(row("600000"), row("600001", 5)))
        history = self.check_result(self.scheduled(QuoteFetcher([primary])), "success", 2)
        self.assertEqual(history["quote_diagnostics"]["returned_count"], 2)
        self.assertEqual(history["radar_scan"]["event_count"], 1)
        self.assertEqual(history["radar_scan"]["selected_count"], 1)
        self.assertEqual(history["radar_scan"]["run"]["quote_source"], "eastmoney_ulist")
        self.assertEqual(primary.session.get.call_args.kwargs["timeout"], (5.0, 20.0))
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM market_events").fetchone()[0], 1)
            rows = db.execute("""SELECT code,pushed,quote_timestamp_quality FROM radar_candidates
                                WHERE run_id=88 ORDER BY score DESC""").fetchall()
            self.assertEqual(rows, [("600001", 1, "provider"), ("600000", 0, "provider")])

    def test_partial_batch_and_recovered_fallback(self):
        primary = provider(response(row("600000")), requests.Timeout(), batch_size=1)
        backup = provider(response(row("600001")), name="backup")
        history = self.check_result(self.scheduled(QuoteFetcher([primary, backup])), "partial", 2)
        self.assertEqual(backup.session.get.call_args.kwargs["params"]["secids"], "1.600001")
        self.assertEqual(history["quote_diagnostics"]["providers"][0]["batch_error_types"], ["Timeout"])
        self.assertEqual(history["radar_scan"]["run"]["quote_source"], "eastmoney_ulist+backup")

    def test_primary_unavailable_full_fallback_still_records_degradation(self):
        primary = provider(requests.ConnectionError())
        backup = provider(response(row("600000"), row("600001")), name="backup")
        history = self.check_result(self.scheduled(QuoteFetcher([primary, backup])), "partial", 2)
        self.assertEqual(history["quote_diagnostics"]["failed_provider_count"], 1)
        self.assertEqual(history["radar_scan"]["run"]["quote_source"], "backup")

    def test_missing_quote_without_backup(self):
        result = self.scheduled(QuoteFetcher([provider(response(row("600001")))]))
        history = self.check_result(result, "partial", 1)
        self.assertEqual(history["quote_diagnostics"]["returned_count"], 1)

    def test_stale_missing_and_future_timestamps_cannot_be_ranked(self):
        for offset, timestamp in enumerate([0, None, "bad", int(datetime.now(timezone.utc).timestamp()) + 3600,
                                             int(datetime.now(timezone.utc).timestamp()) - 3600]):
            with self.subTest(timestamp=timestamp):
                bad = dict(row("600001"), f124=timestamp)
                quote = provider(response(bad, row("600000")))
                report = self.check_result(self.scheduled(QuoteFetcher([quote])), "partial", 1, 88 + offset)
                with closing(sqlite3.connect(self.db)) as db:
                    saved = db.execute("SELECT code,quote_source_timestamp FROM radar_candidates WHERE run_id=?",
                                       (88 + offset,)).fetchone()
                self.assertEqual(saved, ("600000", report["radar_scan"]["run"]["quote_data_at"]))

    def test_no_candidates_does_not_reuse_previous_diagnostics(self):
        source = provider(response(row("600001")))
        fetcher = QuoteFetcher([source])
        self.check_result(self.scheduled(fetcher), "partial", 1)
        history = self.check_result(self.scheduled(fetcher, empty=True), "success", 0, 89)
        self.assertEqual(history["quote_diagnostics"]["status"], "not_run")
        self.assertEqual(history["quote_diagnostics"]["requested_count"], 0)
        self.assertEqual(source.session.get.call_count, 1)
        self.assertEqual(len(list((self.root / "reports").glob("*.json"))), 2)

    def test_all_providers_failed_preserves_failed_run_and_diagnostics(self):
        fetcher = QuoteFetcher([provider(requests.Timeout("private-provider-detail")),
                                provider(requests.ConnectionError(), name="secondary")])
        history = self.check_result(self.scheduled(fetcher), "failed", 0)
        self.assertEqual(history["quote_diagnostics"]["status"], "failed")
        self.assertEqual(history["quote_diagnostics"]["failed_provider_count"], 2)
        self.assertEqual(history["error"]["stage"], "radar_scan")
        self.assertNotIn("private-provider-detail", json.dumps(history))

    def test_report_io_failure_cannot_undo_committed_radar(self):
        with patch.dict(os.environ, {"TRENDRADAR_MARKET_REPORT_DIR": str(self.db)}):
            result = self.scheduled(QuoteFetcher([provider(response(row("600000"), row("600001")))]))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["errors"][-1]["stage"], "execution_report")
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT status,candidate_count FROM radar_runs WHERE run_id=88").fetchone(),
                             ("success", 2))

    def test_broken_latest_marks_workflow_partial_without_losing_history(self):
        latest = self.root / "latest_scheduled_radar_report.json"
        for invalid in ('{', '[]', '{"completed_at":"bad"}'):
            with self.subTest(invalid=invalid):
                latest.write_text(invalid, encoding="utf-8")
                result = self.scheduled(QuoteFetcher([provider(response(row("600000"), row("600001")))]))
                self.assertEqual(result["status"], "partial")
                self.assertEqual(result["errors"][-1]["stage"], "execution_report")
                files = result["metadata"]["execution_report"]
                self.assertEqual(files["latest_status"], "blocked")
                self.assertEqual(latest.read_text(encoding="utf-8"), invalid)
                history = json.loads(Path(files["history_path"]).read_text(encoding="utf-8"))
                self.assertEqual(history["radar_status"], "success")
                self.assertEqual(history["database_persistence_status"], "success")

    def test_concurrent_newer_latest_does_not_downgrade_workflow(self):
        latest = self.root / "latest_scheduled_radar_report.json"
        newer = '{"completed_at":"2099-01-01T01:02:03+08:00"}'
        latest.write_text(newer, encoding="utf-8")
        result = self.scheduled(QuoteFetcher([provider(response(row("600000"), row("600001")))]))
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["metadata"]["execution_report"]["latest_status"], "kept_newer")
        self.assertEqual(latest.read_text(encoding="utf-8"), newer)

    def test_broken_latest_preserves_radar_failure(self):
        (self.root / "latest_scheduled_radar_report.json").write_text("{", encoding="utf-8")
        result = self.scheduled(QuoteFetcher([provider(requests.Timeout())]))
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["metadata"]["execution_report"]["latest_status"], "blocked")
        self.assertEqual(result["errors"][-1]["stage"], "execution_report")

    def test_scheduled_recovery_and_report_retention(self):
        """Repeat one event across four runs on a single migrated database."""
        export = os.environ.get("TRENDRADAR_TEST_REPORT_EXPORT")
        if export:
            Path(export).mkdir(parents=True, exist_ok=False)
        scenarios = [
            ("normal", "success", 2, response(row("600000"), row("600001"))),
            ("incomplete", "partial", 1, response(row("600000"))),
            ("outage", "failed", 0, requests.Timeout("fixture-transport-detail")),
            ("recovered", "success", 2, response(row("600000"), row("600001"))),
        ]
        saved = {}
        for run_id, (label, status, count, reply) in enumerate(scenarios, 88):
            with patch("socket.socket.connect", side_effect=AssertionError("offline only")) as connect:
                result = self.scheduled(QuoteFetcher([provider(reply)]))
                connect.assert_not_called()
            history = self.check_result(result, status, count, run_id)
            self.assertEqual(history["quote_diagnostics"]["returned_count"], count)
            self.assertTrue(result["metadata"]["event_review"]["guard_denied"])
            files = result["metadata"]["execution_report"]
            self.assertEqual(files["latest_status"], "updated")
            saved[Path(files["history_path"])] = history
            if status == "failed":
                self.assertEqual(history["error"]["stage"], "radar_scan")
            if export:
                # Only export generated JSON from these offline fixtures.
                public = dict(history)
                for field in ("database_start", "persistence"):
                    public[field] = {k: v for k, v in history[field].items() if k != "db_path"}
                payload = json.dumps(public, ensure_ascii=False, indent=2, allow_nan=False)
                self.assertNotIn(str(self.root), payload)
                self.assertNotIn("fixture-transport-detail", payload)
                (Path(export) / f"{run_id}-{label}.json").write_text(payload, encoding="utf-8")
                print(f"Offline radar {run_id} {label} status={status} candidates={count}")
        self.assertEqual(len(saved), 4)
        for path, expected in saved.items():
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), expected)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(db.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone(), ("15",))
            self.assertEqual(db.execute("SELECT count(*) FROM market_events").fetchone(), (1,))
            self.assertEqual(db.execute("SELECT count(*) FROM radar_candidates WHERE run_id IN (3,12)").fetchone(), (2,))

    def test_manual_runner_uses_same_provider_and_persistence_contract(self):
        result = run_once(db_path=str(self.db), events=[self.event], push_limit=1,
                          quote_fetcher=QuoteFetcher([provider(response(row("600001")))]))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["run"]["run_type"], "manual")
        self.assertEqual(result["run"]["run_id"], 88)
        self.assertEqual(result["quote_diagnostics"]["requested_count"], 2)
        self.assertEqual([c["code"] for c in result["candidates"]], ["600001"])
        self.assertFalse((self.root / "latest_scheduled_radar_report.json").exists())
