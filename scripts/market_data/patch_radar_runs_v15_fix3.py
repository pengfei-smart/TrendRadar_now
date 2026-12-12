from __future__ import annotations
import ast
import hashlib
import shutil
from pathlib import Path

ROOT = Path.cwd().resolve()
if ROOT.name != "TrendRadar_quote-diagnostics-release":
    raise SystemExit("请在候选目录根目录运行。")
p = Path("trendradar/market_data/storage.py")
source = p.read_text(encoding="utf-8")
old = r'''r'(?is)CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:"radar_runs"|radar_runs)\b','''
new = r'''r'(?is)CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:"radar_runs"|radar_runs)(?=\s|\()','''
if source.count(old) != 1:
    raise SystemExit("表名正则锚点不是唯一匹配；未修改。")
updated = source.replace(old, new, 1)
ast.parse(updated, filename=p.as_posix())
backup = p.with_name("storage.py.v15fix3_20261212.bak")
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
