from __future__ import annotations

import shutil
import sys
from datetime import datetime
from pathlib import Path


ROOT = Path.cwd()
RUNNER_PATH = ROOT / "trendradar" / "market_data" / "runner.py"
TEST_PATH = ROOT / "tests" / "market_data" / "test_runner.py"


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def replace_once(text: str, old: str, new: str, label: str) -> str:
    count = text.count(old)
    require(count == 1, f"{label}: expected one anchor, found {count}")
    return text.replace(old, new, 1)


def build_runner(original: str) -> str:
    require("_quote_diagnostics_snapshot" not in original,
            "Runner already contains quote diagnostics; refusing duplicate patch.")

    helper_anchor = "\n\n\ndef run_once("
    helper = '''

def _quote_diagnostics_snapshot(fetcher: object) -> dict:
    """Return bounded, allowlisted quote diagnostics without raw payloads."""
    raw = getattr(fetcher, "last_diagnostics", None)
    if not isinstance(raw, dict):
        return {"status": "unknown"}

    result = {}
    status = raw.get("status")
    if isinstance(status, str) and status in {
        "success", "partial", "failed", "not_run"
    }:
        result["status"] = status

    for key in (
        "requested_count", "returned_count", "provider_count",
        "failed_provider_count",
    ):
        value = raw.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            result[key] = min(value, 1000000)

    providers = raw.get("providers")
    if isinstance(providers, list):
        result["providers"] = []
        for item in providers[:20]:
            if not isinstance(item, dict):
                continue
            entry = {}
            source = item.get("source")
            if isinstance(source, str):
                entry["source"] = source[:80]
            for key in (
                "requested_count", "returned_count", "requested_batches",
                "successful_batches", "failed_batches",
                "invalid_security_code_count",
            ):
                value = item.get(key)
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                    entry[key] = min(value, 1000000)
            provider_status = item.get("status")
            if isinstance(provider_status, str) and provider_status in {
                "success", "failed"
            }:
                entry["status"] = provider_status
            error_type = item.get("error_type")
            if isinstance(error_type, str):
                entry["error_type"] = error_type[:80]
            batch_error_types = item.get("batch_error_types")
            entry["batch_error_types"] = [
                value[:80] for value in batch_error_types[:20]
                if isinstance(value, str)
            ] if isinstance(batch_error_types, list) else []
            result["providers"].append(entry)
    return result

'''
    original = replace_once(
        original, helper_anchor, helper_anchor.replace("\n\n\ndef run_once(", helper + "\n\ndef run_once("),
        "runner helper insertion",
    )

    return_anchor = '''        "candidates": persisted["candidates"],
    }
'''
    return_replacement = '''        "candidates": persisted["candidates"],
        "quote_diagnostics": _quote_diagnostics_snapshot(quote_fetcher),
    }
'''
    original = replace_once(
        original, return_anchor, return_replacement, "run_once return diagnostics"
    )

    write_failure_anchor = '''                "error_type": type(exc).__name__,
                "error": str(exc),
            }, ensure_ascii=False, indent=2))
'''
    write_failure_replacement = '''                "error_type": type(exc).__name__,
                "error": str(exc),
                "quote_diagnostics": _quote_diagnostics_snapshot(quote_fetcher),
            }, ensure_ascii=False, indent=2))
'''
    original = replace_once(
        original, write_failure_anchor, write_failure_replacement,
        "report-write failure diagnostics",
    )

    exception_anchor = '''        print(json.dumps({
            "status": "failed",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }, ensure_ascii=False, indent=2))
'''
    exception_replacement = '''        failure_report = {
            "status": "failed",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        if quote_fetcher is not None:
            failure_report["quote_diagnostics"] = _quote_diagnostics_snapshot(
                quote_fetcher
            )
        print(json.dumps(failure_report, ensure_ascii=False, indent=2))
'''
    original = replace_once(
        original, exception_anchor, exception_replacement,
        "outer exception diagnostics",
    )
    return original


def build_tests(original: str) -> str:
    require("RunnerQuoteDiagnosticsB1Tests" not in original,
            "B1 Runner tests already exist; refusing duplicate patch.")
    original = replace_once(
        original,
        "from datetime import datetime\n",
        "from datetime import datetime\n",
        "test imports",
    )
    test_anchor = '\nif __name__ == "__main__":\n'
    tests = '''

class RunnerQuoteDiagnosticsB1Tests(unittest.TestCase):
    @staticmethod
    def _diagnostics():
        return {
            "status": "partial",
            "requested_count": 4,
            "returned_count": 2,
            "provider_count": 2,
            "failed_provider_count": 1,
            "raw_quote": "must-not-leak",
            "providers": [{
                "source": "eastmoney",
                "status": "failed",
                "requested_count": 4,
                "returned_count": 0,
                "requested_batches": 1,
                "successful_batches": 0,
                "failed_batches": 1,
                "invalid_security_code_count": 0,
                "error_type": "Timeout",
                "error_message": "must-not-leak-either",
                "batch_error_types": ["Timeout"],
                "raw_payload": {"secret": "must-not-leak"},
            }],
        }

    def test_snapshot_is_allowlisted_bounded_and_handles_malformed_status(self):
        snapshot = runner._quote_diagnostics_snapshot(
            SimpleNamespace(last_diagnostics=self._diagnostics())
        )
        self.assertEqual(snapshot["status"], "partial")
        self.assertEqual(snapshot["requested_count"], 4)
        self.assertEqual(snapshot["providers"][0]["error_type"], "Timeout")
        self.assertNotIn("raw_quote", repr(snapshot))
        self.assertNotIn("raw_payload", repr(snapshot))
        self.assertNotIn("error_message", repr(snapshot))

        malformed = runner._quote_diagnostics_snapshot(
            SimpleNamespace(last_diagnostics={"status": [], "providers": [
                {"status": {}, "batch_error_types": ["ok", object()]}
            ]})
        )
        self.assertNotIn("status", malformed)
        self.assertEqual(malformed["providers"][0]["batch_error_types"], ["ok"])

    def test_run_once_returns_quote_diagnostics(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "market.db")
            storage = MagicMock()
            storage.db_path = db_path
            storage.load_securities.return_value = []
            quote_fetcher = SimpleNamespace(last_diagnostics=self._diagnostics())
            persisted = {
                "run": {"status": "success"},
                "candidates": [],
            }

            with (
                patch("trendradar.market_data.runner.RadarResultStore") as result_store,
                patch("trendradar.market_data.runner.CrossMarketRelationStore"),
                patch("trendradar.market_data.runner.MarketRadar") as radar,
            ):
                result_store.return_value.get_run.return_value = persisted
                radar.return_value.scan_and_persist_with_run.return_value = ([], 7)
                report = runner.run_once(
                    db_path=db_path,
                    events=[],
                    quote_fetcher=quote_fetcher,
                    storage=storage,
                )

            self.assertEqual(report["quote_diagnostics"]["status"], "partial")
            self.assertEqual(report["quote_diagnostics"]["returned_count"], 2)

    def test_main_persists_quote_diagnostics_in_normal_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "market.db")
            report_path = str(Path(tmp) / "report.json")
            diagnostics = self._diagnostics()
            scan_report = {
                "status": "success",
                "run": {"run_id": 1, "candidate_count": 0},
                "event_count": 0,
                "security_count": 0,
                "quote_diagnostics": runner._quote_diagnostics_snapshot(
                    SimpleNamespace(last_diagnostics=diagnostics)
                ),
            }

            with (
                patch(
                    "trendradar.market_data.runner._refresh_universe_if_due",
                    return_value={},
                ),
                patch(
                    "trendradar.market_data.runner._collect_events",
                    return_value=[],
                ),
                patch("trendradar.market_data.runner.QuoteFetcher") as fetcher_cls,
                patch(
                    "trendradar.market_data.runner.run_once",
                    return_value=scan_report,
                ),
            ):
                fetcher_cls.return_value.last_diagnostics = diagnostics
                result = runner.main([
                    "--db", db_path, "--report", report_path,
                ])

            self.assertEqual(result, 0)
            saved = json.loads(Path(report_path).read_text(encoding="utf-8"))
            self.assertEqual(saved["quote_diagnostics"]["status"], "partial")
            self.assertNotIn("raw_quote", repr(saved["quote_diagnostics"]))

    def test_main_failure_output_includes_quote_diagnostics(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "market.db")
            diagnostics = self._diagnostics()

            with (
                patch(
                    "trendradar.market_data.runner._refresh_universe_if_due",
                    return_value={},
                ),
                patch(
                    "trendradar.market_data.runner._collect_events",
                    return_value=[],
                ),
                patch("trendradar.market_data.runner.QuoteFetcher") as fetcher_cls,
                patch(
                    "trendradar.market_data.runner.run_once",
                    side_effect=RuntimeError("forced scan failure"),
                ),
                patch("builtins.print") as print_mock,
            ):
                fetcher_cls.return_value.last_diagnostics = diagnostics
                result = runner.main(["--db", db_path])

            self.assertEqual(result, 1)
            payloads = [
                json.loads(call.args[0])
                for call in print_mock.call_args_list
                if call.args and isinstance(call.args[0], str)
                and call.args[0].lstrip().startswith("{")
            ]
            failure = payloads[-1]
            self.assertEqual(failure["error_type"], "RuntimeError")
            self.assertEqual(failure["quote_diagnostics"]["status"], "partial")
            self.assertNotIn("raw_quote", repr(failure["quote_diagnostics"]))

    def test_report_write_failure_output_includes_quote_diagnostics(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "market.db")
            report_path = str(Path(tmp) / "report.json")
            diagnostics = self._diagnostics()
            scan_report = {
                "status": "success",
                "run": {"run_id": 1, "candidate_count": 0},
                "event_count": 0,
                "security_count": 0,
                "quote_diagnostics": runner._quote_diagnostics_snapshot(
                    SimpleNamespace(last_diagnostics=diagnostics)
                ),
            }

            with (
                patch(
                    "trendradar.market_data.runner._refresh_universe_if_due",
                    return_value={},
                ),
                patch(
                    "trendradar.market_data.runner._collect_events",
                    return_value=[],
                ),
                patch("trendradar.market_data.runner.QuoteFetcher") as fetcher_cls,
                patch(
                    "trendradar.market_data.runner.run_once",
                    return_value=scan_report,
                ),
                patch.object(Path, "write_text", side_effect=OSError("write failed")),
                patch("builtins.print") as print_mock,
            ):
                fetcher_cls.return_value.last_diagnostics = diagnostics
                result = runner.main([
                    "--db", db_path, "--report", report_path,
                ])

            self.assertEqual(result, 1)
            payloads = [
                json.loads(call.args[0])
                for call in print_mock.call_args_list
                if call.args and isinstance(call.args[0], str)
                and call.args[0].lstrip().startswith("{")
            ]
            partial = payloads[-1]
            self.assertEqual(partial["status"], "partial")
            self.assertEqual(partial["quote_diagnostics"]["status"], "partial")
            self.assertNotIn("raw_quote", repr(partial["quote_diagnostics"]))

            lock_path = Path(db_path).with_name(
                f"{Path(db_path).name}.workflow.lock"
            )
            self.assertFalse(lock_path.exists())

'''
    original = replace_once(original, test_anchor, tests + test_anchor,
                            "B1 test class insertion")
    return original


def main() -> int:
    require(ROOT.name == "TrendRadar_quote-diagnostics-release",
            "Run this script from the TrendRadar_quote-diagnostics-release root.")
    require(RUNNER_PATH.is_file(), f"Missing target: {RUNNER_PATH}")
    require(TEST_PATH.is_file(), f"Missing target: {TEST_PATH}")

    runner_original = RUNNER_PATH.read_text(encoding="utf-8")
    tests_original = TEST_PATH.read_text(encoding="utf-8")
    runner_updated = build_runner(runner_original)
    tests_updated = build_tests(tests_original)

    # All anchors and transformations are validated before either target is written.
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backups = {
        RUNNER_PATH: RUNNER_PATH.with_name(
            RUNNER_PATH.name + f".b1_{timestamp}.bak"
        ),
        TEST_PATH: TEST_PATH.with_name(
            TEST_PATH.name + f".b1_{timestamp}.bak"
        ),
    }
    for path, backup in backups.items():
        require(not backup.exists(), f"Backup already exists: {backup}")

    written = []
    try:
        for path, backup in backups.items():
            shutil.copy2(path, backup)
        RUNNER_PATH.write_text(runner_updated, encoding="utf-8", newline="")
        written.append(RUNNER_PATH)
        TEST_PATH.write_text(tests_updated, encoding="utf-8", newline="")
        written.append(TEST_PATH)
        require(
            "_quote_diagnostics_snapshot" in RUNNER_PATH.read_text(encoding="utf-8"),
            "Post-write verification failed for runner.py",
        )
        require(
            "RunnerQuoteDiagnosticsB1Tests" in TEST_PATH.read_text(encoding="utf-8"),
            "Post-write verification failed for test_runner.py",
        )
    except Exception:
        for path in reversed(written):
            backup = backups[path]
            shutil.copy2(backup, path)
        raise

    print("B1 patch applied successfully.")
    print("Modified files:")
    print(f"  {RUNNER_PATH.relative_to(ROOT)}")
    print(f"  {TEST_PATH.relative_to(ROOT)}")
    print("Backups:")
    for backup in backups.values():
        print(f"  {backup.relative_to(ROOT)}")
    print("No Git commands were executed.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)
