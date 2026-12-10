from pathlib import Path
import shutil
import sys
from datetime import datetime

ROOT = Path(__file__).resolve().parents[2]
QUOTE_FILE = ROOT / "trendradar" / "market_data" / "quote_fetcher.py"


def main() -> None:
    if not QUOTE_FILE.is_file():
        raise SystemExit(f"ERROR: 找不到 {QUOTE_FILE}")
    raw = QUOTE_FILE.read_bytes()
    text = raw.decode("utf-8")
    nl = "\r\n" if "\r\n" in text else "\n"

    old = '''                    "error_type": type(exc).__name__,
'''
    new = '''                    # _fetch_batch wraps transport exceptions in QuoteSourceError;
                    # expose the underlying cause type when available.
                    "error_type": (
                        type(exc.__cause__).__name__
                        if exc.__cause__ is not None
                        else type(exc).__name__
                    ),
'''
    old = old.replace("\n", nl)
    new = new.replace("\n", nl)

    if old in text:
        updated = text.replace(old, new, 1)
    elif '"error_type": (' in text and 'type(exc.__cause__).__name__' in text:
        print("根因类型诊断已存在，无需修改。")
        return
    else:
        raise SystemExit("ERROR: 未找到预期诊断代码；未修改文件。")

    backup = QUOTE_FILE.with_name(
        f"{QUOTE_FILE.name}.quote_diagnostic_v3_{datetime.now():%Y%m%d_%H%M%S}.bak"
    )
    shutil.copy2(QUOTE_FILE, backup)
    try:
        QUOTE_FILE.write_bytes(updated.encode("utf-8"))
    except Exception:
        QUOTE_FILE.write_bytes(raw)
        raise

    print("quote_fetcher.py patched: True")
    print(f"备份文件: {backup.name}")
    print("仅修改 quote_fetcher.py；未执行任何 Git 操作。")


if __name__ == "__main__":
    main()
