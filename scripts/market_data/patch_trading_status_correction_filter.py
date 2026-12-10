from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
STORAGE = ROOT / "trendradar" / "market_data" / "storage.py"
TESTS = ROOT / "tests" / "market_data" / "test_market_storage.py"

SQL_OLD = '''        " AND r.relation_type='supports_procedure'"
            " ORDER BY e.security_code,e.event_date,e.event_id,"
            " r.candidate_id"
'''
SQL_NEW = '''        " AND r.relation_type='supports_procedure'"
            " AND NOT EXISTS ("
            " SELECT 1 FROM security_lifecycle_evidence_corrections x"
            " WHERE x.event_id=e.event_id"
            " AND x.evidence_type='lifecycle'"
            " AND x.original_lifecycle_candidate_id=c.candidate_id"
            " )"
            " ORDER BY e.security_code,e.event_date,e.event_id,"
            " r.candidate_id"
'''

TEST_MARKER = '\nif __name__ == "__main__":'
TEST_CLASS = r'''

class LinkedTradingStatusEvidenceCorrectionTests(unittest.TestCase):
    def test_corrected_evidence_chain_is_excluded_from_linked_status_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "correction-filter.db"))
            base = {
                "candidate_kind": "event",
                "exchange": "SZ",
                "event_type": "trading_suspension",
                "event_date": "2026-12-10",
                "date_status": "confirmed",
                "source_name": "test official source",
                "source_title": "official trading status notice",
                "source_url": "https://example.org/trading-status",
                "source_published_at": "2026-12-10T08:00:00+08:00",
                "retrieved_at": "2026-12-10T08:05:00+08:00",
                "evidence_excerpt": "official trading status evidence",
                "payload_json": {},
                "evidence_grade": "official",
            }
            candidates = []
            for candidate_id, code, digest in (
                ("status-a", "000765", "a"),
                ("status-b", "000765", "b"),
                ("status-c", "000765", "c"),
                ("status-independent", "000766", "d"),
            ):
                candidates.append(dict(
                    base,
                    candidate_id=candidate_id,
                    security_code=code,
                    content_sha256=digest * 64,
                ))
            storage.save_lifecycle_evidence_candidates(candidates)

            for candidate_id in (
                "status-a", "status-b", "status-c", "status-independent",
            ):
                storage.review_lifecycle_evidence_candidate(
                    candidate_id,
                    review_status="verified",
                    reviewer="correction-filter-test",
                    reviewed_at="2026-12-10T08:10:00+08:00",
                )

            storage.save_security_lifecycle_events([
                {
                    "event_id": "status-correction-event",
                    "security_code": "000765",
                    "exchange": "SZ",
                    "event_type": "trading_suspension",
                    "event_date": "2026-12-10",
                    "date_status": "confirmed",
                    "evidence_grade": "official",
                },
                {
                    "event_id": "status-independent-event",
                    "security_code": "000766",
                    "exchange": "SZ",
                    "event_type": "trading_suspension",
                    "event_date": "2026-12-10",
                    "date_status": "confirmed",
                    "evidence_grade": "official",
                },
            ])

            with storage.connect() as connection:
                connection.executemany(
                    """
                    INSERT INTO security_lifecycle_event_evidence
                        (event_id, candidate_id, relation_type)
                    VALUES (?, ?, 'supports_procedure')
                    """,
                    [
                        ("status-correction-event", "status-a"),
                        ("status-correction-event", "status-b"),
                        ("status-correction-event", "status-c"),
                        ("status-independent-event", "status-independent"),
                    ],
                )

            storage.correct_security_lifecycle_event_evidence(
                event_id="status-correction-event",
                original_candidate_id="status-a",
                replacement_candidate_id="status-b",
                correction_reason="测试：A由B替代",
                reviewer="correction-filter-test",
            )
            storage.correct_security_lifecycle_event_evidence(
                event_id="status-correction-event",
                original_candidate_id="status-b",
                replacement_candidate_id="status-c",
                correction_reason="测试：B由C替代",
                reviewer="correction-filter-test",
            )

            rows = storage.list_linked_trading_status_evidence(
                ["000765", "000766"],
                batch_size=1,
            )
            actual = {
                (row["event"]["event_id"], row["candidate"]["candidate_id"])
                for row in rows
            }
            self.assertEqual(
                actual,
                {
                    ("status-correction-event", "status-c"),
                    ("status-independent-event", "status-independent"),
                },
            )
'''


def main() -> None:
    if not STORAGE.is_file() or not TESTS.is_file():
        raise SystemExit(
            "请将脚本放在仓库 scripts/market_data/ 目录下运行，"
            "并确认两个目标文件存在。"
        )

    storage_text = STORAGE.read_text(encoding="utf-8")
    tests_text = TESTS.read_text(encoding="utf-8")

    if SQL_NEW in storage_text and "class LinkedTradingStatusEvidenceCorrectionTests" in tests_text:
        print("补丁已经完整应用，无需重复修改。")
        return

    if storage_text.count(SQL_OLD) != 1:
        raise SystemExit(
            "预检失败：storage.py 中待替换 SQL 片段不是唯一匹配，未修改文件。"
        )

    if "class LinkedTradingStatusEvidenceCorrectionTests" in tests_text:
        raise SystemExit(
            "预检失败：测试类已存在，但 SQL 补丁未完整应用；未修改文件。"
        )

    if tests_text.count(TEST_MARKER) != 1:
        raise SystemExit(
            "预检失败：测试文件 main guard 不是唯一匹配，未修改文件。"
        )

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    storage_backup = STORAGE.with_name(
        STORAGE.name + f".trading_status_correction_{timestamp}.bak"
    )
    tests_backup = TESTS.with_name(
        TESTS.name + f".trading_status_correction_{timestamp}.bak"
    )

    shutil.copy2(STORAGE, storage_backup)
    shutil.copy2(TESTS, tests_backup)

    try:
        STORAGE.write_text(
            storage_text.replace(SQL_OLD, SQL_NEW, 1),
            encoding="utf-8",
            newline="\n",
        )
        TESTS.write_text(
            tests_text.replace(TEST_MARKER, TEST_CLASS + TEST_MARKER, 1),
            encoding="utf-8",
            newline="\n",
        )
    except Exception:
        shutil.copy2(storage_backup, STORAGE)
        shutil.copy2(tests_backup, TESTS)
        raise

    print("storage.py patched: True")
    print("test_market_storage.py patched: True")
    print(f"备份文件: {storage_backup}")
    print(f"备份文件: {tests_backup}")
    print("仅修改授权的两个目标文件；未执行任何 Git 操作。")


if __name__ == "__main__":
    main()
