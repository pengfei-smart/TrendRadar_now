from __future__ import annotations

import ast
import shutil
from datetime import datetime
from pathlib import Path

ROOT = Path.cwd()
QUOTE = ROOT / "trendradar" / "market_data" / "quote_fetcher.py"
TEST = ROOT / "tests" / "market_data" / "test_quote_fetcher.py"
STAMP = datetime.now().strftime("%Y%m%d_%H%M%S")
BACKUPS: list[tuple[Path, Path]] = []


def abort(message: str) -> None:
    raise SystemExit(f"ERROR: {message}; 未修改或已回滚。")


def replace_once(text: str, old: str, new: str, label: str) -> str:
    count = text.count(old)
    if count != 1:
        abort(f"{label}锚点数量应为1，实际为{count}")
    return text.replace(old, new, 1)


if not QUOTE.is_file() or not TEST.is_file():
    abort("请在仓库根目录运行，且两个目标文件必须存在")

quote_text = QUOTE.read_text(encoding="utf-8")
test_text = TEST.read_text(encoding="utf-8")

# Reset Eastmoney provider diagnostics even when the request is empty.
quote_text = replace_once(
    quote_text,
    "        if not by_code:\n            return []\n",
    '''        if not by_code:
            self.last_batch_diagnostics = {
                "requested_batches": 0,
                "successful_batches": 0,
                "failed_batches": 0,
                "failed_batch_errors": [],
                "invalid_security_code_count": 0,
            }
            return []
''',
    "Eastmoney空请求诊断重置",
)

# Keep top-level diagnostics shape consistent at the beginning of every fetch.
quote_text = replace_once(
    quote_text,
    '''            "returned_count": 0,
            "provider_count": len(self.providers),
            "providers": [],
''',
    '''            "returned_count": 0,
            "provider_count": len(self.providers),
            "failed_provider_count": 0,
            "providers": [],
''',
    "QuoteFetcher诊断初始化",
)

# Preserve failed provider count on the all-providers-failed exception path.
quote_text = replace_once(
    quote_text,
    '''            self.last_diagnostics["returned_count"] = len(collected)
            self.last_diagnostics["providers"] = provider_diagnostics[:20]
            raise
''',
    '''            self.last_diagnostics["returned_count"] = len(collected)
            self.last_diagnostics["providers"] = provider_diagnostics[:20]
            self.last_diagnostics["failed_provider_count"] = sum(
                1 for item in provider_diagnostics if item["status"] == "failed"
            )
            raise
''',
    "QuoteFetcher异常路径失败Provider计数",
)

# Assert the count in the existing all-provider-failures regression test.
test_text = replace_once(
    test_text,
    '''        self.assertEqual(fetcher.last_diagnostics["providers"][0]["error_type"], "QuoteSourceError")
        self.assertNotIn("private detail", repr(fetcher.last_diagnostics))
''',
    '''        self.assertEqual(fetcher.last_diagnostics["providers"][0]["error_type"], "QuoteSourceError")
        self.assertEqual(fetcher.last_diagnostics["failed_provider_count"], 1)
        self.assertNotIn("private detail", repr(fetcher.last_diagnostics))
''',
    "全部Provider失败测试断言",
)

new_test = '''

class EastmoneyEmptyBatchDiagnosticsTests(unittest.TestCase):
    def test_empty_request_resets_previous_batch_diagnostics(self):
        provider = EastmoneyBatchQuoteProvider(session=Mock(), batch_size=1)
        provider.last_batch_diagnostics = {
            "requested_batches": 3,
            "successful_batches": 1,
            "failed_batches": 2,
            "failed_batch_errors": [{"batch": 2, "error_type": "Timeout"}],
            "invalid_security_code_count": 4,
        }

        self.assertEqual(provider.fetch_quotes([]), [])
        self.assertEqual(
            provider.last_batch_diagnostics,
            {
                "requested_batches": 0,
                "successful_batches": 0,
                "failed_batches": 0,
                "failed_batch_errors": [],
                "invalid_security_code_count": 0,
            },
        )
'''

if "class EastmoneyEmptyBatchDiagnosticsTests" in test_text:
    abort("独立空请求测试类已存在，拒绝重复插入")

main_block = '''if __name__ == "__main__":
    unittest.main()
'''
if test_text.count(main_block) != 1:
    abort("测试文件中的 unittest.main() 锚点数量不是1")

test_text = test_text.replace(main_block, "", 1).rstrip()
test_text += new_test + "\n\n" + main_block

# Validate both complete source strings before creating backups or writing.
try:
    ast.parse(quote_text, filename=str(QUOTE))
    ast.parse(test_text, filename=str(TEST))
except SyntaxError as exc:
    abort(f"补丁预检语法错误：{exc}")

for path in (QUOTE, TEST):
    backup = path.with_name(path.name + f".quote_diag_v16_{STAMP}.bak")
    shutil.copy2(path, backup)
    BACKUPS.append((path, backup))

try:
    for path, content in ((QUOTE, quote_text), (TEST, test_text)):
        temp = path.with_name(path.name + f".quote_diag_v16_{STAMP}.tmp")
        with temp.open("w", encoding="utf-8", newline="") as stream:
            stream.write(content)
        temp.replace(path)

    # Verify syntax and the exact intended changes after writing.
    written_quote = QUOTE.read_text(encoding="utf-8")
    written_test = TEST.read_text(encoding="utf-8")
    ast.parse(written_quote, filename=str(QUOTE))
    ast.parse(written_test, filename=str(TEST))

    if '"failed_provider_count": sum(' not in written_quote:
        raise RuntimeError("异常路径失败Provider计数校验失败")
    if "test_empty_request_resets_previous_batch_diagnostics" not in written_test:
        raise RuntimeError("新增空请求回归测试缺失")
    if not written_test.rstrip().endswith(main_block.strip()):
        raise RuntimeError("unittest.main() 未位于文件末尾")

except Exception as exc:
    for path, backup in BACKUPS:
        shutil.copy2(backup, path)
    abort(f"写入后校验失败，已从备份回滚：{type(exc).__name__}: {exc}")

print("OK: QuoteFetcher诊断一致性补丁已应用")
print("修改文件：")
print(f"  {QUOTE.relative_to(ROOT)}")
print(f"  {TEST.relative_to(ROOT)}")
print("备份文件：")
for _, backup in BACKUPS:
    print(f"  {backup.relative_to(ROOT)}")
print("修复内容：")
print("  - Eastmoney Provider空请求重置批次诊断")
print("  - QuoteFetcher异常路径记录failed_provider_count")
print("  - 增加空请求批次诊断回归测试")
print("  - 增加全部Provider失败计数断言")
print("  - unittest.main()移动到测试文件末尾")
print("未执行任何Git操作。")
