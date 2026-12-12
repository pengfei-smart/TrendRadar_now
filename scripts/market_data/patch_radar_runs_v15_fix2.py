from __future__ import annotations
import ast
import hashlib
import shutil
from pathlib import Path

ROOT = Path.cwd().resolve()
if ROOT.name != "TrendRadar_quote-diagnostics-release":
    raise SystemExit("请在候选目录根目录运行。")
p = Path("trendradar/market_data/storage.py")
if not p.is_file():
    raise SystemExit("storage.py不存在。")
source = p.read_text(encoding="utf-8")
marker = "    def _migrate_radar_runs_scheduled("
start = source.find(marker)
if start < 0:
    raise SystemExit("V15迁移函数不存在。")
end = source.find("\n    def ", start + len(marker))
if end < 0:
    end = len(source)
block = source[start:end]
# The prior patch accidentally doubled regex backslashes in Python raw strings.
fixed = block.replace("\\\\", "\\")
if fixed == block:
    raise SystemExit("未找到双重转义锚点；停止，不修改。")
if r'CHECK\s*' not in fixed or r'CREATE\s+TABLE' not in fixed:
    raise SystemExit("修复后的正则预检失败；停止。")
updated = source[:start] + fixed + source[end:]
ast.parse(updated, filename=p.as_posix())
backup = p.with_name("storage.py.v15fix2_20261212.bak")
if backup.exists():
    raise SystemExit("备份已存在，停止：" + backup.name)
shutil.copy2(p, backup)
try:
    p.write_text(updated, encoding="utf-8", newline="\n")
except Exception:
    p.write_text(source, encoding="utf-8", newline="\n")
    raise
print("PATCH_STATUS=applied")
print("PATCH_SCOPE=storage.py only")
print("SHA256=" + hashlib.sha256(p.read_bytes()).hexdigest())
print("BACKUP=" + backup.name)
print("CHECK_REGEX_PRESENT=" + str(r'CHECK\s*' in fixed))
print("TABLE_REGEX_PRESENT=" + str(r'CREATE\s+TABLE' in fixed))
