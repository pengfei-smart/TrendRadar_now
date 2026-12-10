from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TARGET = ROOT / "tests" / "market_data" / "test_market_storage.py"
MARKER = "def test_wal_writer_commit_does_not_change_existing_batch_snapshot(self):"
MAIN_BLOCK = '\nif __name__ == "__main__":\n\n    unittest.main()\n'

METHOD = r'''
    def test_wal_writer_commit_does_not_change_existing_batch_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "concurrent_snapshot.db"
            setup = sqlite3.connect(str(db_path))
            try:
                setup.execute("PRAGMA journal_mode=WAL")
                event_columns = (
                    "event_id", "security_code", "event_type", "event_date",
                    "date_status", "evidence_grade", "source_title", "source_url",
                )
                relation_columns = (
                    "event_id", "candidate_id", "relation_type", "linked_at",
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
                for table, columns in (
                    ("security_lifecycle_events", event_columns),
                    ("security_lifecycle_event_evidence", relation_columns),
                    ("lifecycle_evidence_candidates", candidate_columns),
                ):
                    setup.execute(
                        f'CREATE TABLE "{table}" (' +
                        ", ".join(f'"{name}" TEXT' for name in columns) + ")"
                    )

                def insert_evidence(connection, code, suffix):
                    event = {
                        "event_id": f"event-{suffix}",
                        "security_code": code,
                        "event_type": "trading_suspension",
                        "event_date": "2026-12-10",
                        "date_status": "confirmed",
                        "evidence_grade": "official",
                        "source_title": f"source-{suffix}",
                        "source_url": f"https://example.test/{suffix}",
                    }
                    relation = {
                        "event_id": event["event_id"],
                        "candidate_id": f"candidate-{suffix}",
                        "relation_type": "supports_procedure",
                        "linked_at": "2026-12-10T00:00:00+08:00",
                    }
                    candidate = {name: "" for name in candidate_columns}
                    candidate.update({
                        "candidate_id": relation["candidate_id"],
                        "candidate_kind": "event",
                        "security_code": code,
                        "event_type": "trading_suspension",
                        "event_date": "2026-12-10",
                        "date_status": "confirmed",
                        "source_name": "official",
                        "source_title": f"source-{suffix}",
                        "source_url": f"https://example.test/{suffix}",
                        "evidence_grade": "official",
                        "review_status": "verified",
                    })
                    for table, values in (
                        ("security_lifecycle_events", event),
                        ("security_lifecycle_event_evidence", relation),
                        ("lifecycle_evidence_candidates", candidate),
                    ):
                        names = tuple(values)
                        placeholders = ",".join("?" for _ in names)
                        connection.execute(
                            f'INSERT INTO "{table}" (' +
                            ",".join(f'"{name}"' for name in names) +
                            f") VALUES ({placeholders})",
                            tuple(values[name] for name in names),
                        )

                insert_evidence(setup, "000001", "first")
                setup.commit()
            finally:
                setup.close()

            storage = MarketStorage.__new__(MarketStorage)
            storage.db_path = db_path
            original_connect = storage.connect
            writer_committed = []

            class CursorProxy:
                def __init__(self, cursor):
                    self._cursor = cursor

                def fetchall(self):
                    rows = self._cursor.fetchall()
                    if not writer_committed:
                        writer = sqlite3.connect(str(db_path), timeout=5)
                        try:
                            writer.execute("PRAGMA busy_timeout=5000")
                            insert_evidence(writer, "000002", "concurrent")
                            writer.commit()
                            writer_committed.append(True)
                        finally:
                            writer.close()
                    return rows

            class ConnectionProxy:
                def __init__(self, connection):
                    self._connection = connection

                def execute(self, sql, parameters=()):
                    cursor = self._connection.execute(sql, parameters)
                    if sql.lstrip().upper().startswith("SELECT"):
                        return CursorProxy(cursor)
                    return cursor

            from contextlib import contextmanager

            @contextmanager
            def observed_connect():
                with original_connect() as connection:
                    yield ConnectionProxy(connection)

            storage.connect = observed_connect
            rows = storage.list_linked_trading_status_evidence(
                ["000001", "000002"],
                batch_size=1,
            )

            self.assertTrue(writer_committed, "并发写连接未成功提交")
            self.assertEqual(
                [item["event"]["security_code"] for item in rows],
                ["000001"],
                "原读事务应保持第一次 SELECT 建立的快照",
            )

            fresh = sqlite3.connect(str(db_path), timeout=5)
            try:
                visible = fresh.execute(
                    "SELECT COUNT(*) FROM security_lifecycle_events "
                    "WHERE security_code='000002'"
                ).fetchone()[0]
            finally:
                fresh.close()
            self.assertEqual(
                visible, 1,
                "独立的新连接应能看到并发写连接已经提交的数据",
            )
'''

def main() -> None:
    if not TARGET.is_file():
        raise SystemExit(f"目标文件不存在：{TARGET}")
    original = TARGET.read_text(encoding="utf-8")
    if MARKER in original:
        print("并发快照测试已存在；未修改文件。")
        return
    if "class LinkedTradingStatusEvidenceSnapshotTests" not in original:
        raise SystemExit("未找到预期测试类；拒绝修改。")
    if MAIN_BLOCK not in original:
        raise SystemExit("未找到唯一 unittest.main() 块；拒绝修改。")
    if original.count(MAIN_BLOCK) != 1:
        raise SystemExit("unittest.main() 块数量异常；拒绝修改。")

    updated = original.replace(MAIN_BLOCK, "\n", 1).rstrip() + "\n\n" + METHOD.strip("\n") + "\n\n" + MAIN_BLOCK.lstrip("\n")
    if MARKER not in updated or updated.count("if __name__ == \"__main__\":") != 1:
        raise SystemExit("补丁后预检失败；未写入文件。")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = TARGET.with_name(f"{TARGET.name}.wal_concurrency_{stamp}.bak")
    shutil.copy2(TARGET, backup)
    temp = TARGET.with_suffix(TARGET.suffix + ".tmp")
    try:
        temp.write_text(updated, encoding="utf-8", newline="\n")
        temp.replace(TARGET)
    except Exception:
        if temp.exists():
            temp.unlink()
        raise
    print(f"patched: {TARGET.relative_to(ROOT)}")
    print(f"backup: {backup.name}")
    print("仅修改 tests/market_data/test_market_storage.py；未修改其他文件。")


if __name__ == "__main__":
    main()
