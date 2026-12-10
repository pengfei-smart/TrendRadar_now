from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "tests" / "market_data" / "test_market_storage.py"

TABLE_SQL = """CREATE TABLE security_lifecycle_evidence_corrections (
                    event_id TEXT,
                    evidence_type TEXT,
                    original_lifecycle_candidate_id TEXT
                )"""


def replace_once(text: str, old: str, new: str, label: str) -> str:
    count = text.count(old)
    if count != 1:
        raise RuntimeError(
            f"{label} 预检失败：期望唯一匹配，实际 {count}；未写入文件。"
        )
    return text.replace(old, new, 1)


def main() -> None:
    if not TESTS.is_file():
        raise SystemExit(
            "请将脚本放在仓库 scripts/market_data/ 目录下运行，"
            "并确认 tests/market_data/test_market_storage.py 存在。"
        )

    original = TESTS.read_text(encoding="utf-8")
    if original.count("CREATE TABLE security_lifecycle_evidence_corrections") == 2:
        print("两个快照测试夹具已包含纠错表，无需重复修改。")
        return

    first_name = "    def test_multiple_chunks_share_one_explicit_read_transaction(self):"
    second_name = "    def test_wal_writer_commit_does_not_change_existing_batch_snapshot(self):"
    correction_class = "\n\nclass LinkedTradingStatusEvidenceCorrectionTests"

    if original.count(first_name) != 1 or original.count(second_name) != 1:
        raise SystemExit("预检失败：无法唯一定位两个快照测试，未修改文件。")

    first_start = original.index(first_name)
    second_start = original.index(second_name)
    correction_start = original.find(correction_class, second_start)
    if correction_start < 0:
        raise SystemExit("预检失败：无法定位快照测试类结束位置，未修改文件。")

    first_part = original[first_start:second_start]
    second_part = original[second_start:correction_start]

    first_anchor = """                connection.commit()
            finally:
                connection.close()
"""
    first_insert = """                connection.execute(
                    "CREATE TABLE security_lifecycle_evidence_corrections ("
                    "event_id TEXT, evidence_type TEXT, "
                    "original_lifecycle_candidate_id TEXT)"
                )
                connection.commit()
            finally:
                connection.close()
"""
    first_part = replace_once(
        first_part, first_anchor, first_insert,
        "显式读事务测试夹具",
    )

    second_anchor = """                    setup.execute(
                        f'CREATE TABLE "{table}" (' +
                        ", ".join(f'"{name}" TEXT' for name in columns) + ")"
                    )

                def insert_evidence(connection, code, suffix):
"""
    second_insert = """                    setup.execute(
                        f'CREATE TABLE "{table}" (' +
                        ", ".join(f'"{name}" TEXT' for name in columns) + ")"
                    )

                setup.execute(
                    "CREATE TABLE security_lifecycle_evidence_corrections ("
                    "event_id TEXT, evidence_type TEXT, "
                    "original_lifecycle_candidate_id TEXT)"
                )

                def insert_evidence(connection, code, suffix):
"""
    second_part = replace_once(
        second_part, second_anchor, second_insert,
        "WAL 并发测试夹具",
    )

    updated = original[:first_start] + first_part + second_part + original[correction_start:]
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = TESTS.with_name(
        TESTS.name + f".correction_fixture_{timestamp}.bak"
    )
    shutil.copy2(TESTS, backup)
    try:
        TESTS.write_text(updated, encoding="utf-8", newline="\n")
    except Exception:
        shutil.copy2(backup, TESTS)
        raise

    print("test_market_storage.py patched: True")
    print(f"备份文件: {backup}")
    print("仅为两个快照测试夹具补齐 SQL 所需的最小纠错表结构。")
    print("未修改 storage.py，未执行任何 Git 操作。")


if __name__ == "__main__":
    main()
