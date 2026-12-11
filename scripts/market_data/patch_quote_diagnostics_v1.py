from __future__ import annotations

import ast
import datetime as dt
import pathlib
import shutil
import sys

ROOT = pathlib.Path.cwd()
TARGETS = [
    "trendradar/market_data/quote_fetcher.py",
    "trendradar/market_data/runner.py",
    "trendradar/market_data/market_radar_execution_report.py",
    "trendradar/market_data/workflow.py",
    "tests/market_data/test_quote_fetcher.py",
    "tests/market_data/test_runner.py",
    "tests/market_data/test_market_radar_execution_report.py",
    "tests/market_data/test_workflow.py",
]

def read(rel):
    p = ROOT / rel
    if not p.is_file():
        raise RuntimeError(f"missing target: {rel}")
    return p.read_text(encoding="utf-8")

def write(rel, text):
    p = ROOT / rel
    p.write_text(text, encoding="utf-8", newline="")

def class_method_span(source, class_name, method_name):
    tree = ast.parse(source)
    cls = next((n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name), None)
    if cls is None:
        raise RuntimeError(f"class not found: {class_name}")
    fn = next((n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == method_name), None)
    if fn is None:
        raise RuntimeError(f"method not found: {class_name}.{method_name}")
    lines = source.splitlines(keepends=True)
    start = sum(len(x) for x in lines[:fn.lineno - 1])
    end_line = fn.end_lineno
    end = sum(len(x) for x in lines[:end_line])
    return start, end

def replace_method(source, class_name, method_name, replacement):
    start, end = class_method_span(source, class_name, method_name)
    return source[:start] + replacement.rstrip() + "\n\n" + source[end:].lstrip("\n")

def add_test_class(source, marker, class_text):
    if marker in source:
        raise RuntimeError(f"test marker already exists: {marker}")
    return source.rstrip() + "\n\n\n" + class_text.strip() + "\n"

def main():
    originals = {rel: read(rel) for rel in TARGETS}
    # Preflight: parse every Python target before making any backup or change.
    for rel, content in originals.items():
        ast.parse(content, filename=rel)

    q = originals[TARGETS[0]]
    if "last_diagnostics" in q:
        raise RuntimeError("QuoteFetcher diagnostics appear to be already installed")
    fetch_method = r'''    def fetch(self, securities: Sequence[Security]) -> tuple[list[QuoteSnapshot], str]:
        self.last_diagnostics = {
            "status": "not_run",
            "requested_count": 0,
            "returned_count": 0,
            "provider_count": len(self.providers),
            "providers": [],
        }
        if not securities:
            self.last_diagnostics["status"] = "not_run"
            return [], "empty_candidate_set"

        requested_by_code: dict[str, Security] = {}
        for security in securities:
            code = normalize_security_code(security.code)
            requested_by_code.setdefault(code, security)

        collected: dict[str, QuoteSnapshot] = {}
        successful_sources: list[str] = []
        errors: list[str] = []
        provider_diagnostics: list[dict] = []
        self.last_diagnostics.update({
            "status": "failed",
            "requested_count": len(requested_by_code),
        })

        try:
            for provider in self.providers:
                missing_codes = set(requested_by_code) - set(collected)
                if not missing_codes:
                    break
                missing_securities = [requested_by_code[code] for code in sorted(missing_codes)]
                provider_record = {
                    "source": str(getattr(provider, "source_name", "unknown"))[:80],
                    "requested_count": len(missing_securities),
                    "returned_count": 0,
                    "status": "failed",
                    "error_type": None,
                    "requested_batches": 0,
                    "successful_batches": 0,
                    "failed_batches": 0,
                    "invalid_security_code_count": 0,
                }
                try:
                    quotes = list(provider.fetch_quotes(missing_securities))
                    if not quotes:
                        raise QuoteSourceError("行情源返回零条候选报价")

                    source_quotes: dict[str, QuoteSnapshot] = {}
                    for quote in quotes:
                        if not isinstance(quote, QuoteSnapshot):
                            raise QuoteSourceError("行情源返回了非QuoteSnapshot记录")
                        try:
                            code = normalize_security_code(quote.code)
                        except ValueError as exc:
                            raise QuoteSourceError("行情源返回非法证券代码") from exc
                        if code not in missing_codes:
                            raise QuoteSourceError("行情源返回非本次请求候选证券")
                        if code in source_quotes:
                            raise QuoteSourceError("行情源返回重复证券代码")
                        if not _is_finite_number(quote.price) or float(quote.price) <= 0:
                            raise QuoteSourceError("行情价格缺失或无效")
                        if quote.change_pct is not None and not _is_finite_number(quote.change_pct):
                            raise QuoteSourceError("行情涨跌幅无效")
                        for field in ("turnover", "volume_ratio"):
                            value = getattr(quote, field)
                            if value is not None and (
                                not _is_finite_number(value) or float(value) < 0
                            ):
                                raise QuoteSourceError(f"行情{field}无效")
                        source_quotes[code] = quote if quote.code == code else replace(quote, code=code)

                    collected.update(source_quotes)
                    provider_record["returned_count"] = len(source_quotes)
                    provider_record["status"] = "success"
                    successful_sources.append(provider_record["source"])
                except (QuoteSourceError, requests.RequestException) as exc:
                    errors.append(provider_record["source"])
                    provider_record["error_type"] = type(exc).__name__
                finally:
                    raw_diag = getattr(provider, "last_batch_diagnostics", None)
                    if isinstance(raw_diag, dict):
                        for key in (
                            "requested_batches", "successful_batches",
                            "failed_batches", "invalid_security_code_count",
                        ):
                            value = raw_diag.get(key)
                            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                                provider_record[key] = min(value, 1000000)
                        failed = raw_diag.get("failed_batch_errors")
                        if isinstance(failed, list):
                            provider_record["batch_error_types"] = [
                                str(item.get("error_type", "Unknown"))[:80]
                                for item in failed[:20]
                                if isinstance(item, dict)
                            ]
                    provider_diagnostics.append(provider_record)
                    self.last_diagnostics["providers"] = provider_diagnostics[:20]

            if not collected:
                self.last_diagnostics.update({
                    "status": "failed",
                    "returned_count": 0,
                })
                raise QuoteSourceError("所有行情源均失败")

            source_label = "+".join(successful_sources) or "unknown_source"
            if len(collected) < len(requested_by_code):
                source_label += f":partial_{len(collected)}_of_{len(requested_by_code)}"
                if errors:
                    source_label += ":fallback_errors"

            self.last_diagnostics.update({
                "status": "partial" if (
                    len(collected) < len(requested_by_code)
                    or any(p["failed_batches"] for p in provider_diagnostics)
                    or errors
                ) else "success",
                "returned_count": len(collected),
                "providers": provider_diagnostics[:20],
                "failed_provider_count": sum(1 for p in provider_diagnostics if p["status"] == "failed"),
            })
            return list(collected.values()), source_label
        except Exception:
            if self.last_diagnostics.get("status") != "failed":
                self.last_diagnostics["status"] = "failed"
            self.last_diagnostics["returned_count"] = len(collected)
            self.last_diagnostics["providers"] = provider_diagnostics[:20]
            raise
'''
    q = replace_method(q, "QuoteFetcher", "fetch", fetch_method)
    q = q.replace(
        "        self._closed = False\n",
        "        self._closed = False\n        self.last_diagnostics = {\n            \"status\": \"not_run\", \"requested_count\": 0,\n            \"returned_count\": 0, \"provider_count\": len(self.providers),\n            \"providers\": [],\n        }\n",
        1,
    )
    ast.parse(q)

    runner = originals[TARGETS[1]]
    old_return = '''        "candidates": persisted["candidates"],
    }'''
    new_return = '''        "candidates": persisted["candidates"],
        "quote_diagnostics": _quote_diagnostics_snapshot(quote_fetcher),
    }'''
    if old_return not in runner:
        raise RuntimeError("runner return mapping anchor not found")
    helper = '''

def _quote_diagnostics_snapshot(fetcher: object) -> dict:
    """Return only bounded, non-sensitive quote collection diagnostics."""
    raw = getattr(fetcher, "last_diagnostics", None)
    if not isinstance(raw, dict):
        return {"status": "unknown"}
    allowed = ("status", "requested_count", "returned_count",
               "provider_count", "failed_provider_count")
    result = {}
    for key in allowed:
        value = raw.get(key)
        if key == "status":
            if value in {"success", "partial", "failed", "not_run"}:
                result[key] = value
        elif isinstance(value, int) and not isinstance(value, bool) and value >= 0:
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
            for key in ("requested_count", "returned_count", "requested_batches",
                        "successful_batches", "failed_batches",
                        "invalid_security_code_count"):
                value = item.get(key)
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                    entry[key] = min(value, 1000000)
            status = item.get("status")
            if status in {"success", "failed"}:
                entry["status"] = status
            error_type = item.get("error_type")
            if isinstance(error_type, str):
                entry["error_type"] = error_type[:80]
            entry["batch_error_types"] = [
                x[:80] for x in item.get("batch_error_types", [])[:20]
                if isinstance(x, str)
            ] if isinstance(item.get("batch_error_types"), list) else []
            result["providers"].append(entry)
    return result
'''
    if "def _quote_diagnostics_snapshot" in runner:
        raise RuntimeError("runner diagnostic helper already exists")
    runner = runner.replace("def run_once(\n", helper + "\n\ndef run_once(\n", 1)
    runner = runner.replace(old_return, new_return, 1)
    ast.parse(runner)

    report = originals[TARGETS[2]]
    helper = '''

def _quote_diagnostics_summary(value: object) -> dict[str, Any] | None:
    """Strict allowlist for quote diagnostics; never serialize raw provider data."""
    if not isinstance(value, Mapping):
        return None
    result: dict[str, Any] = {}
    status = value.get("status")
    if status in {"success", "partial", "failed", "not_run", "unknown"}:
        result["status"] = status
    for key in ("requested_count", "returned_count", "provider_count",
                "failed_provider_count"):
        number = value.get(key)
        if isinstance(number, int) and not isinstance(number, bool) and number >= 0:
            result[key] = min(number, 1000000)
    providers = value.get("providers")
    if isinstance(providers, list):
        safe_providers = []
        for item in providers[:20]:
            if not isinstance(item, Mapping):
                continue
            entry: dict[str, Any] = {}
            source = item.get("source")
            if isinstance(source, str):
                entry["source"] = _safe_report_text(source, max_length=80)
            for key in ("requested_count", "returned_count", "requested_batches",
                        "successful_batches", "failed_batches",
                        "invalid_security_code_count"):
                number = item.get(key)
                if isinstance(number, int) and not isinstance(number, bool) and number >= 0:
                    entry[key] = min(number, 1000000)
            state = item.get("status")
            if state in {"success", "failed"}:
                entry["status"] = state
            error_type = item.get("error_type")
            if isinstance(error_type, str):
                entry["error_type"] = _safe_report_text(error_type, max_length=80)
            batch_types = item.get("batch_error_types")
            if isinstance(batch_types, list):
                entry["batch_error_types"] = [
                    _safe_report_text(x, max_length=80)
                    for x in batch_types[:20] if isinstance(x, str)
                ]
            safe_providers.append(entry)
        result["providers"] = safe_providers
    return result or None
'''
    if "def _quote_diagnostics_summary" in report:
        raise RuntimeError("report diagnostic helper already exists")
    report = report.replace("def _nested_component_health(", helper + "\n\ndef _nested_component_health(", 1)
    report_anchor = '        "radar_scan": _scan_summary(result.get("scan")),\n'
    if report_anchor not in report:
        raise RuntimeError("report payload anchor not found")
    report = report.replace(
        report_anchor,
        report_anchor + '        "quote_diagnostics": _quote_diagnostics_summary(\n            (result.get("scan") or {}).get("quote_diagnostics")\n            if isinstance(result.get("scan"), Mapping) else result.get("quote_diagnostics")\n        ),\n',
        1,
    )
    ast.parse(report)

    workflow = originals[TARGETS[3]]
    # Add a local bounded snapshot helper without importing runner internals.
    if "def _quote_diagnostics_snapshot" not in workflow:
        insert_at = workflow.find("def run_market_workflow(")
        if insert_at < 0:
            raise RuntimeError("workflow entrypoint anchor not found")
        workflow_helper = '''def _quote_diagnostics_snapshot(fetcher: object) -> dict:
    raw = getattr(fetcher, "last_diagnostics", None)
    if not isinstance(raw, dict):
        return {"status": "unknown"}
    result = {}
    for key in ("status", "requested_count", "returned_count",
                "provider_count", "failed_provider_count"):
        value = raw.get(key)
        if key == "status":
            if value in {"success", "partial", "failed", "not_run"}:
                result[key] = value
        elif isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            result[key] = min(value, 1000000)
    providers = raw.get("providers")
    if isinstance(providers, list):
        result["providers"] = []
        for item in providers[:20]:
            if not isinstance(item, dict):
                continue
            entry = {}
            for key in ("source", "status", "error_type"):
                value = item.get(key)
                if isinstance(value, str):
                    entry[key] = value[:80]
            for key in ("requested_count", "returned_count", "requested_batches",
                        "successful_batches", "failed_batches",
                        "invalid_security_code_count"):
                value = item.get(key)
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                    entry[key] = min(value, 1000000)
            result["providers"].append(entry)
    return result


'''
        workflow = workflow[:insert_at] + workflow_helper + workflow[insert_at:]
    workflow = workflow.replace(
        '            metrics = {\n                "selected_count": len(selected),\n            }\n',
        '            metrics = {\n                "selected_count": len(selected),\n                "quote_diagnostics": _quote_diagnostics_snapshot(quote_fetcher),\n            }\n',
        1,
    )
    workflow = workflow.replace(
        '                error=exc,\n            )\n\n        # Stage 5:',
        '                error=exc,\n                metrics={"quote_diagnostics": _quote_diagnostics_snapshot(quote_fetcher)},\n            )\n\n        # Stage 5:',
        1,
    )
    ast.parse(workflow)

    # Add focused regression tests as separate classes, avoiding edits to existing fixtures.
    tq = originals[TARGETS[4]]
    tq = add_test_class(tq, "class QuoteDiagnosticsRegressionTests", r'''
class QuoteDiagnosticsRegressionTests(unittest.TestCase):
    def test_empty_request_resets_diagnostics(self):
        fetcher = QuoteFetcher([Mock()])
        fetcher.last_diagnostics = {"status": "failed", "requested_count": 9}
        self.assertEqual(fetcher.fetch([]), ([], "empty_candidate_set"))
        self.assertEqual(fetcher.last_diagnostics["status"], "not_run")
        self.assertEqual(fetcher.last_diagnostics["requested_count"], 0)

    def test_all_provider_failures_preserve_error_type_without_message(self):
        provider = Mock()
        provider.source_name = "test"
        provider.fetch_quotes.side_effect = QuoteSourceError("private detail")
        fetcher = QuoteFetcher([provider])
        with self.assertRaises(QuoteSourceError):
            fetcher.fetch([Security(code="600000", name="测试", exchange="SH")])
        self.assertEqual(fetcher.last_diagnostics["status"], "failed")
        self.assertEqual(fetcher.last_diagnostics["providers"][0]["error_type"], "QuoteSourceError")
        self.assertNotIn("private detail", repr(fetcher.last_diagnostics))
''')
    tr = originals[TARGETS[5]]
    tr = add_test_class(tr, "class RunnerQuoteDiagnosticsTests", r'''
class RunnerQuoteDiagnosticsTests(unittest.TestCase):
    def test_quote_diagnostics_snapshot_is_bounded_and_allowlisted(self):
        snapshot = runner._quote_diagnostics_snapshot(SimpleNamespace(
            last_diagnostics={
                "status": "partial", "requested_count": 4, "returned_count": 2,
                "raw_quote": "must not leak",
                "providers": [{"source": "eastmoney", "status": "failed",
                               "error_type": "Timeout", "error_message": "secret"}],
            }
        ))
        self.assertEqual(snapshot["status"], "partial")
        self.assertNotIn("raw_quote", repr(snapshot))
        self.assertNotIn("secret", repr(snapshot))
''')
    treport = originals[TARGETS[6]]
    treport = add_test_class(treport, "class QuoteDiagnosticsReportTests", r'''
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
''')
    tw = originals[TARGETS[7]]
    tw = add_test_class(tw, "class WorkflowQuoteDiagnosticsTests", r'''
class WorkflowQuoteDiagnosticsTests(unittest.TestCase):
    def test_quote_diagnostics_snapshot_excludes_error_messages(self):
        snapshot = _quote_diagnostics_snapshot(SimpleNamespace(
            last_diagnostics={
                "status": "failed", "requested_count": 3,
                "providers": [{"source": "eastmoney", "status": "failed",
                               "error_type": "Timeout", "error_message": "secret"}],
            }
        ))
        self.assertEqual(snapshot["status"], "failed")
        self.assertNotIn("secret", repr(snapshot))
''')

    updated = {
        TARGETS[0]: q,
        TARGETS[1]: runner,
        TARGETS[2]: report,
        TARGETS[3]: workflow,
        TARGETS[4]: tq,
        TARGETS[5]: tr,
        TARGETS[6]: treport,
        TARGETS[7]: tw,
    }
    # Validate every resulting Python file before any writes.
    for rel, content in updated.items():
        ast.parse(content, filename=rel)

    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    backups = []
    try:
        for rel in TARGETS:
            p = ROOT / rel
            backup = p.with_name(p.name + f".quote_diag_v1_{stamp}.bak")
            shutil.copy2(p, backup)
            backups.append((p, backup))
        for rel, content in updated.items():
            write(rel, content)
        print("Quote diagnostics V1 patch applied.")
        print("Modified files:")
        for rel in TARGETS:
            print(f"  {rel}")
        print("Backups:")
        for _, backup in backups:
            print(f"  {backup.relative_to(ROOT)}")
        print("No Git commands were run.")
    except Exception:
        for original, backup in reversed(backups):
            shutil.copy2(backup, original)
        raise

if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}")
        print("No source changes were made before preflight completed.")
        sys.exit(1)
