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

def read(rel: str) -> str:
    path = ROOT / rel
    if not path.is_file():
        raise RuntimeError(f"missing target: {rel}")
    return path.read_text(encoding="utf-8")

def write(path: pathlib.Path, text: str) -> None:
    with path.open("w", encoding="utf-8", newline="") as stream:
        stream.write(text)

def replace_once(text: str, old: str, new: str, label: str) -> str:
    count = text.count(old)
    if count != 1:
        raise RuntimeError(f"{label}: expected exactly one anchor, found {count}")
    return text.replace(old, new, 1)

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
    originals = {QUOTE: read(QUOTE), WORKFLOW_TEST: read(WORKFLOW_TEST),
                 "trendradar/market_data/workflow.py": read("trendradar/market_data/workflow.py")}
    updated = dict(originals)

    # Remove aggregate state accidentally placed on the provider.
    updated[QUOTE] = replace_once(
        updated[QUOTE], BAD_BLOCK, "", "remove misplaced provider diagnostics"
    )
    quote_init = '''        if not self.providers:
            raise ValueError("至少需要配置一个行情provider")
        self._closed = False
'''
    quote_init_new = '''        if not self.providers:
            raise ValueError("至少需要配置一个行情provider")
        self._closed = False
        self.last_diagnostics = {
            "status": "not_run",
            "requested_count": 0,
            "returned_count": 0,
            "provider_count": len(self.providers),
            "failed_provider_count": 0,
            "providers": [],
        }
'''
    updated[QUOTE] = replace_once(updated[QUOTE], quote_init, quote_init_new,
                                  "initialize aggregate diagnostics on QuoteFetcher")

    workflow_path = "trendradar/market_data/workflow.py"
    snapshot_anchor = '''            for key in ("requested_count", "returned_count", "requested_batches",
                        "successful_batches", "failed_batches",
                        "invalid_security_code_count"):
                value = item.get(key)
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                    entry[key] = min(value, 1000000)
            result["providers"].append(entry)
'''
    snapshot_new = '''            for key in ("requested_count", "returned_count", "requested_batches",
                        "successful_batches", "failed_batches",
                        "invalid_security_code_count"):
                value = item.get(key)
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                    entry[key] = min(value, 1000000)
            batch_error_types = item.get("batch_error_types")
            if isinstance(batch_error_types, list):
                entry["batch_error_types"] = [
                    value[:80] for value in batch_error_types[:20]
                    if isinstance(value, str)
                ]
            result["providers"].append(entry)
'''
    updated[workflow_path] = replace_once(
        updated[workflow_path], snapshot_anchor, snapshot_new,
        "preserve safe batch error type diagnostics"
    )

    import_anchor = "from trendradar.market_data.workflow import run_market_workflow\\n"
    import_new = ("from trendradar.market_data.workflow import (\\n"
                  "    run_market_workflow,\\n"
                  "    _quote_diagnostics_snapshot,\\n"
                  ")\\n")
    updated[WORKFLOW_TEST] = replace_once(
        updated[WORKFLOW_TEST], import_anchor, import_new,
        "import workflow diagnostics helper in tests"
    )

    for rel, text in updated.items():
        ast.parse(text, filename=rel)

    changed = [rel for rel in originals if updated[rel] != originals[rel]]
    if len(changed) != 3:
        raise RuntimeError(f"unexpected changed targets: {changed}")

    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    backups = {}
    for rel in changed:
        path = ROOT / rel
        backup = path.with_name(path.name + f".quote_diag_v12_{stamp}.bak")
        shutil.copy2(path, backup)
        backups[rel] = backup

    written = []
    try:
        for rel in changed:
            write(ROOT / rel, updated[rel])
            written.append(rel)
        for rel in changed:
            ast.parse(read(rel), filename=rel)
    except Exception:
        for rel in reversed(written):
            shutil.copy2(backups[rel], ROOT / rel)
        raise

    print("Quote diagnostics V1.2 repair applied.")
    print("Modified files:")
    for rel in changed:
        print(f"  {rel}")
    print("Backups:")
    for backup in backups.values():
        print(f"  {backup.relative_to(ROOT)}")
    print("No Git commands were run.")

if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}")
        sys.exit(1)
