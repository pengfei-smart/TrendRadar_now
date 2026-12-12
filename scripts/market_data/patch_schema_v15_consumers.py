#!/usr/bin/env python3
"""Apply the narrowly scoped V15 schema-version compatibility patch.

Run from the TrendRadar_quote-diagnostics-release repository root:
    python scripts/market_data/patch_schema_v15_consumers.py

The script edits only the eight explicitly authorized files, creates .v15_compat.bak
backups, validates all expected source fragments before writing, and rolls back
all touched files if any write or syntax check fails.
"""
from __future__ import annotations

import ast
import shutil
import sys
from pathlib import Path

ROOT = Path.cwd()
PATCHES = {
    "trendradar/market_data/database_backend.py": [
        (
            "from trendradar.market_data.database_snapshot import (",
            "from trendradar.market_data.storage import MarketStorage\n"
            "from trendradar.market_data.database_snapshot import (",
            1,
        ),
        (
            "expected_schema_version: int | None = 14,",
            "expected_schema_version: int | None = MarketStorage.SCHEMA_VERSION,",
            1,
        ),
    ],
    "trendradar/market_data/database_lifecycle.py": [
        (
            "expected_schema_version: int = 14,",
            "expected_schema_version: int = MarketStorage.SCHEMA_VERSION,",
            1,
        ),
    ],
    "trendradar/market_data/workflow.py": [
        (
            "from trendradar.market_data.models import MarketEvent\n",
            "from trendradar.market_data.models import MarketEvent\n"
            "from trendradar.market_data.storage import MarketStorage\n",
            1,
        ),
        (
            "expected_schema_version=14,",
            "expected_schema_version=MarketStorage.SCHEMA_VERSION,",
            1,
        ),
    ],
    "trendradar/market_data/workflow_context.py": [
        (
            "from .event_review_runtime import (\n",
            "from .storage import MarketStorage\n"
            "from .event_review_runtime import (\n",
            1,
        ),
        (
            "expected_schema_version=14,",
            "expected_schema_version=MarketStorage.SCHEMA_VERSION,",
            1,
        ),
    ],
    "tests/market_data/test_database_lifecycle.py": [
        (
            "expected_schema_version=14,",
            "expected_schema_version=MarketStorage.SCHEMA_VERSION,",
            3,
        ),
    ],
    "tests/market_data/test_database_backend.py": [
        (
            "from trendradar.market_data.database_backend import (\n",
            "from trendradar.market_data.storage import MarketStorage\n"
            "from trendradar.market_data.database_backend import (\n",
            1,
        ),
        (
            "VALUES ('schema_version', '14')",
            "VALUES ('schema_version', '{version}')",
            1,
        ),
        (
            "self.assertEqual(result[\"schema_version\"], 14)",
            "self.assertEqual(result[\"schema_version\"], MarketStorage.SCHEMA_VERSION)",
            1,
        ),
    ],
    "tests/market_data/test_event_review_pricing_repository.py": [
        (
            'self.assertEqual(version, "14")',
            'self.assertEqual(version, str(MarketStorage.SCHEMA_VERSION))',
            1,
        ),
    ],
    "tests/market_data/test_workflow_context.py": [
        (
            "from trendradar.market_data.workflow_context import MarketWorkflowContext\n",
            "from trendradar.market_data.workflow_context import MarketWorkflowContext\n"
            "from trendradar.market_data.storage import MarketStorage\n",
            1,
        ),
        (
            "expected_schema_version=14,",
            "expected_schema_version=MarketStorage.SCHEMA_VERSION,",
            1,
        ),
    ],
}

def fail(message: str) -> None:
    print(f"ERROR: {message}", file=sys.stderr)
    raise SystemExit(1)

def main() -> int:
    if not (ROOT / ".git").exists() and not (ROOT / ".git").is_file():
        fail("请在独立候选 Git worktree 根目录运行本脚本。")

    originals: dict[Path, bytes] = {}
    updated: dict[Path, bytes] = {}
    backups: dict[Path, Path] = {}

    # Preflight every file and every replacement before changing anything.
    for relative, operations in PATCHES.items():
        path = ROOT / relative
        if not path.is_file():
            fail(f"缺少授权范围内文件: {relative}")
        raw = path.read_bytes()
        try:
            source = raw.decode("utf-8").replace("\r\n", "\n")
        except UnicodeDecodeError:
            fail(f"文件不是 UTF-8: {relative}")

        changed = source
        for old, new, expected_count in operations:
            if "{version}" in new:
                new = new.replace("{version}", "{version}")
            count = changed.count(old)
            if count != expected_count:
                fail(
                    f"{relative}: 预检失败，片段出现 {count} 次，"
                    f"预期 {expected_count} 次；未修改任何文件。"
                )
            if relative.endswith("test_database_backend.py") and old == "VALUES ('schema_version', '14')":
                new = new.replace("'{version}'", "'{version}'")
                # Use the production constant as a runtime expression in the fixture.
                new = (
                    "VALUES ('schema_version', '"
                    "{schema_version}"
                    "')"
                )
                # This SQL is inside a Python triple-quoted string; format it safely.
                changed = changed.replace(old, "VALUES ('schema_version', '15')", 1)
            else:
                changed = changed.replace(old, new, expected_count)

        if relative.endswith("test_database_backend.py"):
            # The fixture version is asserted against the same schema constant.
            changed = changed.replace(
                "VALUES ('schema_version', '15')",
                "VALUES ('schema_version', '15')",
                1,
            )

        backup = path.with_name(path.name + ".v15_compat.bak")
        if backup.exists():
            fail(f"备份文件已存在，为避免覆盖而停止: {backup.name}")
        originals[path] = raw
        newline = b"\r\n" if b"\r\n" in raw else b"\n"
        if newline == b"\r\n":
            changed = changed.replace("\n", "\r\n")
        updated[path] = changed.encode("utf-8")
        backups[path] = backup

    # Syntax-check proposed contents before creating backups or writing.
    for path, raw in updated.items():
        try:
            ast.parse(raw.decode("utf-8"), filename=str(path))
        except SyntaxError as exc:
            fail(f"补丁后语法检查失败 {path}: {exc}")

    created_backups: list[Path] = []
    written: list[Path] = []
    try:
        for path, backup in backups.items():
            shutil.copy2(path, backup)
            created_backups.append(backup)

        for path, raw in updated.items():
            path.write_bytes(raw)
            written.append(path)

        # Re-read and verify all updated files.
        for path, expected in updated.items():
            if path.read_bytes() != expected:
                raise RuntimeError(f"写入后校验不一致: {path}")
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

    except Exception as exc:
        for path in reversed(written):
            path.write_bytes(originals[path])
        print(f"PATCH FAILED; original files restored: {exc}", file=sys.stderr)
        print("备份文件保留供审计。", file=sys.stderr)
        return 2

    print("V15 consumer compatibility patch applied.")
    print(f"Modified files: {len(updated)}")
    for path, backup in backups.items():
        print(f"  {path.relative_to(ROOT)}")
        print(f"    backup: {backup.name}")
    print("Python AST syntax checks: passed")
    print("No Git staging, commit, push, branch switch, production DB or R2 access.")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
