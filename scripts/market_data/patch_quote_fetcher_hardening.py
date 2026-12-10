from __future__ import annotations

from datetime import datetime
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parents[2]
QUOTE_FILE = ROOT / "trendradar" / "market_data" / "quote_fetcher.py"
TEST_FILE = ROOT / "tests" / "market_data" / "test_quote_fetcher.py"


def fail(message: str) -> None:
    print(f"ERROR: {message}", file=sys.stderr)
    raise SystemExit(1)


def read_utf8(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8")
    except Exception as exc:
        fail(f"无法读取 {path}: {type(exc).__name__}: {exc}")


def main() -> None:
    if not QUOTE_FILE.is_file() or not TEST_FILE.is_file():
        fail("请将脚本放在仓库 scripts/market_data/ 下，并确认两个目标文件存在")

    quote_text = read_utf8(QUOTE_FILE)
    test_text = read_utf8(TEST_FILE)

    quote_old = '''        batch_errors: list[QuoteSourceError] = []
        for start in range(0, len(secids), self.batch_size):
            batch = secids[start:start + self.batch_size]
            try:
                records = self._fetch_batch(batch)
            except QuoteSourceError as exc:
                batch_errors.append(exc)
                continue
            for record in records:
                code_raw = str(record.get("f12", "")).strip()
                if not code_raw.isdigit():
                    continue
                code = normalize_security_code(code_raw)
'''
    quote_new = '''        batch_errors: list[QuoteSourceError] = []
        # Public, bounded diagnostics preserve the existing fetch_quotes return
        # contract while making partial batch failures inspectable by callers.
        self.last_batch_diagnostics = {
            "requested_batches": (len(secids) + self.batch_size - 1) // self.batch_size,
            "successful_batches": 0,
            "failed_batches": 0,
            "failed_batch_errors": [],
            "invalid_security_code_count": 0,
        }
        for batch_number, start in enumerate(
            range(0, len(secids), self.batch_size), start=1
        ):
            batch = secids[start:start + self.batch_size]
            try:
                records = self._fetch_batch(batch)
            except QuoteSourceError as exc:
                batch_errors.append(exc)
                self.last_batch_diagnostics["failed_batches"] += 1
                self.last_batch_diagnostics["failed_batch_errors"].append({
                    "batch": batch_number,
                    "error_type": type(exc).__name__,
                })
                continue
            self.last_batch_diagnostics["successful_batches"] += 1
            for record in records:
                code_raw = str(record.get("f12", "")).strip()
                # Eastmoney f12 should be an ASCII numeric A-share code of at
                # most six digits. Isolate malformed provider rows instead of
                # allowing normalize_security_code() to abort the whole batch.
                if (
                    not code_raw
                    or not code_raw.isascii()
                    or not code_raw.isdigit()
                    or len(code_raw) > 6
                ):
                    self.last_batch_diagnostics["invalid_security_code_count"] += 1
                    continue
                code = normalize_security_code(code_raw)
'''
    if quote_old not in quote_text:
        if '"last_batch_diagnostics"' in quote_text and '"invalid_security_code_count"' in quote_text:
            quote_changed = False
        else:
            fail("quote_fetcher.py 未找到预期代码锚点；未修改任何文件")
    else:
        quote_text = quote_text.replace(quote_old, quote_new, 1)
        quote_changed = True

    test_anchor = '\n\nif __name__ == "__main__":\n    unittest.main()'
    test_methods = '''

    def test_malformed_numeric_security_code_is_skipped_without_losing_valid_quotes(self):
        session = Mock()
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"data": {"diff": [
            {"f12": "12345678", "f2": 10, "f3": 1, "f6": 100},
            {"f12": "600000", "f2": 10.25, "f3": 1.5, "f6": 123456},
        ]}}
        session.get.return_value = response

        provider = EastmoneyBatchQuoteProvider(session=session)
        quotes = provider.fetch_quotes([Security("600000", "浦发银行", "SH")])

        self.assertEqual([quote.code for quote in quotes], ["600000"])
        self.assertEqual(
            provider.last_batch_diagnostics["invalid_security_code_count"], 1
        )
        self.assertEqual(provider.last_batch_diagnostics["successful_batches"], 1)
        self.assertEqual(provider.last_batch_diagnostics["failed_batches"], 0)

    def test_partial_batch_failure_is_exposed_in_provider_diagnostics(self):
        session = Mock()
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"data": {"diff": [
            {"f12": "600000", "f2": 10.25, "f3": 1.5, "f6": 123456}
        ]}}
        session.get.side_effect = [
            response,
            requests.Timeout("second batch timeout"),
        ]

        provider = EastmoneyBatchQuoteProvider(session=session, batch_size=1)
        quotes = provider.fetch_quotes([
            Security("600000", "浦发银行", "SH"),
            Security("000001", "平安银行", "SZ"),
        ])

        self.assertEqual([quote.code for quote in quotes], ["600000"])
        diagnostics = provider.last_batch_diagnostics
        self.assertEqual(diagnostics["requested_batches"], 2)
        self.assertEqual(diagnostics["successful_batches"], 1)
        self.assertEqual(diagnostics["failed_batches"], 1)
        self.assertEqual(
            diagnostics["failed_batch_errors"],
            [{"batch": 2, "error_type": "Timeout"}],
        )
'''
    if test_anchor not in test_text:
        if "test_malformed_numeric_security_code_is_skipped_without_losing_valid_quotes" in test_text and "test_partial_batch_failure_is_exposed_in_provider_diagnostics" in test_text:
            test_changed = False
        else:
            fail("test_quote_fetcher.py 未找到测试插入锚点；未修改任何文件")
    else:
        test_text = test_text.replace(test_anchor, test_methods + test_anchor, 1)
        test_changed = True

    if not quote_changed and not test_changed:
        print("补丁已经应用，无需重复执行。")
        return

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backups: list[tuple[Path, Path]] = []
    originals = {QUOTE_FILE: QUOTE_FILE.read_bytes(), TEST_FILE: TEST_FILE.read_bytes()}
    try:
        for path in (QUOTE_FILE, TEST_FILE):
            backup = path.with_name(f"{path.name}.quote_hardening_{stamp}.bak")
            shutil.copy2(path, backup)
            backups.append((path, backup))
        if quote_changed:
            QUOTE_FILE.write_bytes(quote_text.encode("utf-8"))
        if test_changed:
            TEST_FILE.write_bytes(test_text.encode("utf-8"))
    except Exception as exc:
        for path, original in originals.items():
            try:
                path.write_bytes(original)
            except Exception:
                pass
        fail(f"写入失败，已尝试恢复两个目标文件: {type(exc).__name__}: {exc}")

    print(f"quote_fetcher.py patched: {quote_changed}")
    print(f"test_quote_fetcher.py patched: {test_changed}")
    print("备份文件：")
    for path, backup in backups:
        print(f"  {backup.name}")
    print("仅修改授权的两个目标文件；未执行任何 Git 操作。")


if __name__ == "__main__":
    main()
