from __future__ import annotations
import ast
import hashlib
import re
import shutil
from pathlib import Path

ROOT = Path.cwd().resolve()
if ROOT.name != "TrendRadar_quote-diagnostics-release":
    raise SystemExit("请在 TrendRadar_quote-diagnostics-release 候选目录根目录运行。")

targets = {
    Path("trendradar/market_data/storage.py"),
    Path("tests/market_data/test_market_storage.py"),
    Path("tests/market_data/test_storage_integration.py"),
}
if any(not p.is_file() for p in targets):
    raise SystemExit("目标文件缺失。")
original = {p: p.read_text(encoding="utf-8") for p in targets}
updated = dict(original)

# Replace fragile reconstruction regex with a match against the actual DDL.
p = Path("trendradar/market_data/storage.py")
s = updated[p]
start = s.find("        new_ddl = re.sub(", s.find("def _migrate_radar_runs_scheduled"))
end_marker = '            raise RuntimeError("cannot safely construct V15 radar_runs DDL")'
end = s.find(end_marker, start)
if start < 0 or end < 0:
    raise SystemExit("找不到迁移 DDL 构造代码，未修改。")
end += len(end_marker)
replacement = '''        # Match the CHECK clause in the original DDL and replace its exact span.
        # This avoids a second, overly restrictive regex over SQL formatting.
        check_pattern = re.compile(
            r"CHECK\\\\s*\\\\(\\\\s*run_type\\\\s+IN\\\\s*\\\\(([^)]*)\\\\)\\\\s*\\\\)",
            re.IGNORECASE,
        )
        check_match = check_pattern.search(original_sql)
        if check_match is None:
            raise RuntimeError("cannot locate radar_runs.run_type CHECK")
        new_ddl = (
            original_sql[:check_match.start()]
            + "CHECK (run_type IN ('snapshot','intraday','backfill','manual','scheduled'))"
            + original_sql[check_match.end():]
        )
        new_ddl = re.sub(
            r'(?is)CREATE\\\\s+TABLE\\\\s+(?:IF\\\\s+NOT\\\\s+EXISTS\\\\s+)?(?:"radar_runs"|radar_runs)\\\\b',
            "CREATE TABLE radar_runs_v15", new_ddl, count=1,
        )
        if "CREATE TABLE radar_runs_v15" not in new_ddl:
            raise RuntimeError("cannot safely construct V15 radar_runs DDL")'''
# Correct escaping for Python source literals generated above.
replacement = replacement.replace("\\\\\\\\", "\\\\")
s = s[:start] + replacement + s[end:]
updated[p] = s

def replace_in_method(source, method_name, transform):
    marker = "    def " + method_name + "("
    start = source.find(marker)
    if start < 0:
        raise SystemExit("找不到测试方法：" + method_name)
    next_method = source.find("\n    def ", start + len(marker))
    end = next_method if next_method >= 0 else len(source)
    return source[:start] + transform(source[start:end]) + source[end:]

p = Path("tests/market_data/test_market_storage.py")
s = updated[p]
# Version expectations for the two tests that intentionally assert current schema.
for name in (
    "test_event_review_schema_v14_is_created_and_append_only",
    "test_event_security_and_multi_source_quote_persistence",
):
    s = replace_in_method(s, name, lambda block: block.replace('"14"', '"15"').replace("schema_v14", "schema_v15"))
# Explicitly close raw sqlite connections in the new migration test.
if "from contextlib import closing" not in s:
    s = "from contextlib import closing\n" + s
def close_raw_connections(block):
    return block.replace(
        "with sqlite3.connect(db_path) as conn:",
        "with closing(sqlite3.connect(db_path)) as conn:"
    )
s = replace_in_method(s, "test_v15_radar_runs_migration_preserves_history", close_raw_connections)
updated[p] = s

p = Path("tests/market_data/test_storage_integration.py")
s = updated[p]
for name in (
    "test_legacy_snapshot_rebuild_preserves_rows_and_marks_provenance_unknown",
    "test_schema_initialization_is_idempotent",
):
    s = replace_in_method(s, name, lambda block: block.replace('"14"', '"15"'))
s = replace_in_method(s, "test_v15_radar_runs_migration_rolls_back_atomically", close_raw_connections)
updated[p] = s

for p, value in updated.items():
    if value == original[p]:
        raise SystemExit("补丁没有产生修改：" + p.as_posix())
for p in targets:
    ast.parse(updated[p], filename=p.as_posix())

backups = {}
try:
    for p in sorted(targets, key=lambda x: x.as_posix()):
        backup = p.with_name(p.name + ".v15fix_20261212.bak")
        if backup.exists():
            raise RuntimeError("备份已存在，停止：" + backup.name)
        shutil.copy2(p, backup)
        backups[p] = backup
    for p, value in updated.items():
        p.write_text(value, encoding="utf-8", newline="\n")
except Exception:
    for p, value in original.items():
        p.write_text(value, encoding="utf-8", newline="\n")
    raise

print("PATCH_STATUS=applied")
print("PATCH_SCOPE=3 files; schema and result_store unchanged")
for p in sorted(targets, key=lambda x: x.as_posix()):
    print(p.as_posix(), "SHA256=" + hashlib.sha256(p.read_bytes()).hexdigest(),
          "BACKUP=" + backups[p].name)
