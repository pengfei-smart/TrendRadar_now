"""Apply QuoteFetcher diagnostic propagation V1.4.

Only modifies the explicitly authorized MarketRadar files. Creates backups,
preflights every anchor before writing, and restores all targets on failure.
No Git commands are executed.
"""
from __future__ import annotations

import ast
import datetime as _dt
import py_compile
import shutil
from pathlib import Path

ROOT = Path.cwd()
TARGETS = [
    Path("trendradar/market_data/runner.py"),
    Path("trendradar/market_data/market_radar_integration.py"),
    Path("trendradar/market_data/market_radar_execution_report.py"),
    Path("tests/market_data/test_market_radar_integration.py"),
    Path("tests/market_data/test_market_radar_execution_report.py"),
]

def read(path: Path) -> str:
    return (ROOT / path).read_text(encoding="utf-8")

def replace_once(text: str, old: str, new: str, label: str) -> str:
    count = text.count(old)
    if count != 1:
        raise RuntimeError(f"{label}: expected exactly one anchor, found {count}")
    return text.replace(old, new, 1)

def main() -> int:
    if not all((ROOT / p).is_file() for p in TARGETS):
        missing = [str(p) for p in TARGETS if not (ROOT / p).is_file()]
        raise SystemExit("Missing authorized files: " + ", ".join(missing))

    original = {p: read(p) for p in TARGETS}
    if "QUOTE_DIAGNOSTICS_V14" in original[TARGETS[0]]:
        print("Quote diagnostics V1.4 already applied.")
        return 0

    changed = dict(original)

    # Runner: retain a safe diagnostics snapshot in CLI failure output before
    # finally closes the owned QuoteFetcher.
    p = Path("trendradar/market_data/runner.py")
    changed[p] = replace_once(
        changed[p],
        '''    except Exception as exc:
        print(json.dumps({
            "status": "failed",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }, ensure_ascii=False, indent=2))

        return 1
''',
        '''    except Exception as exc:
        failure_report = {
            "status": "failed",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        if quote_fetcher is not None:
            failure_report["quote_diagnostics"] = _quote_diagnostics_snapshot(
                quote_fetcher
            )
        print(json.dumps(
            failure_report, ensure_ascii=False, indent=2
        ))

        return 1
''',
        "runner main exception",
    )
    # Explicit marker is inserted only after successful preflight.
    changed[p] = changed[p].replace(
        'def main(argv: list[str] | None = None) -> int:\n',
        'def main(argv: list[str] | None = None) -> int:\n    # QUOTE_DIAGNOSTICS_V14\n',
        1,
    )

    # Execution report: optional external diagnostics support for exceptions
    # occurring before run_once can return a scan result.
    p = Path("trendradar/market_data/market_radar_execution_report.py")
    changed[p] = replace_once(
        changed[p],
        '''    started_at: str,
    error: Exception | None = None,
) -> dict[str, Any]:
''',
        '''    started_at: str,
    error: Exception | None = None,
    quote_diagnostics: object | None = None,
) -> dict[str, Any]:
''',
        "report builder signature",
    )
    changed[p] = replace_once(
        changed[p],
        '''        "quote_diagnostics": _quote_diagnostics_summary(
            (result.get("scan") or {}).get("quote_diagnostics")
            if isinstance(result.get("scan"), Mapping) else result.get("quote_diagnostics")
        ),
''',
        '''        "quote_diagnostics": _quote_diagnostics_summary(
            (
                (result.get("scan") or {}).get("quote_diagnostics")
                if isinstance(result.get("scan"), Mapping)
                else result.get("quote_diagnostics")
            ) or quote_diagnostics
        ),
''',
        "report diagnostics field",
    )
    changed[p] = replace_once(
        changed[p],
        '''    started_at: str,
    error: Exception | None = None,
) -> dict[str, str]:
''',
        '''    started_at: str,
    error: Exception | None = None,
    quote_diagnostics: object | None = None,
) -> dict[str, str]:
''',
        "report writer signature",
    )
    changed[p] = replace_once(
        changed[p],
        '''        started_at=started_at,
        error=error,
    )
''',
        '''        started_at=started_at,
        error=error,
        quote_diagnostics=quote_diagnostics,
    )
''',
        "report writer forwarding",
    )

    # Integration: take a bounded snapshot while the fetcher is still alive.
    p = Path("trendradar/market_data/market_radar_integration.py")
    changed[p] = replace_once(
        changed[p],
        '''    quote_fetcher = None

    try:
''',
        '''    quote_fetcher = None
    quote_diagnostics = None

    def diagnostics_snapshot(fetcher):
        if fetcher is None:
            return None
        try:
            from .runner import _quote_diagnostics_snapshot
            return _quote_diagnostics_snapshot(fetcher)
        except Exception:
            return {"status": "unknown"}

    try:
''',
        "integration diagnostics helper",
    )
    changed[p] = replace_once(
        changed[p],
        '''            scan_result = run_once_func(
                db_path=str(context.db_path),
                events=events,
                quote_fetcher=quote_fetcher,
                run_type="scheduled",
                max_candidates=100,
                push_limit=10,
                storage=storage,
            )

            _close_resource_safely(quote_fetcher)
''',
        '''            scan_result = run_once_func(
                db_path=str(context.db_path),
                events=events,
                quote_fetcher=quote_fetcher,
                run_type="scheduled",
                max_candidates=100,
                push_limit=10,
                storage=storage,
            )
            quote_diagnostics = diagnostics_snapshot(quote_fetcher)
            if isinstance(scan_result, dict) and quote_diagnostics is not None:
                scan_result.setdefault("quote_diagnostics", quote_diagnostics)

            _close_resource_safely(quote_fetcher)
''',
        "integration successful scan snapshot",
    )
    changed[p] = replace_once(
        changed[p],
        '''    except Exception:
        if quote_fetcher is not None:
            _close_resource_safely(quote_fetcher)
        if started and not finish_attempted:
''',
        '''    except Exception as exc:
        if quote_fetcher is not None:
            quote_diagnostics = diagnostics_snapshot(quote_fetcher)
        if quote_diagnostics is not None:
            try:
                setattr(exc, "_market_radar_quote_diagnostics", quote_diagnostics)
            except Exception:
                pass
        if quote_fetcher is not None:
            _close_resource_safely(quote_fetcher)
        if started and not finish_attempted:
''',
        "integration exception snapshot",
    )
    changed[p] = replace_once(
        changed[p],
        '''                started_at=started_at,
                error=exc,
            )
''',
        '''                started_at=started_at,
                error=exc,
                quote_diagnostics=getattr(
                    exc, "_market_radar_quote_diagnostics", None
                ),
            )
''',
        "integration exception report forwarding",
    )

    # Integration tests: success result and original exception both retain
    # sanitized diagnostics; report writer is mocked in the exception case.
    p = Path("tests/market_data/test_market_radar_integration.py")
    changed[p] = replace_once(
        changed[p],
        '''import unittest
from types import SimpleNamespace
''',
        '''import unittest
from types import SimpleNamespace
from unittest.mock import patch
''',
        "integration test imports",
    )
    changed[p] += '''

class QuoteDiagnosticsIntegrationTests(unittest.TestCase):
    class Context:
        db_path = "fake.db"
        remote_database_backend = None
        storage_backend_mode = "local"
        run_id = "diagnostics-test"

        def __init__(self, config):
            pass

        def validate_storage_backend(self):
            pass

    class Lifecycle:
        storage = object()

        def start(self):
            return {"status": "success"}

        def finish(self):
            return {"status": "success"}

        def abort(self):
            pass

    class Scheduler:
        def already_executed(self, *args):
            return False

        def record_execution(self, *args):
            pass

    class Quote:
        last_diagnostics = {
            "status": "partial",
            "requested_count": 2,
            "returned_count": 1,
            "provider_count": 1,
            "providers": [],
        }

        def close(self):
            pass

    def _run(self, run_once_func):
        return run_market_radar_for_schedule(
            config={},
            scheduler=self.Scheduler(),
            schedule=SimpleNamespace(
                collect=True, analyze=True,
                once_analyze=False, period_key=None,
            ),
            date_str="2026-12-11",
            context_factory=self.Context,
            lifecycle_factory=lambda *a, **k: self.Lifecycle(),
            quote_fetcher_factory=self.Quote,
            refresh_func=lambda storage: {},
            collect_func=lambda **kwargs: ([], {}),
            run_once_func=run_once_func,
        )

    def test_success_injects_quote_diagnostics_before_fetcher_close(self):
        result = self._run(lambda **kwargs: {"status": "success"})
        self.assertEqual(
            result["scan"]["quote_diagnostics"]["status"], "partial"
        )
        self.assertEqual(
            result["scan"]["quote_diagnostics"]["requested_count"], 2
        )

    def test_exception_forwards_quote_diagnostics_and_reraises_same_error(self):
        failure = RuntimeError("scan failed")
        with patch(
            "trendradar.market_data.market_radar_execution_report."
            "write_market_radar_execution_report"
        ) as writer:
            with self.assertRaises(RuntimeError) as caught:
                self._run(lambda **kwargs: (_ for _ in ()).throw(failure))
        self.assertIs(caught.exception, failure)
        self.assertEqual(
            writer.call_args.kwargs["quote_diagnostics"]["status"],
            "partial",
        )
'''

    # Report test: explicit diagnostics are accepted for exception reports.
    p = Path("tests/market_data/test_market_radar_execution_report.py")
    changed[p] += '''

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
'''

    # Validate the exact changed files and compile before any writes.
    for path, source in changed.items():
        ast.parse(source, filename=str(path))
    py_targets = [
        p for p in changed
        if p.suffix == ".py"
    ]
    stamp = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    backups = {}
    try:
        for path in TARGETS:
            target = ROOT / path
            backup = target.with_name(
                target.name + f".quote_diag_v14_{stamp}.bak"
            )
            shutil.copy2(target, backup)
            backups[path] = backup
        for path, source in changed.items():
            (ROOT / path).write_text(source, encoding="utf-8", newline="")
        for path in py_targets:
            py_compile.compile(str(ROOT / path), doraise=True)
    except Exception:
        for path, backup in backups.items():
            shutil.copy2(backup, ROOT / path)
        raise

    print("Quote diagnostics V1.4 applied.")
    print("Modified files:")
    for path in TARGETS:
        print("  " + str(path))
    print("Backups:")
    for backup in backups.values():
        print("  " + str(backup.relative_to(ROOT)))
    print("No Git commands were run.")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
