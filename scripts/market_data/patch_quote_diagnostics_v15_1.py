from __future__ import annotations

import ast
import py_compile
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path.cwd()
WORKFLOW = ROOT / "trendradar/market_data/workflow.py"
TESTS = ROOT / "tests/market_data/test_workflow.py"
targets = [WORKFLOW, TESTS]
originals = {}
changed = []

def require(condition, message):
    if not condition:
        raise RuntimeError(message)

try:
    for path in targets:
        require(path.is_file(), f"Missing target: {path}")
        originals[path] = path.read_bytes()

    workflow = WORKFLOW.read_text(encoding="utf-8")
    tests = TESTS.read_text(encoding="utf-8")

    start_marker = "def _quote_diagnostics_snapshot(fetcher: object) -> dict:\n"
    end_marker = "\n\ndef run_market_workflow("
    require(workflow.count(start_marker) == 1, "Snapshot start anchor is not unique")
    require(workflow.count(end_marker) == 1, "Snapshot end anchor is not unique")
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
    require(workflow.count(old_outer) == 1, "Outer exception stage anchor is not unique")
    workflow = workflow.replace(old_outer, new_outer, 1)

    market_test_anchor = '''    def test_database_start_failure_marks_workflow_failed(self):
'''
    market_test_addition = '''    def test_outer_workflow_failure_records_quote_diagnostics(self):
        self.lifecycle.finish.side_effect = RuntimeError("finish failed")
        fetcher = Mock()
        fetcher.last_diagnostics = {
            "status": "partial",
            "requested_count": 2,
            "returned_count": 1,
            "providers": [{
                "source": "eastmoney",
                "status": "success",
                "requested_count": 2,
                "returned_count": 1,
                "error_message": "must-not-leak",
            }],
        }

        report, _ = self.run_workflow(quote_fetcher=fetcher)
        workflow_stage = next(
            stage for stage in report["stages"]
            if stage["name"] == "workflow"
        )
        diagnostics = workflow_stage["metrics"]["quote_diagnostics"]
        self.assertEqual(diagnostics["status"], "partial")
        self.assertEqual(diagnostics["returned_count"], 1)
        self.assertNotIn("must-not-leak", repr(diagnostics))

'''
    require(tests.count(market_test_anchor) == 1, "MarketWorkflowTests insertion anchor is not unique")
    tests = tests.replace(market_test_anchor, market_test_addition + market_test_anchor, 1)

    snapshot_test_anchor = '''        self.assertEqual(snapshot["status"], "failed")
        self.assertNotIn("secret", repr(snapshot))
'''
    snapshot_test_addition = '''

    def test_quote_diagnostics_snapshot_rejects_unknown_provider_status(self):
        snapshot = _quote_diagnostics_snapshot(SimpleNamespace(
            last_diagnostics={
                "status": "failed",
                "providers": [{
                    "source": "eastmoney",
                    "status": "secret-state",
                }],
            }
        ))
        self.assertEqual(snapshot["status"], "failed")
        self.assertNotIn("secret-state", repr(snapshot))
'''
    require(tests.count(snapshot_test_anchor) == 1, "Diagnostics test insertion anchor is not unique")
    tests = tests.replace(snapshot_test_anchor, snapshot_test_anchor + snapshot_test_addition, 1)

    for path, content in ((WORKFLOW, workflow), (TESTS, tests)):
        ast.parse(content, filename=str(path))

    WORKFLOW.write_text(workflow, encoding="utf-8", newline="\n")
    changed.append(WORKFLOW)
    TESTS.write_text(tests, encoding="utf-8", newline="\n")
    changed.append(TESTS)

    py_compile.compile(str(WORKFLOW), doraise=True)
    py_compile.compile(str(TESTS), doraise=True)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_paths = []
    for path in targets:
        backup = path.with_name(path.name + f".quote_diag_v15_{stamp}.bak")
        backup.write_bytes(originals[path])
        backup_paths.append(backup)

    print("Quote diagnostics V1.5 applied.")
    print("Modified files:")
    for path in changed:
        print(f"  {path.relative_to(ROOT)}")
    print("Backups:")
    for path in backup_paths:
        print(f"  {path.relative_to(ROOT)}")
    print("No Git commands were run.")
except Exception as exc:
    for path in reversed(changed):
        path.write_bytes(originals[path])
    print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
    print("All modified targets were rolled back; no Git commands were run.", file=sys.stderr)
    raise
