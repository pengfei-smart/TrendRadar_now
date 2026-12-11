from __future__ import annotations

import ast
import datetime as dt
import pathlib
import shutil
import sys

ROOT = pathlib.Path.cwd()
QUOTE = "trendradar/market_data/quote_fetcher.py"
WORKFLOW_TEST = "tests/market_data/test_workflow.py"

BAD_BLOCK = '''        self.last_diagnostics = {
            "status": "not_run", "requested_count": 0,
            "returned_count": 0, "provider_count": len(self.providers),
            "providers": [],
        }
'''

GOOD_BLOCK = '''        self.last_diagnostics = {
            "status": "not_run",
            "requested_count": 0,
            "returned_count": 0,
            "provider_count": len(self.providers),
            "failed_provider_count": 0,
            "providers": [],
        }
'''

def method_span(source: str, cls_name: str, method_name: str):
    tree = ast.parse(source)
    cls = next((n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls_name), None)
    if cls is None:
        raise RuntimeError(f"class not found: {cls_name}")
    fn = next((n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == method_name), None)
    if fn is None:
        raise RuntimeError(f"method not found: {cls_name}.{method_name}")
    lines = source.splitlines(keepends=True)
    start = sum(len(x) for x in lines[:fn.lineno - 1])
    end = sum(len(x) for x in lines[:fn.end_lineno])
    return start, end

def main():
    paths = [ROOT / QUOTE, ROOT / WORKFLOW_TEST]
    if not all(p.is_file() for p in paths):
        raise RuntimeError("one or more authorized target files are missing")
    originals = {p: p.read_text(encoding="utf-8") for p in paths}
    for p, source in originals.items():
        ast.parse(source, filename=str(p))

    q = originals[paths[0]]
    start, end = method_span(q, "EastmoneyBatchQuoteProvider", "__init__")
    east_init = q[start:end]
    if east_init.count(BAD_BLOCK) != 1:
        raise RuntimeError("expected exactly one misplaced diagnostics block in Eastmoney provider")
    east_init = east_init.replace(BAD_BLOCK, "", 1)
    q = q[:start] + east_init + q[end:]

    start, end = method_span(q, "QuoteFetcher", "__init__")
    quote_init = q[start:end]
    if "last_diagnostics" in quote_init:
        raise RuntimeError("QuoteFetcher diagnostics already initialized; refusing duplicate patch")
    anchor = "        self._closed = False\n"
    if quote_init.count(anchor) != 1:
        raise RuntimeError("QuoteFetcher.__init__ anchor is not unique")
    quote_init = quote_init.replace(anchor, anchor + GOOD_BLOCK, 1)
    q = q[:start] + quote_init + q[end:]
    ast.parse(q, filename=QUOTE)

    wt = originals[paths[1]]
    import_anchor = "from trendradar.market_data.workflow import run_market_workflow\n"
    if wt.count(import_anchor) != 1:
        raise RuntimeError("workflow test import anchor is not unique")
    if "workflow_module" in wt:
        raise RuntimeError("workflow_module import already exists")
    wt = wt.replace(import_anchor, import_anchor + "import trendradar.market_data.workflow as workflow_module\n", 1)
    call_anchor = "snapshot = _quote_diagnostics_snapshot(SimpleNamespace("
    if wt.count(call_anchor) != 1:
        raise RuntimeError("workflow diagnostics test call anchor is not unique")
    wt = wt.replace(call_anchor, "snapshot = workflow_module._quote_diagnostics_snapshot(SimpleNamespace(", 1)
    ast.parse(wt, filename=WORKFLOW_TEST)

    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    backups = []
    try:
        for p in paths:
            backup = p.with_name(p.name + f".quote_diag_v12_{stamp}.bak")
            shutil.copy2(p, backup)
            backups.append((p, backup))
        for p, text in ((paths[0], q), (paths[1], wt)):
            with p.open("w", encoding="utf-8", newline="") as f:
                f.write(text)
        print("Quote diagnostics V1.2 corrective patch applied.")
        print("Modified files:")
        print(f"  {QUOTE}")
        print(f"  {WORKFLOW_TEST}")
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
        print("No changes were made unless a write failed; write failures were rolled back.")
        sys.exit(1)
