from __future__ import annotations

import ast
import py_compile
import shutil
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path.cwd()
WORKFLOW = ROOT / "trendradar/market_data/workflow.py"
TESTS = ROOT / "tests/market_data/test_workflow.py"
targets = [WORKFLOW, TESTS]
backups = {}
changed = []

def fail(message):
    raise RuntimeError(message)

try:
    for path in targets:
        if not path.is_file():
            fail(f"Missing target: {path}")
        backups[path] = path.read_bytes()

    workflow = WORKFLOW.read_text(encoding="utf-8")
    tests = TESTS.read_text(encoding="utf-8")

    start_marker = "def _quote_diagnostics_snapshot(fetcher: object) -> dict:\n"
    end_marker = "\n\ndef run_market_workflow("
    if workflow.count(start_marker) != 1 or workflow.count(end_marker) != 1:
        fail("workflow.py snapshot function anchors are not unique")
    start = workflow.index(start_marker)
    end = workflow.index(end_marker, start)
    replacement = '''def _quote_diagnostics_snapshot(fetcher: object) -> dict:
    """Use the same strict, bounded diagnostics allowlist as the runner."""
    try:
        from .runner import _quote_diagnostics_snapshot as snapshot
    except Exception:
        return {"status": "unknown"}
    return snapshot(fetcher)
'''
    workflow = workflow[:start] + replacement + workflow[end:]

    old_outer = '''        _stage(
            report,
            "workflow",
            "failed",
            started_at=_now(),
            message="Market workflow terminated unexpectedly",
            error=exc,
        )
'''
    new_outer = '''        workflow_metrics = {}
        if quote_fetcher is not None:
            workflow_metrics["quote_diagnostics"] = _quote_diagnostics_snapshot(
                quote_fetcher
            )

        _stage(
            report,
            "workflow",
            "failed",
            started_at=_now(),
            message="Market workflow terminated unexpectedly",
            error=exc,
            metrics=workflow_metrics,
        )
'''
    if workflow.count(old_outer) != 1:
        fail("workflow.py outer exception stage anchor is not unique")
    workflow = workflow.replace(old_outer, new_outer, 1)

    test_anchor = '''    def test_quote_diagnostics_snapshot_excludes_error_messages(self):
        snapshot = _quote_diagnostics_snapshot(SimpleNamespace(
            last_diagnostics={
                "status": "failed", "requested_count": 3,
                "providers": [{"source": "eastmoney", "status": "failed",
                               "error_type": "Timeout", "error_message": "secret"}],
            }
        ))
        self.assertEqual(snapshot["status"], "failed")
        self.assertNotIn("secret", repr(snapshot))
'''
    additions = '''

    def test_quote_diagnostics_snapshot_uses_runner_status_allowlist(self):
        snapshot = _quote_diagnostics_snapshot(SimpleNamespace(
            last_diagnostics={
                "status": "failed",
                "providers": [{"source": "eastmoney", "status": "secret-state"}],
            }
        ))
        self.assertEqual(snapshot["status"], "failed")
        self.assertNotIn("secret-state", repr(snapshot))

    def test_outer_workflow_failure_records_quote_diagnostics(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = f"{temp_dir}/market.db"
            guard = Mock()
            guard.is_allowed.return_value = False
            app_context = Mock()
            app_context.get_ai_request_guard.return_value = guard
            with patch(
                "trendradar.market_data.workflow_context.AppContext",
                return_value=app_context,
            ):
                context = MarketWorkflowContext(
                    {"STORAGE": {"BACKEND": "local"}},
                    db_path=db_path,
                    run_id="workflow-diagnostics-failure",
                )

            storage = Mock()
            storage.load_securities.return_value = [
                Security(
                    code="600000",
                    name="浦发银行",
                    exchange="SH",
                    listing_status="active",
                )
            ]
            lifecycle = Mock()
            lifecycle.storage = storage
            lifecycle.start.return_value = {"status": "success"}
            lifecycle.finish.side_effect = RuntimeError("finish failed")

            fetcher = Mock()
            fetcher.last_diagnostics = {
                "status": "partial",
                "requested_count": 2,
                "returned_count": 1,
                "providers": [{
                    "source": "eastmoney",
                    "status": "partial",
                    "requested_count": 2,
                    "returned_count": 1,
                    "error_message": "must-not-leak",
                }],
            }

            with ExitStack() as stack:
                stack.enter_context(patch(
                    "trendradar.market_data.workflow.MarketDatabaseLifecycle",
                    return_value=lifecycle,
                ))
                stack.enter_context(patch(
                    "trendradar.market_data.workflow.EventReviewRepository",
                    return_value=Mock(list_runs=Mock(return_value=[])),
                ))
                stack.enter_context(patch(
                    "trendradar.market_data.workflow.RadarResultStore",
                ))
                stack.enter_context(patch(
                    "trendradar.market_data.workflow.CrossMarketRelationStore",
                ))
                stack.enter_context(patch(
                    "trendradar.market_data.workflow.MarketRadar",
                ) as radar_cls)
                radar_cls.return_value.scan_and_persist_with_run.return_value = (
                    ["candidate"], 1
                )
                report = run_market_workflow(
                    context=context,
                    us_fetcher=FakeFetcher(),
                    macro_fetcher=FakeFetcher(),
                    quote_fetcher=fetcher,
                )

            workflow_stage = next(
                stage for stage in report["stages"]
                if stage["name"] == "workflow"
            )
            diagnostics = workflow_stage["metrics"]["quote_diagnostics"]
            self.assertEqual(diagnostics["status"], "partial")
            self.assertEqual(diagnostics["returned_count"], 1)
            self.assertNotIn("must-not-leak", repr(diagnostics))
'''
    if tests.count(test_anchor) != 1:
        fail("test_workflow.py diagnostics test anchor is not unique")
    tests = tests.replace(test_anchor, test_anchor + additions, 1)

    for path, text_value in ((WORKFLOW, workflow), (TESTS, tests)):
        ast.parse(text_value, filename=str(path))
    WORKFLOW.write_text(workflow, encoding="utf-8", newline="\n")
    changed.append(WORKFLOW)
    TESTS.write_text(tests, encoding="utf-8", newline="\n")
    changed.append(TESTS)

    py_compile.compile(str(WORKFLOW), doraise=True)
    py_compile.compile(str(TESTS), doraise=True)
    print("Quote diagnostics V1.5 applied.")
    print("Modified files:")
    for path in changed:
        print(f"  {path.relative_to(ROOT)}")
    print("Backups:")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    for path in targets:
        backup = path.with_name(path.name + f".quote_diag_v15_{stamp}.bak")
        backup.write_bytes(backups[path])
        print(f"  {backup.relative_to(ROOT)}")
    print("No Git commands were run.")
except Exception as exc:
    for path in reversed(changed):
        path.write_bytes(backups[path])
    print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
    print("All modified targets were rolled back; no Git commands were run.", file=sys.stderr)
    raise
