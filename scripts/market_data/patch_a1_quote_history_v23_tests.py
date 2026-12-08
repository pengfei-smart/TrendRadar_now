#!/usr/bin/env python3
"""A1 v23 focused-test patcher. Default: preflight + diff only; --apply writes."""
from __future__ import annotations

import argparse
import difflib
import re
import sys
import uuid
from pathlib import Path

ROOT = Path.cwd()
FILES = [
    "tests/market_data/test_market_storage.py",
    "tests/market_data/test_storage_integration.py",
    "tests/market_data/test_database_backend.py",
    "tests/market_data/test_database_lifecycle.py",
    "tests/market_data/test_workflow_context.py",
]
before: dict[Path, bytes] = {}
after: dict[Path, str] = {}

def fail(message: str) -> None:
    raise RuntimeError(message)

def once(text: str, pattern: str, replacement: str, label: str, flags: int = 0) -> str:
    result, count = re.subn(pattern, replacement, text, count=1, flags=flags)
    if count != 1:
        fail(f"{label}: expected one match, got {count}")
    return result

def patch_market_storage(text: str) -> str:
    # Rename only test identifiers; historical input versions remain unchanged.
    text = re.sub(
        r"(def test_[A-Za-z0-9_]*?)v22([A-Za-z0-9_]*\s*\()",
        r"\1v23\2",
        text,
    )
    text = text.replace('self.assertEqual(version, "22")',
                        'self.assertEqual(version, "23")')
    text = once(
        text,
        r"SELECT price,change_pct,turnover,volume_ratio,\s*source_timestamp,timestamp_quality",
        "SELECT price,change_pct,turnover,volume_ratio,\n                              source_timestamp,timestamp_quality,\n                              source_timestamp_epoch_ms,collected_at_epoch_ms",
        "duplicate quote epoch select",
        re.S,
    )
    text = once(
        text,
        r'(?m)^(\s*)self\.assertEqual\(row\["timestamp_quality"\],\s*"provider"\)\s*$',
        r'\1self.assertEqual(row["timestamp_quality"], "provider")' + "\n"
        + r'\1self.assertEqual(row["source_timestamp_epoch_ms"], MarketStorage._parse_epoch_ms(timestamp))' + "\n"
        + r'\1self.assertEqual(row["collected_at_epoch_ms"], MarketStorage._parse_epoch_ms("2026-01-02T14:35:00+08:00"))',
        "duplicate quote epoch assertions",
    )

    tests = r'''
    def test_quote_history_orders_by_absolute_time_across_offsets(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            storage.upsert_securities([Security("600000", "浦发银行", exchange="SH")])
            storage.save_quotes([
                QuoteSnapshot(
                    code="600000", timestamp="2026-01-02T10:00:00+08:00",
                    source_timestamp="2026-01-02T10:00:00+08:00",
                    collected_at="2026-01-02T10:01:00+08:00",
                    price=10.1, source="provider_a", timestamp_quality="provider",
                ),
                QuoteSnapshot(
                    code="600000", timestamp="2026-01-02T03:00:00+00:00",
                    source_timestamp="2026-01-02T03:00:00+00:00",
                    collected_at="2026-01-02T03:01:00+00:00",
                    price=10.2, source="provider_a", timestamp_quality="provider",
                ),
            ])

            rows = storage.load_quote_history(
                "2026-01-02T01:00:00Z",
                "2026-01-02T04:00:00Z",
                codes=["600000"],
            )

            self.assertEqual(
                [row.source_timestamp for row in rows],
                ["2026-01-02T10:00:00+08:00", "2026-01-02T03:00:00+00:00"],
            )
            self.assertLess(
                rows[0].source_timestamp_epoch_ms,
                rows[1].source_timestamp_epoch_ms,
            )

    def test_quote_history_includes_start_and_end_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            storage.upsert_securities([Security("600000", "浦发银行", exchange="SH")])
            stamp = "2026-01-02T10:00:00+08:00"
            storage.save_quotes([QuoteSnapshot(
                code="600000", timestamp=stamp, source_timestamp=stamp,
                collected_at="2026-01-02T10:01:00+08:00",
                price=10.0, source="provider_a", timestamp_quality="provider",
            )])

            rows = storage.load_quote_history(
                "2026-01-02T02:00:00Z",
                "2026-01-02T02:00:00Z",
                codes=["600000"],
            )

            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].source_timestamp, stamp)

    def test_quote_history_as_of_filters_source_and_collection_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            storage.upsert_securities([Security("600000", "浦发银行", exchange="SH")])
            quotes = []
            for minute, collected_minute in ((0, 1), (1, 3), (2, 1)):
                source_time = f"2026-01-02T10:{minute:02d}:00+08:00"
                collected_time = f"2026-01-02T10:{collected_minute:02d}:30+08:00"
                quotes.append(QuoteSnapshot(
                    code="600000", timestamp=source_time,
                    source_timestamp=source_time, collected_at=collected_time,
                    price=10.0 + minute, source="provider_a",
                    timestamp_quality="provider",
                ))
            storage.save_quotes(quotes)

            rows = storage.load_quote_history(
                "2026-01-02T09:59:00+08:00",
                "2026-01-02T10:03:00+08:00",
                codes=["600000"],
                as_of="2026-01-02T10:02:00+08:00",
            )

            self.assertEqual(
                [row.source_timestamp for row in rows],
                [
                    "2026-01-02T10:00:00+08:00",
                    "2026-01-02T10:02:00+08:00",
                ],
            )

    def test_quote_history_excludes_unknown_collection_timezone_with_as_of(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            storage.upsert_securities([Security("600000", "浦发银行", exchange="SH")])
            storage.save_quotes([QuoteSnapshot(
                code="600000",
                timestamp="2026-01-02T10:00:00+08:00",
                source_timestamp="2026-01-02T10:00:00+08:00",
                collected_at="2026-01-02T10:01:00",
                price=10.0, source="provider_a", timestamp_quality="provider",
            )])

            without_as_of = storage.load_quote_history(
                "2026-01-02T09:00:00+08:00",
                "2026-01-02T11:00:00+08:00",
                codes=["600000"],
            )
            with_as_of = storage.load_quote_history(
                "2026-01-02T09:00:00+08:00",
                "2026-01-02T11:00:00+08:00",
                codes=["600000"],
                as_of="2026-01-02T10:02:00+08:00",
            )

            self.assertEqual(len(without_as_of), 1)
            self.assertIsNone(without_as_of[0].collected_at_epoch_ms)
            self.assertEqual(with_as_of, [])

    def test_quote_history_requires_timezone_aware_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            valid_start = "2026-01-02T09:00:00+08:00"
            valid_end = "2026-01-02T11:00:00+08:00"

            for kwargs in (
                {"start_at": "2026-01-02T09:00:00"},
                {"end_at": "2026-01-02T11:00:00"},
                {"as_of": "2026-01-02T10:00:00"},
            ):
                with self.subTest(kwargs=kwargs):
                    args = {
                        "start_at": valid_start,
                        "end_at": valid_end,
                        "codes": ["600000"],
                    }
                    args.update(kwargs)
                    with self.assertRaisesRegex(ValueError, "必须包含时区"):
                        storage.load_quote_history(**args)

    def test_quote_history_full_market_requires_per_security_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            with self.assertRaisesRegex(ValueError, "必须指定limit_per_code"):
                storage.load_quote_history(
                    "2026-01-02T09:00:00+08:00",
                    "2026-01-02T11:00:00+08:00",
                )

    def test_quote_history_limits_each_security_to_latest_n_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            storage.upsert_securities([
                Security("600000", "浦发银行", exchange="SH"),
                Security("000001", "平安银行", exchange="SZ"),
            ])
            quotes = []
            for code in ("600000", "000001"):
                for minute in range(3):
                    stamp = f"2026-01-02T10:0{minute}:00+08:00"
                    quotes.append(QuoteSnapshot(
                        code=code, timestamp=stamp, source_timestamp=stamp,
                        collected_at=f"2026-01-02T10:0{minute}:30+08:00",
                        price=10.0 + minute, source="provider_a",
                        timestamp_quality="provider",
                    ))
            storage.save_quotes(quotes)

            rows = storage.load_quote_history(
                "2026-01-02T09:00:00+08:00",
                "2026-01-02T11:00:00+08:00",
                limit_per_code=2,
            )

            self.assertEqual(len(rows), 4)
            for code in ("600000", "000001"):
                code_rows = [row for row in rows if row.code == code]
                self.assertEqual(len(code_rows), 2)
                self.assertEqual(
                    [row.source_timestamp[-14:-9] for row in code_rows],
                    ["10:01", "10:02"],
                )

'''
    text = once(
        text,
        r"    def test_radar_result_store_accepts_scheduled_after_market_storage_init\(",
        tests + "    def test_radar_result_store_accepts_scheduled_after_market_storage_init(",
        "insert quote history tests",
    )
    return text

def patch_integration(text: str) -> str:
    text = text.replace('self.assertEqual(version, "22")',
                        'self.assertEqual(version, "23")')
    # Assert the new nullable epoch columns exist on a freshly initialized database.
    text = once(
        text,
        r'(    def test_schema_initialization_is_idempotent\(self\):.*?self\.assertEqual\(version, "23"\))',
        r'\1\n            columns = {\n                row[1] for row in connection.execute("PRAGMA table_info(market_snapshots)")\n            }\n            self.assertIn("source_timestamp_epoch_ms", columns)\n            self.assertIn("collected_at_epoch_ms", columns)',
        "schema idempotence epoch column assertions",
        re.S,
    )
    # The legacy rebuild keeps its historical row; unknown source provenance stays NULL.
    text = once(
        text,
        r'(SELECT timestamp,price,source,collected_at,source_timestamp,timestamp_quality\n\s+FROM market_snapshots WHERE code=)',
        r'SELECT timestamp,price,source,collected_at,source_timestamp,timestamp_quality,\n                       source_timestamp_epoch_ms,collected_at_epoch_ms\n                FROM market_snapshots WHERE code=',
        "legacy row epoch select",
    )
    text = text.replace('self.assertEqual(version, "22")',
                        'self.assertEqual(version, "23")')
    anchor = '        self.assertEqual(version, "23")\n\n        # 迁移后，同一证券、同一时间戳允许不同行情源共存。'
    if anchor in text:
        text = text.replace(
            anchor,
            '        self.assertEqual(version, "23")\n'
            '        self.assertIsNone(row["source_timestamp_epoch_ms"])\n'
            '        self.assertIsNotNone(row["collected_at_epoch_ms"])\n\n'
            '        # 迁移后，同一证券、同一时间戳允许不同行情源共存。',
            1,
        )
    text = text.replace("self.assertEqual(tuple(row), (",
                        "self.assertEqual(tuple(row[:6]), (")
    text = once(
        text,
        r"    def test_legacy_snapshot_rebuild_preserves_rows_and_marks_provenance_unknown\(",
        r"""    def test_v22_quote_epoch_migration_backfills_aware_timestamps(self):
        self.storage.upsert_securities([Security("600000", "浦发银行", "SH")])
        quote = QuoteSnapshot(
            code="600000",
            timestamp="2026-11-09T14:33:00+08:00",
            source_timestamp="2026-11-09T14:33:00+08:00",
            collected_at="2026-11-09T14:33:02+08:00",
            timestamp_quality="provider",
            price=10.5,
            source="provider_a",
        )
        self.storage.save_quotes([quote])
        with self.storage.connect() as connection:
            connection.execute(
                "UPDATE market_snapshots SET source_timestamp_epoch_ms=NULL, "
                "collected_at_epoch_ms=NULL WHERE code='600000'"
            )
            connection.execute(
                "UPDATE schema_meta SET value='22' WHERE key='schema_version'"
            )

        migrated = MarketStorage(str(self.db_path))
        with migrated.connect() as connection:
            row = connection.execute(
                "SELECT source_timestamp_epoch_ms,collected_at_epoch_ms "
                "FROM market_snapshots WHERE code='600000'"
            ).fetchone()

        self.assertEqual(
            row["source_timestamp_epoch_ms"],
            MarketStorage._parse_epoch_ms(quote.source_timestamp),
        )
        self.assertEqual(
            row["collected_at_epoch_ms"],
            MarketStorage._parse_epoch_ms(quote.collected_at),
        )

    def test_legacy_snapshot_rebuild_preserves_rows_and_marks_provenance_unknown(""",
        "insert v22 epoch backfill test",
    )
    return text

def patch_backend(text: str) -> str:
    text = text.replace("upload_expected_schema_version=22",
                        "upload_expected_schema_version=23")
    # Upload samples are required to be the new current schema. Download fixtures stay old.
    text = text.replace("make_valid_database_bytes(22)", "make_valid_database_bytes(23)")
    text = text.replace(
        "def test_upload_rejects_schema_v19_v20_and_v21(self):",
        "def test_upload_rejects_schema_v19_v20_v21_and_v22(self):",
    )
    text = text.replace("for version in (19, 20, 21):",
                        "for version in (19, 20, 21, 22):")
    text = text.replace(
        "def test_upload_accepts_schema_v22(self):",
        "def test_upload_accepts_schema_v23(self):",
    )
    text = text.replace("snapshot-v22.db", "snapshot-v23.db")
    text = text.replace('result["schema_version"], 22', 'result["schema_version"], 23')
    return text

def patch_lifecycle(text: str) -> str:
    text = text.replace("expected_schema_version=22", "expected_schema_version=23")
    text = text.replace("current_schema_version=22", "current_schema_version=23")
    text = text.replace(
        "def test_remote_v18_database_is_migrated_to_v22(self):",
        "def test_remote_v18_database_is_migrated_to_v23(self):",
    )
    text = text.replace(
        "def test_remote_v20_database_migrates_to_v22_with_calendar_history(self):",
        "def test_remote_v20_database_migrates_to_v23_with_calendar_history(self):",
    )
    return text

def patch_workflow(text: str) -> str:
    return text.replace("upload_expected_schema_version=22",
                        "upload_expected_schema_version=23")

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    for relative in FILES:
        path = ROOT / relative
        if not path.is_file():
            fail(f"missing target file: {relative}")
        data = path.read_bytes()
        before[path] = data
        after[path] = data.decode("utf-8")

    for path in list(after):
        relative = path.relative_to(ROOT).as_posix()
        if relative.endswith("test_market_storage.py"):
            after[path] = patch_market_storage(after[path])
        elif relative.endswith("test_storage_integration.py"):
            after[path] = patch_integration(after[path])
        elif relative.endswith("test_database_backend.py"):
            after[path] = patch_backend(after[path])
        elif relative.endswith("test_database_lifecycle.py"):
            after[path] = patch_lifecycle(after[path])
        elif relative.endswith("test_workflow_context.py"):
            after[path] = patch_workflow(after[path])

    # Fail closed if any expected v23 upload target was not advanced.
    backend = after[ROOT / FILES[2]]
    workflow = after[ROOT / FILES[4]]
    lifecycle = after[ROOT / FILES[3]]
    if "upload_expected_schema_version=22" in backend + workflow:
        fail("a v22 upload target remains")
    if "current_schema_version=22" in lifecycle or "expected_schema_version=22" in lifecycle:
        fail("a v22 lifecycle current-schema expectation remains")
    if "download_allowed_schema_versions=(18, 19, 20, 21, 22)" not in backend:
        fail("backend download allowlist was unexpectedly changed")
    if "download_allowed_schema_versions=(18, 19, 20, 21, 22)" not in lifecycle:
        fail("lifecycle download allowlist was unexpectedly changed")

    print("A1 v23 test patch preflight passed. Proposed changes:")
    for path, new_text in after.items():
        old_text = before[path].decode("utf-8")
        sys.stdout.writelines(difflib.unified_diff(
            old_text.splitlines(True), new_text.splitlines(True),
            fromfile=str(path) + " (before)", tofile=str(path) + " (after)",
        ))

    if not args.apply:
        print("\nDRY RUN ONLY. No files changed. Review the diff, then rerun with --apply.")
        return 0

    backups: dict[Path, Path] = {}
    written: list[Path] = []
    try:
        for path, data in before.items():
            backup = path.with_name(path.name + ".a1_v23_tests_" + uuid.uuid4().hex[:10] + ".bak")
            with backup.open("xb") as handle:
                handle.write(data)
            backups[path] = backup
        for path, new_text in after.items():
            path.write_text(new_text, encoding="utf-8", newline="")
            written.append(path)
    except Exception:
        for path in written:
            path.write_bytes(before[path])
        raise
    print("\nA1 v23 test patch applied. Backups:")
    for path, backup in backups.items():
        print(f"  {backup}")
    print("No tests were run.")
    return 0

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"PATCH ABORTED: {exc}", file=sys.stderr)
        raise SystemExit(2)
,
        r'\\1self.assertEqual(row["timestamp_quality"], "provider")\n'
        r'\\1self.assertEqual(row["source_timestamp_epoch_ms"], MarketStorage._parse_epoch_ms(timestamp))\n'
        r'\\1self.assertEqual(row["collected_at_epoch_ms"], MarketStorage._parse_epoch_ms("2026-01-02T14:35:00+08:00"))',
        "duplicate quote epoch assertions",
    )

    tests = r'''
    def test_quote_history_orders_by_absolute_time_across_offsets(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            storage.upsert_securities([Security("600000", "浦发银行", exchange="SH")])
            storage.save_quotes([
                QuoteSnapshot(
                    code="600000", timestamp="2026-01-02T10:00:00+08:00",
                    source_timestamp="2026-01-02T10:00:00+08:00",
                    collected_at="2026-01-02T10:01:00+08:00",
                    price=10.1, source="provider_a", timestamp_quality="provider",
                ),
                QuoteSnapshot(
                    code="600000", timestamp="2026-01-02T03:00:00+00:00",
                    source_timestamp="2026-01-02T03:00:00+00:00",
                    collected_at="2026-01-02T03:01:00+00:00",
                    price=10.2, source="provider_a", timestamp_quality="provider",
                ),
            ])

            rows = storage.load_quote_history(
                "2026-01-02T01:00:00Z",
                "2026-01-02T04:00:00Z",
                codes=["600000"],
            )

            self.assertEqual(
                [row.source_timestamp for row in rows],
                ["2026-01-02T10:00:00+08:00", "2026-01-02T03:00:00+00:00"],
            )
            self.assertLess(
                rows[0].source_timestamp_epoch_ms,
                rows[1].source_timestamp_epoch_ms,
            )

    def test_quote_history_includes_start_and_end_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            storage.upsert_securities([Security("600000", "浦发银行", exchange="SH")])
            stamp = "2026-01-02T10:00:00+08:00"
            storage.save_quotes([QuoteSnapshot(
                code="600000", timestamp=stamp, source_timestamp=stamp,
                collected_at="2026-01-02T10:01:00+08:00",
                price=10.0, source="provider_a", timestamp_quality="provider",
            )])

            rows = storage.load_quote_history(
                "2026-01-02T02:00:00Z",
                "2026-01-02T02:00:00Z",
                codes=["600000"],
            )

            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].source_timestamp, stamp)

    def test_quote_history_as_of_filters_source_and_collection_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            storage.upsert_securities([Security("600000", "浦发银行", exchange="SH")])
            quotes = []
            for minute, collected_minute in ((0, 1), (1, 3), (2, 1)):
                source_time = f"2026-01-02T10:{minute:02d}:00+08:00"
                collected_time = f"2026-01-02T10:{collected_minute:02d}:30+08:00"
                quotes.append(QuoteSnapshot(
                    code="600000", timestamp=source_time,
                    source_timestamp=source_time, collected_at=collected_time,
                    price=10.0 + minute, source="provider_a",
                    timestamp_quality="provider",
                ))
            storage.save_quotes(quotes)

            rows = storage.load_quote_history(
                "2026-01-02T09:59:00+08:00",
                "2026-01-02T10:03:00+08:00",
                codes=["600000"],
                as_of="2026-01-02T10:02:00+08:00",
            )

            self.assertEqual(
                [row.source_timestamp for row in rows],
                [
                    "2026-01-02T10:00:00+08:00",
                    "2026-01-02T10:02:00+08:00",
                ],
            )

    def test_quote_history_excludes_unknown_collection_timezone_with_as_of(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            storage.upsert_securities([Security("600000", "浦发银行", exchange="SH")])
            storage.save_quotes([QuoteSnapshot(
                code="600000",
                timestamp="2026-01-02T10:00:00+08:00",
                source_timestamp="2026-01-02T10:00:00+08:00",
                collected_at="2026-01-02T10:01:00",
                price=10.0, source="provider_a", timestamp_quality="provider",
            )])

            without_as_of = storage.load_quote_history(
                "2026-01-02T09:00:00+08:00",
                "2026-01-02T11:00:00+08:00",
                codes=["600000"],
            )
            with_as_of = storage.load_quote_history(
                "2026-01-02T09:00:00+08:00",
                "2026-01-02T11:00:00+08:00",
                codes=["600000"],
                as_of="2026-01-02T10:02:00+08:00",
            )

            self.assertEqual(len(without_as_of), 1)
            self.assertIsNone(without_as_of[0].collected_at_epoch_ms)
            self.assertEqual(with_as_of, [])

    def test_quote_history_requires_timezone_aware_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            valid_start = "2026-01-02T09:00:00+08:00"
            valid_end = "2026-01-02T11:00:00+08:00"

            for kwargs in (
                {"start_at": "2026-01-02T09:00:00"},
                {"end_at": "2026-01-02T11:00:00"},
                {"as_of": "2026-01-02T10:00:00"},
            ):
                with self.subTest(kwargs=kwargs):
                    args = {
                        "start_at": valid_start,
                        "end_at": valid_end,
                        "codes": ["600000"],
                    }
                    args.update(kwargs)
                    with self.assertRaisesRegex(ValueError, "必须包含时区"):
                        storage.load_quote_history(**args)

    def test_quote_history_full_market_requires_per_security_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            with self.assertRaisesRegex(ValueError, "必须指定limit_per_code"):
                storage.load_quote_history(
                    "2026-01-02T09:00:00+08:00",
                    "2026-01-02T11:00:00+08:00",
                )

    def test_quote_history_limits_each_security_to_latest_n_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            storage.upsert_securities([
                Security("600000", "浦发银行", exchange="SH"),
                Security("000001", "平安银行", exchange="SZ"),
            ])
            quotes = []
            for code in ("600000", "000001"):
                for minute in range(3):
                    stamp = f"2026-01-02T10:0{minute}:00+08:00"
                    quotes.append(QuoteSnapshot(
                        code=code, timestamp=stamp, source_timestamp=stamp,
                        collected_at=f"2026-01-02T10:0{minute}:30+08:00",
                        price=10.0 + minute, source="provider_a",
                        timestamp_quality="provider",
                    ))
            storage.save_quotes(quotes)

            rows = storage.load_quote_history(
                "2026-01-02T09:00:00+08:00",
                "2026-01-02T11:00:00+08:00",
                limit_per_code=2,
            )

            self.assertEqual(len(rows), 4)
            for code in ("600000", "000001"):
                code_rows = [row for row in rows if row.code == code]
                self.assertEqual(len(code_rows), 2)
                self.assertEqual(
                    [row.source_timestamp[-14:-9] for row in code_rows],
                    ["10:01", "10:02"],
                )

'''
    text = once(
        text,
        r"    def test_radar_result_store_accepts_scheduled_after_market_storage_init\(",
        tests + "    def test_radar_result_store_accepts_scheduled_after_market_storage_init(",
        "insert quote history tests",
    )
    return text

def patch_integration(text: str) -> str:
    text = text.replace('self.assertEqual(version, "22")',
                        'self.assertEqual(version, "23")')
    # Assert the new nullable epoch columns exist on a freshly initialized database.
    text = once(
        text,
        r'(    def test_schema_initialization_is_idempotent\(self\):.*?self\.assertEqual\(version, "23"\))',
        r'\1\n            columns = {\n                row[1] for row in connection.execute("PRAGMA table_info(market_snapshots)")\n            }\n            self.assertIn("source_timestamp_epoch_ms", columns)\n            self.assertIn("collected_at_epoch_ms", columns)',
        "schema idempotence epoch column assertions",
        re.S,
    )
    # The legacy rebuild keeps its historical row; unknown source provenance stays NULL.
    text = once(
        text,
        r'(SELECT timestamp,price,source,collected_at,source_timestamp,timestamp_quality\n\s+FROM market_snapshots WHERE code=)',
        r'SELECT timestamp,price,source,collected_at,source_timestamp,timestamp_quality,\n                       source_timestamp_epoch_ms,collected_at_epoch_ms\n                FROM market_snapshots WHERE code=',
        "legacy row epoch select",
    )
    text = text.replace('self.assertEqual(version, "22")',
                        'self.assertEqual(version, "23")')
    anchor = '        self.assertEqual(version, "23")\n\n        # 迁移后，同一证券、同一时间戳允许不同行情源共存。'
    if anchor in text:
        text = text.replace(
            anchor,
            '        self.assertEqual(version, "23")\n'
            '        self.assertIsNone(row["source_timestamp_epoch_ms"])\n'
            '        self.assertIsNotNone(row["collected_at_epoch_ms"])\n\n'
            '        # 迁移后，同一证券、同一时间戳允许不同行情源共存。',
            1,
        )
    text = text.replace("self.assertEqual(tuple(row), (",
                        "self.assertEqual(tuple(row[:6]), (")
    text = once(
        text,
        r"    def test_legacy_snapshot_rebuild_preserves_rows_and_marks_provenance_unknown\(",
        r"""    def test_v22_quote_epoch_migration_backfills_aware_timestamps(self):
        self.storage.upsert_securities([Security("600000", "浦发银行", "SH")])
        quote = QuoteSnapshot(
            code="600000",
            timestamp="2026-11-09T14:33:00+08:00",
            source_timestamp="2026-11-09T14:33:00+08:00",
            collected_at="2026-11-09T14:33:02+08:00",
            timestamp_quality="provider",
            price=10.5,
            source="provider_a",
        )
        self.storage.save_quotes([quote])
        with self.storage.connect() as connection:
            connection.execute(
                "UPDATE market_snapshots SET source_timestamp_epoch_ms=NULL, "
                "collected_at_epoch_ms=NULL WHERE code='600000'"
            )
            connection.execute(
                "UPDATE schema_meta SET value='22' WHERE key='schema_version'"
            )

        migrated = MarketStorage(str(self.db_path))
        with migrated.connect() as connection:
            row = connection.execute(
                "SELECT source_timestamp_epoch_ms,collected_at_epoch_ms "
                "FROM market_snapshots WHERE code='600000'"
            ).fetchone()

        self.assertEqual(
            row["source_timestamp_epoch_ms"],
            MarketStorage._parse_epoch_ms(quote.source_timestamp),
        )
        self.assertEqual(
            row["collected_at_epoch_ms"],
            MarketStorage._parse_epoch_ms(quote.collected_at),
        )

    def test_legacy_snapshot_rebuild_preserves_rows_and_marks_provenance_unknown(""",
        "insert v22 epoch backfill test",
    )
    return text

def patch_backend(text: str) -> str:
    text = text.replace("upload_expected_schema_version=22",
                        "upload_expected_schema_version=23")
    # Upload samples are required to be the new current schema. Download fixtures stay old.
    text = text.replace("make_valid_database_bytes(22)", "make_valid_database_bytes(23)")
    text = text.replace(
        "def test_upload_rejects_schema_v19_v20_and_v21(self):",
        "def test_upload_rejects_schema_v19_v20_v21_and_v22(self):",
    )
    text = text.replace("for version in (19, 20, 21):",
                        "for version in (19, 20, 21, 22):")
    text = text.replace(
        "def test_upload_accepts_schema_v22(self):",
        "def test_upload_accepts_schema_v23(self):",
    )
    text = text.replace("snapshot-v22.db", "snapshot-v23.db")
    text = text.replace('result["schema_version"], 22', 'result["schema_version"], 23')
    return text

def patch_lifecycle(text: str) -> str:
    text = text.replace("expected_schema_version=22", "expected_schema_version=23")
    text = text.replace("current_schema_version=22", "current_schema_version=23")
    text = text.replace(
        "def test_remote_v18_database_is_migrated_to_v22(self):",
        "def test_remote_v18_database_is_migrated_to_v23(self):",
    )
    text = text.replace(
        "def test_remote_v20_database_migrates_to_v22_with_calendar_history(self):",
        "def test_remote_v20_database_migrates_to_v23_with_calendar_history(self):",
    )
    return text

def patch_workflow(text: str) -> str:
    return text.replace("upload_expected_schema_version=22",
                        "upload_expected_schema_version=23")

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    for relative in FILES:
        path = ROOT / relative
        if not path.is_file():
            fail(f"missing target file: {relative}")
        data = path.read_bytes()
        before[path] = data
        after[path] = data.decode("utf-8")

    for path in list(after):
        relative = path.relative_to(ROOT).as_posix()
        if relative.endswith("test_market_storage.py"):
            after[path] = patch_market_storage(after[path])
        elif relative.endswith("test_storage_integration.py"):
            after[path] = patch_integration(after[path])
        elif relative.endswith("test_database_backend.py"):
            after[path] = patch_backend(after[path])
        elif relative.endswith("test_database_lifecycle.py"):
            after[path] = patch_lifecycle(after[path])
        elif relative.endswith("test_workflow_context.py"):
            after[path] = patch_workflow(after[path])

    # Fail closed if any expected v23 upload target was not advanced.
    backend = after[ROOT / FILES[2]]
    workflow = after[ROOT / FILES[4]]
    lifecycle = after[ROOT / FILES[3]]
    if "upload_expected_schema_version=22" in backend + workflow:
        fail("a v22 upload target remains")
    if "current_schema_version=22" in lifecycle or "expected_schema_version=22" in lifecycle:
        fail("a v22 lifecycle current-schema expectation remains")
    if "download_allowed_schema_versions=(18, 19, 20, 21, 22)" not in backend:
        fail("backend download allowlist was unexpectedly changed")
    if "download_allowed_schema_versions=(18, 19, 20, 21, 22)" not in lifecycle:
        fail("lifecycle download allowlist was unexpectedly changed")

    print("A1 v23 test patch preflight passed. Proposed changes:")
    for path, new_text in after.items():
        old_text = before[path].decode("utf-8")
        sys.stdout.writelines(difflib.unified_diff(
            old_text.splitlines(True), new_text.splitlines(True),
            fromfile=str(path) + " (before)", tofile=str(path) + " (after)",
        ))

    if not args.apply:
        print("\nDRY RUN ONLY. No files changed. Review the diff, then rerun with --apply.")
        return 0

    backups: dict[Path, Path] = {}
    written: list[Path] = []
    try:
        for path, data in before.items():
            backup = path.with_name(path.name + ".a1_v23_tests_" + uuid.uuid4().hex[:10] + ".bak")
            with backup.open("xb") as handle:
                handle.write(data)
            backups[path] = backup
        for path, new_text in after.items():
            path.write_text(new_text, encoding="utf-8", newline="")
            written.append(path)
    except Exception:
        for path in written:
            path.write_bytes(before[path])
        raise
    print("\nA1 v23 test patch applied. Backups:")
    for path, backup in backups.items():
        print(f"  {backup}")
    print("No tests were run.")
    return 0

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"PATCH ABORTED: {exc}", file=sys.stderr)
        raise SystemExit(2)
