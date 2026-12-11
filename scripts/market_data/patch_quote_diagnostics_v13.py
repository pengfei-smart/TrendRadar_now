from __future__ import annotations

import ast
import datetime as dt
import pathlib
import shutil
import sys

ROOT = pathlib.Path.cwd()
QUOTE = "trendradar/market_data/quote_fetcher.py"
WORKFLOW = "trendradar/market_data/workflow.py"
WORKFLOW_TEST = "tests/market_data/test_workflow.py"

BAD_BLOCK = '''        self.last_diagnostics = {
            "status": "not_run", "requested_count": 0,
            "returned_count": 0, "provider_count": len(self.providers),
            "providers": [],
        }
'''

def read(rel):
    path = ROOT / rel
    if not path.is_file():
        raise RuntimeError(f"missing target: {rel}")
    return path.read_text(encoding="utf-8")

def write(path, value):
    with path.open("w", encoding="utf-8", newline="") as stream:
        stream.write(value)

def replace_once(value, old, new, label):
    count = value.count(old)
    if count != 1:
        raise RuntimeError(f"{label}: expected exactly one anchor, found {count}")
    return value.replace(old, new, 1)

def main():
    originals = {p: read(p) for p in (QUOTE, WORKFLOW, WORKFLOW_TEST)}
    updated = dict(originals)

    # Remove aggregate diagnostics mistakenly initialized on Eastmoney provider.
    updated[QUOTE] = replace_once(
        updated[QUOTE], BAD_BLOCK, "", "remove misplaced provider diagnostics"
    )

    old_init = '''        if not self.providers:
            raise ValueError("至少需要配置一个行情provider")
        self._closed = False
'''
    new_init = '''        if not self.providers:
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
    updated[QUOTE] = replace_once(
        updated[QUOTE], old_init, new_init,
        "initialize aggregate diagnostics on QuoteFetcher"
    )

    snap_old = '''            for key in ("requested_count", "returned_count", "requested_batches",
                        "successful_batches", "failed_batches",
                        "invalid_security_code_count"):
                value = item.get(key)
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                    entry[key] = min(value, 1000000)
            result["providers"].append(entry)
'''
    snap_new = '''            for key in ("requested_count", "returned_count", "requested_batches",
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
    updated[WORKFLOW] = replace_once(
        updated[WORKFLOW], snap_old, snap_new,
        "preserve safe batch error type diagnostics"
    )

    # Replace the import by matching the complete logical line, independent of
    # CRLF/LF and without relying on escaped newline literals.
    lines = updated[WORKFLOW_TEST].splitlines(keepends=True)
    matches = [i for i, line in enumerate(lines)
               if line.strip() == "from trendradar.market_data.workflow import run_market_workflow"]
    if len(matches) != 1:
        raise RuntimeError(
            "workflow test import: expected exactly one matching line, "
            f"found {len(matches)}"
        )
    i = matches[0]
    newline = "\r\n" if lines[i].endswith("\r\n") else "\n"
    lines[i:i+1] = [
        "from trendradar.market_data.workflow import (" + newline,
        "    run_market_workflow," + newline,
        "    _quote_diagnostics_snapshot," + newline,
        ")" + newline,
    ]
    updated[WORKFLOW_TEST] = "".join(lines)

    for rel, value in updated.items():
        ast.parse(value, filename=rel)

    changed = [rel for rel in originals if updated[rel] != originals[rel]]
    if len(changed) != 3:
        raise RuntimeError(f"unexpected modified file set: {changed}")

    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    backups = {}
    for rel in changed:
        path = ROOT / rel
        backup = path.with_name(path.name + f".quote_diag_v13_{stamp}.bak")
        if backup.exists():
            raise RuntimeError(f"backup already exists: {backup}")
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

    print("Quote diagnostics V1.3 repair applied.")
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
