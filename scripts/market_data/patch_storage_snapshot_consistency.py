from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STORAGE = ROOT / "trendradar" / "market_data" / "storage.py"
TESTS = ROOT / "tests" / "market_data" / "test_market_storage.py"
STAMP = datetime.now().strftime("%Y%m%d_%H%M%S")


def patch_storage() -> bool:
    text = STORAGE.read_text(encoding="utf-8")
    start = text.index("        results = []\n\n        for offset in range(0, len(normalized_codes), batch_size):", text.index("    def list_linked_trading_status_evidence("))
    end_marker = "\n        results.sort("
    end = text.index(end_marker, start)
    old = text[start:end]
    expected = """        results = []

        for offset in range(0, len(normalized_codes), batch_size):
            chunk = normalized_codes[offset:offset + batch_size]
            placeholders = ",".join("?" for _ in chunk)
            chunk_sql = sql.format(placeholders=placeholders)

            with self.connect() as connection:
                rows = connection.execute(chunk_sql, chunk).fetchall()

            for row in rows:
                values = dict(row)
                results.append({
                    "event": {
                        column: values[f"event__{column}"]
                        for column in event_columns
                    },
                    "relation": {
                        column: values[f"relation__{column}"]
                        for column in relation_columns
                    },
                    "candidate": {
                        column: values[f"candidate__{column}"]
                        for column in candidate_columns
                    },
                })
"""
    if old != expected:
        raise RuntimeError("storage.py 目标代码与预期不一致；未修改文件")

    replacement = """        results = []

        # Pin one SQLite read snapshot for every chunk in this batch.
        with self.connect() as connection:
            connection.execute("BEGIN")
            for offset in range(0, len(normalized_codes), batch_size):
                chunk = normalized_codes[offset:offset + batch_size]
                placeholders = ",".join("?" for _ in chunk)
                chunk_sql = sql.format(placeholders=placeholders)
                rows = connection.execute(chunk_sql, chunk).fetchall()

                for row in rows:
                    values = dict(row)
                    results.append({
                        "event": {
                            column: values[f"event__{column}"]
                            for column in event_columns
                        },
                        "relation": {
                            column: values[f"relation__{column}"]
                            for column in relation_columns
                        },
                        "candidate": {
                            column: values[f"candidate__{column}"]
                            for column in candidate_columns
                        },
                    })
"""
    backup = STORAGE.with_name(STORAGE.name + f".snapshot_consistency_{STAMP}.bak")
    shutil.copy2(STORAGE, backup)
    STORAGE.write_text(text[:start] + replacement + text[end:], encoding="utf-8", newline="")
    return True


def patch_tests() -> bool:
    text = TESTS.read_text(encoding="utf-8")
    marker = "# TEST: linked trading-status evidence batch snapshot consistency"
    if marker in text:
        print("测试补丁已存在，跳过。")
        return False

    addition = '''

# TEST: linked trading-status evidence batch snapshot consistency
class LinkedTradingStatusEvidenceSnapshotTests(unittest.TestCase):
    def test_multiple_chunks_share_one_explicit_read_transaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "snapshot.db"
            connection = sqlite3.connect(str(db_path))
            try:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute(
                    "CREATE TABLE security_lifecycle_events (" +
                    ", ".join(
                        f'"{name}" TEXT' for name in (
                            "event_id", "security_code", "event_type", "event_date",
                            "date_status", "evidence_grade", "source_title", "source_url",
                        )
                    ) + ")"
                )
                connection.execute(
                    "CREATE TABLE security_lifecycle_event_evidence (" +
                    ", ".join(
                        f'"{name}" TEXT' for name in (
                            "event_id", "candidate_id", "relation_type", "linked_at",
                        )
                    ) + ")"
                )
                candidate_columns = (
                    "candidate_id", "candidate_kind", "security_code",
                    "related_security_code", "exchange", "event_type", "action_type",
                    "relationship_type", "event_date", "date_status", "source_name",
                    "source_title", "source_url", "source_published_at",
                    "retrieved_at", "content_sha256", "evidence_excerpt",
                    "payload_json", "evidence_grade", "review_status", "reviewer",
                    "reviewed_at", "review_notes", "created_at", "updated_at",
                )
                connection.execute(
                    "CREATE TABLE lifecycle_evidence_candidates (" +
                    ", ".join(f'"{name}" TEXT' for name in candidate_columns) + ")"
                )
                connection.commit()
            finally:
                connection.close()

            storage = MarketStorage.__new__(MarketStorage)
            storage.db_path = db_path
            original_connect = storage.connect
            connect_calls = []
            traced_statements = []

            from contextlib import contextmanager

            @contextmanager
            def counted_connect():
                connect_calls.append(True)
                with original_connect() as active:
                    active.set_trace_callback(traced_statements.append)
                    yield active

            storage.connect = counted_connect
            result = storage.list_linked_trading_status_evidence(
                ["000001", "000002", "000003"],
                batch_size=1,
            )

            self.assertEqual(result, [])
            self.assertEqual(len(connect_calls), 1)
            self.assertTrue(
                any(statement.strip().upper() == "BEGIN" for statement in traced_statements),
                msg=f"未观察到显式读事务，SQL轨迹：{traced_statements!r}",
            )
'''
    backup = TESTS.with_name(TESTS.name + f".snapshot_consistency_{STAMP}.bak")
    shutil.copy2(TESTS, backup)
    TESTS.write_text(text.rstrip() + addition + "\n", encoding="utf-8", newline="")
    return True


def main() -> None:
    for path in (STORAGE, TESTS):
        if not path.is_file():
            raise FileNotFoundError(path)
    changed_storage = patch_storage()
    changed_tests = patch_tests()
    print(f"storage.py patched: {changed_storage}")
    print(f"test_market_storage.py patched: {changed_tests}")
    print("仅修改授权的两个文件；备份文件保留在原目录。")


if __name__ == "__main__":
    main()
