from __future__ import annotations
import ast
import hashlib
import shutil
from pathlib import Path

ROOT = Path.cwd().resolve()
if ROOT.name != "TrendRadar_quote-diagnostics-release":
    raise SystemExit("请在 TrendRadar_quote-diagnostics-release 候选目录根目录运行。")

target = Path("tests/market_data/test_storage_integration.py")
source = target.read_text(encoding="utf-8")
old = '''            conn.execute("ALTER TABLE radar_runs_v14 RENAME TO radar_runs")
            conn.commit()
'''
new = '''            conn.execute("ALTER TABLE radar_runs_v14 RENAME TO radar_runs")
            conn.execute(
                "UPDATE schema_meta SET value='14' WHERE key='schema_version'"
            )
            conn.commit()
'''
if source.count(old) != 1:
    raise SystemExit("目标测试夹具锚点不是唯一匹配；未修改。")

updated = source.replace(old, new, 1)
ast.parse(updated, filename=target.as_posix())

backup = target.with_name("test_storage_integration.py.v15fix4_20261212.bak")
if backup.exists():
    raise SystemExit("备份已存在，停止：" + backup.name)

shutil.copy2(target, backup)
try:
    target.write_text(updated, encoding="utf-8", newline="\n")
except Exception:
    target.write_text(source, encoding="utf-8", newline="\n")
    raise

print("PATCH_STATUS=applied")
print("PATCH_SCOPE=test_storage_integration.py only")
print("SHA256=" + hashlib.sha256(target.read_bytes()).hexdigest())
print("BACKUP=" + backup.name)
