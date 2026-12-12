from contextlib import closing
# 本文件测试市场数据库schema版本、主数据UPSERT、事件幂等和多行情源唯一约束，属于数据库详细设计阶段。
"""SQLite market storage tests."""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from trendradar.market_data.storage import MarketStorage
from trendradar.market_data.models import MarketEvent, Security, QuoteSnapshot


class MarketStorageTests(unittest.TestCase):

    def test_event_review_schema_v15_is_created_and_append_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            storage.save_events([MarketEvent("review-event", "test", "审查事件", "2026-11-18")])
            with storage.connect() as connection:
                version = connection.execute(
                    "SELECT value FROM schema_meta WHERE key='schema_version'"
                ).fetchone()[0]
                self.assertEqual(version, "15")
                expected = {
                    "event_review_runs", "event_review_evidence",
                    "event_reviewer_assessments", "event_review_adjudications",
                    "event_review_quality_results", "event_review_model_usage",
                    "event_review_model_pricing",
                }
                actual = {
                    row[0] for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                self.assertTrue(expected.issubset(actual))
                connection.execute(
                    """INSERT INTO event_review_runs
                    (review_run_id,event_id,run_status,board_status,started_at)
                    VALUES('run-1','review-event','running','incomplete','2026-11-18T09:00:00+08:00')"""
                )
                connection.execute(
                    """INSERT INTO event_review_runs
                    (review_run_id,event_id,run_status,board_status,started_at)
                    VALUES('run-2','review-event','running','incomplete','2026-11-18T10:00:00+08:00')"""
                )
                self.assertEqual(connection.execute(
                    "SELECT COUNT(*) FROM event_review_runs WHERE event_id='review-event'"
                ).fetchone()[0], 2)
                connection.execute(
                    """INSERT INTO event_review_model_usage
                    (review_run_id,event_id,reviewer_role,request_status,usage_complete,
                     call_started_at,call_completed_at)
                    VALUES('run-1','review-event','fact_checker','error',0,
                           '2026-11-18T09:00:01+00:00','2026-11-18T09:00:02+00:00')"""
                )
                with self.assertRaisesRegex(Exception, "append-only"):
                    connection.execute(
                        "UPDATE event_review_model_usage SET request_status='success' "
                        "WHERE review_run_id='run-1'"
                    )
                with self.assertRaisesRegex(Exception, "append-only"):
                    connection.execute(
                        "DELETE FROM event_review_model_usage WHERE review_run_id='run-1'"
                    )
                with self.assertRaisesRegex(Exception, "append-only"):
                    connection.execute(
                        "UPDATE event_review_runs SET run_status='failed' WHERE review_run_id='run-1'"
                    )
                with self.assertRaisesRegex(Exception, "append-only"):
                    connection.execute(
                        "DELETE FROM event_review_runs WHERE review_run_id='run-1'"
                    )

    def test_event_review_schema_enforces_role_and_foreign_key_constraints(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            storage.save_events([MarketEvent("review-event", "test", "审查事件", "2026-11-18")])
            with storage.connect() as connection:
                connection.execute(
                    """INSERT INTO event_review_runs
                    (review_run_id,event_id,run_status,board_status,started_at)
                    VALUES('run-1','review-event','running','incomplete','2026-11-18T09:00:00+08:00')"""
                )
                with self.assertRaises(Exception):
                    connection.execute(
                        """INSERT INTO event_reviewer_assessments
                        (review_run_id,reviewer_role,event_id,recommendation,completion_status,
                         dimension_scores_json,dimension_rationales_json,evidence_ids_json,
                         confidence,summary)
                        VALUES('run-1','chief_reviewer','review-event','support','complete',
                               '{}','{}','[]',0.5,'invalid role')"""
                    )
                with self.assertRaises(Exception):
                    connection.execute(
                        """INSERT INTO event_review_runs
                        (review_run_id,event_id,run_status,board_status,started_at)
                        VALUES('orphan-run','missing-event','running','incomplete','2026-11-18T09:00:00+08:00')"""
                    )


    def test_lifecycle_evidence_candidates_require_review_and_never_auto_promote(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            candidate = {
                "candidate_id": "cand-000765-delisting",
                "candidate_kind": "event",
                "security_code": "000765",
                "exchange": "SZ",
                "event_type": "delisting_effective",
                "event_date": "2001-09-28",
                "date_status": "unknown",
                "source_name": "exchange_archive",
                "source_title": "历史终止上市线索",
                "source_url": "https://example.org/notice/000765",
                "retrieved_at": "2026-11-12T21:00:00+08:00",
                "content_sha256": "a" * 64,
                "evidence_excerpt": "仅用于候选线索测试",
                "payload_json": {"raw_date_text": "2001年9月"},
                "evidence_grade": "unverified",
            }
            self.assertEqual(storage.save_lifecycle_evidence_candidates([candidate]), 1)
            row = storage.list_lifecycle_evidence_candidates(
                review_status="pending", security_code="000765"
            )[0]
            self.assertEqual(row["review_status"], "pending")
            self.assertEqual(row["payload_json"], '{"raw_date_text": "2001年9月"}')
            with storage.connect() as connection:
                self.assertEqual(connection.execute(
                    "SELECT COUNT(*) FROM security_lifecycle_events"
                ).fetchone()[0], 0)
            storage.review_lifecycle_evidence_candidate(
                candidate["candidate_id"], review_status="verified",
                reviewer="tester", reviewed_at="2026-11-12T21:10:00+08:00",
                review_notes="测试审核通过，但不自动入正式表",
            )
            self.assertEqual(storage.list_lifecycle_evidence_candidates(
                review_status="verified"
            )[0]["candidate_id"], candidate["candidate_id"])
            changed = dict(candidate, content_sha256="b" * 64)
            storage.save_lifecycle_evidence_candidates([changed])
            refreshed = storage.list_lifecycle_evidence_candidates()[0]
            self.assertEqual(refreshed["review_status"], "pending")
            self.assertEqual(refreshed["reviewer"], "")
            with storage.connect() as connection:
                self.assertEqual(connection.execute(
                    "SELECT COUNT(*) FROM security_lifecycle_events"
                ).fetchone()[0], 0)

    def test_unresolved_lifecycle_candidate_without_security_code_persists(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            candidate = {
                "candidate_id": "neeq-no-code-delisting-risk",
                "candidate_kind": "event",
                "security_code": "",
                "exchange": "NEEQ",
                "event_type": "delisting_arrangement_period",
                "date_status": "unknown",
                "source_name": "全国中小企业股份转让系统",
                "source_title": "券商风险提示公告",
                "source_url": "https://www.neeq.com.cn/disclosure/notice/no-code",
                "retrieved_at": "2026-11-13T10:00:00+08:00",
                "content_sha256": "d" * 64,
                "evidence_excerpt": "北京华创搜了科技股份有限公司股票进入摘牌整理期",
                "payload_json": {
                    "identity_resolution_status": "unresolved",
                    "identity_resolution_reason": "security_code_not_found_in_document",
                    "company_name_candidates": ["北京华创搜了科技股份有限公司"],
                },
                "evidence_grade": "official",
            }
            self.assertEqual(storage.save_lifecycle_evidence_candidates([candidate]), 1)
            rows = storage.list_lifecycle_evidence_candidates(
                review_status="pending", candidate_kind="event",
            )
            row = next(item for item in rows if item["candidate_id"] == candidate["candidate_id"])
            self.assertEqual(row["security_code"], "")
            self.assertEqual(row["exchange"], "NEEQ")
            self.assertEqual(row["review_status"], "pending")
            self.assertEqual(row["date_status"], "unknown")
            self.assertIn("北京华创搜了科技股份有限公司", row["payload_json"])
            with storage.connect() as connection:
                self.assertEqual(connection.execute(
                    "SELECT COUNT(*) FROM security_lifecycle_events"
                ).fetchone()[0], 0)

    def test_lifecycle_candidate_rejects_bad_hash_json_and_missing_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            base = {
                "candidate_id": "bad-candidate", "candidate_kind": "event",
                "source_name": "test", "source_title": "test",
                "source_url": "https://example.org", "retrieved_at": "2026-11-12T00:00:00+08:00",
                "content_sha256": "not-a-hash",
            }
            with self.assertRaises(ValueError):
                storage.save_lifecycle_evidence_candidates([base])
            base["content_sha256"] = "c" * 64
            base["payload_json"] = "{invalid"
            with self.assertRaises(ValueError):
                storage.save_lifecycle_evidence_candidates([base])
            with self.assertRaises(ValueError):
                storage.review_lifecycle_evidence_candidate(
                    "missing", review_status="verified", reviewer="tester",
                    reviewed_at="2026-11-12T21:00:00+08:00",
                )


    def test_load_industry_sectors_returns_provider_industry_hierarchy(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            with storage.connect() as connection:
                connection.executemany(
                    """INSERT INTO sector_master
                    (sector_code,sector_name,sector_type,parent_sector_code,provider)
                    VALUES(?,?,?,?,?)""",
                    [
                        ("SW1:801010", "农林牧渔", "industry", "", "akshare_sw"),
                        ("SW2:801017", "养殖业", "industry", "SW1:801010", "akshare_sw"),
                        ("concept:pet", "宠物经济", "concept", "", "akshare_sw"),
                        ("OTHER:801017", "其他养殖业", "industry", "", "other_provider"),
                    ],
                )

            sectors = storage.load_industry_sectors()
            self.assertEqual(
                sectors,
                [
                    {
                        "sector_code": "SW1:801010",
                        "sector_name": "农林牧渔",
                        "parent_sector_code": "",
                    },
                    {
                        "sector_code": "SW2:801017",
                        "sector_name": "养殖业",
                        "parent_sector_code": "SW1:801010",
                    },
                ],
            )

    def test_load_securities_includes_status_and_current_sector_memberships(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            storage.upsert_securities([
                Security("600000", "浦发银行", "SH", listing_status="active"),
                Security("000001", "平安银行", "SZ", listing_status="active"),
                Security("600002", "风险样本", "SH", listing_status="active", risk_flag=True),
                Security("600003", "停牌样本", "SH", listing_status="suspended"),
            ])
            with storage.connect() as connection:
                connection.executemany(
                    "INSERT INTO sector_master(sector_code,sector_name) VALUES(?,?)",
                    [("bank", "银行"), ("finance", "金融")],
                )
                connection.executemany(
                    """INSERT INTO sector_membership
                    (security_code,sector_code,valid_from,valid_to)
                    VALUES(?,?,?,?)""",
                    [
                        ("600000", "bank", "", ""),
                        ("600000", "finance", "", ""),
                        ("000001", "bank", "", "2000-01-01"),
                    ],
                )

            all_securities = storage.load_securities()
            by_code = {item.code: item for item in all_securities}
            self.assertEqual(set(by_code), {"600000", "000001", "600002", "600003"})
            self.assertEqual(by_code["600000"].sectors, ("bank", "finance"))
            self.assertEqual(by_code["000001"].sectors, ())
            self.assertEqual(by_code["600003"].listing_status, "suspended")
            self.assertTrue(by_code["600002"].risk_flag)

            eligible = storage.load_securities(eligible_only=True)
            self.assertEqual([item.code for item in eligible], ["000001", "600000"])

    def test_event_security_and_multi_source_quote_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            storage.upsert_securities([Security("600000", "浦发银行", exchange="SH")])
            storage.save_events([MarketEvent("e1", "source", "headline", "2026-01-01")])
            storage.save_events([MarketEvent("e1", "source", "headline revised", "2026-01-02")])

            timestamp = "2026-01-02T14:33:00+08:00"
            storage.save_quotes([
                QuoteSnapshot("600000", timestamp, price=10.2, change_pct=1.2, source="provider_a"),
                QuoteSnapshot("600000", timestamp, price=10.3, change_pct=1.3, source="provider_b"),
            ])
            # Same code, data time and provider is idempotent and updates values.
            storage.save_quotes([
                QuoteSnapshot("600000", timestamp, price=10.4, change_pct=1.4, source="provider_a"),
            ])

            with storage.connect() as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM market_events").fetchone()[0], 1)
                self.assertEqual(connection.execute("SELECT title FROM market_events").fetchone()[0], "headline revised")
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM market_snapshots").fetchone()[0], 2)
                self.assertEqual(
                    connection.execute(
                        "SELECT price FROM market_snapshots WHERE source='provider_a'"
                    ).fetchone()[0], 10.4
                )
                self.assertEqual(
                    connection.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[0],
                    "15",
                )
                self.assertEqual(connection.execute("PRAGMA quick_check").fetchone()[0], "ok")


    def test_mapping_evidence_persists_typed_direct_and_transmission_provenance(self):
        from trendradar.market_data.models import MappingEvidence

        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            storage.save_events([MarketEvent("mapping-event", "test", "测试新闻", "2026-01-01")])
            direct = MappingEvidence(
                target_code="SW2:801101", mapping_type="industry_keyword",
                confidence=0.70, evidence="命中GPU服务器",
                evidence_type="direct",
            )
            upstream = MappingEvidence(
                target_code="SW2:801081", mapping_type="industry_keyword",
                confidence=0.60, evidence="由计算机设备需求向上游传导",
                evidence_type="upstream", related_sector_code="SW2:801101",
                relation_evidence="服务器整机需求增加带动GPU芯片需求",
            )
            self.assertEqual(storage.save_mapping_evidence("mapping-event", [direct, upstream]), 2)
            with storage.connect() as connection:
                rows = connection.execute(
                    """SELECT target_code,evidence_type,related_sector_code,relation_evidence
                    FROM event_candidates ORDER BY target_code"""
                ).fetchall()
            self.assertEqual(
                [tuple(row) for row in rows],
                [
                    ("SW2:801081", "upstream", "SW2:801101",
                     "服务器整机需求增加带动GPU芯片需求"),
                    ("SW2:801101", "direct", "", ""),
                ],
            )
            invalid = MappingEvidence(
                target_code="SW2:801081", mapping_type="industry_keyword",
                confidence=0.6, evidence="缺少传导来源",
                evidence_type="upstream",
            )
            with self.assertRaisesRegex(ValueError, "必须提供"):
                storage.save_mapping_evidence("mapping-event", [invalid])

    def test_listing_status_snapshot_records_provenance_and_rejects_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            storage.upsert_securities([Security("600000", "浦发银行", "SH")])
            args = dict(
                source_id="sse_main_board", exchange="SH",
                board_scope="main_board_a", source_as_of="2026-11-10",
                statuses={"600000": "active"},
            )
            storage.apply_listing_status_snapshot(
                **args, fetched_at="2026-11-10T15:00:00+08:00",
                source_url="https://example.invalid/list",
            )
            with storage.connect() as connection:
                row = connection.execute(
                    "SELECT listing_status,listing_status_source,listing_status_updated_at "
                    "FROM security_master WHERE code='600000'"
                ).fetchone()
                self.assertEqual(tuple(row), ("active", "sse_main_board", "2026-11-10"))
                self.assertEqual(connection.execute(
                    "SELECT COUNT(*) FROM listing_status_evidence"
                ).fetchone()[0], 1)
            with self.assertRaises(ValueError):
                storage.apply_listing_status_snapshot(
                    **args, fetched_at="2026-11-10T14:00:00+08:00"
                )

    def test_unknown_identity_refresh_does_not_overwrite_verified_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            storage.upsert_securities([Security("600000", "浦发银行", "SH")])
            storage.apply_listing_status_snapshot(
                source_id="sse_main_board", exchange="SH",
                board_scope="main_board_a",
                fetched_at="2026-11-10T15:00:00+08:00",
                source_as_of="2026-11-10", statuses={"600000": "active"},
            )
            storage.upsert_securities([Security("600000", "浦发银行股份", "SH")])
            with storage.connect() as connection:
                row = connection.execute(
                    "SELECT name,listing_status FROM security_master WHERE code='600000'"
                ).fetchone()
                self.assertEqual(tuple(row), ("浦发银行股份", "active"))


    def test_multi_board_listing_snapshot_rolls_back_as_one_transaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            storage.upsert_securities([
                Security("600000", "浦发银行", "SH"),
                Security("000001", "平安银行", "SZ"),
            ])
            storage.apply_listing_status_snapshot(
                source_id="szse_a_share_list", exchange="SZ",
                board_scope="main_board_a",
                fetched_at="2026-11-10T15:00:00+08:00",
                source_as_of="2026-11-10", statuses={"000001": "active"},
            )
            batch = [
                {
                    "source_id": "sse_main_board_a", "exchange": "SH",
                    "board_scope": "main_board_a",
                    "fetched_at": "2026-11-10T16:00:00+08:00",
                    "source_as_of": "2026-11-10",
                    "statuses": {"600000": "active"},
                },
                {
                    "source_id": "szse_a_share_list", "exchange": "SZ",
                    "board_scope": "main_board_a",
                    "fetched_at": "2026-11-10T14:00:00+08:00",
                    "source_as_of": "2026-11-10",
                    "statuses": {"000001": "active"},
                },
            ]
            with self.assertRaises(ValueError):
                storage.apply_listing_status_snapshots(batch)
            with storage.connect() as connection:
                sh_count = connection.execute(
                    "SELECT COUNT(*) FROM listing_status_snapshots WHERE exchange='SH'"
                ).fetchone()[0]
                sh_status = connection.execute(
                    "SELECT listing_status FROM security_master WHERE code='600000'"
                ).fetchone()[0]
            self.assertEqual(sh_count, 0)
            self.assertEqual(sh_status, "unknown")


    def test_upsert_securities_rolls_back_on_batch_write_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))

            with storage.connect() as connection:
                connection.execute("""
                    CREATE TRIGGER fail_security_master_insert
                    BEFORE INSERT ON security_master
                    WHEN NEW.code = '000001'
                    BEGIN
                        SELECT RAISE(ABORT, 'injected security insert failure');
                    END
                """)

            with self.assertRaises(sqlite3.IntegrityError):
                storage.upsert_securities([
                    Security("600000", "浦发银行", "SH"),
                    Security("000001", "平安银行", "SZ"),
                ])

            with storage.connect() as connection:
                count = connection.execute(
                    "SELECT COUNT(*) FROM security_master"
                ).fetchone()[0]

            self.assertEqual(count, 0)

    def test_multi_board_listing_snapshot_rolls_back_on_database_write_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))

            storage.upsert_securities([
                Security("600000", "浦发银行", "SH"),
                Security("000001", "平安银行", "SZ"),
            ])

            with storage.connect() as connection:
                connection.execute("""
                    CREATE TRIGGER fail_sz_listing_snapshot
                    BEFORE INSERT ON listing_status_snapshots
                    WHEN NEW.exchange = 'SZ'
                    BEGIN
                        SELECT RAISE(ABORT, 'injected listing snapshot failure');
                    END
                """)

            batch = [
                {
                    "source_id": "sse_main_board_a",
                    "exchange": "SH",
                    "board_scope": "main_board_a",
                    "fetched_at": "2026-11-10T16:00:00+08:00",
                    "source_as_of": "2026-11-10",
                    "statuses": {"600000": "active"},
                },
                {
                    "source_id": "szse_main_board_a",
                    "exchange": "SZ",
                    "board_scope": "main_board_a",
                    "fetched_at": "2026-11-10T16:00:00+08:00",
                    "source_as_of": "2026-11-10",
                    "statuses": {"000001": "active"},
                },
            ]

            with self.assertRaises(sqlite3.IntegrityError):
                storage.apply_listing_status_snapshots(batch)

            with storage.connect() as connection:
                snapshot_count = connection.execute(
                    "SELECT COUNT(*) FROM listing_status_snapshots"
                ).fetchone()[0]

                evidence_count = connection.execute(
                    "SELECT COUNT(*) FROM listing_status_evidence"
                ).fetchone()[0]

                statuses = dict(connection.execute(
                    "SELECT code, listing_status FROM security_master"
                ).fetchall())

            self.assertEqual(snapshot_count, 0)
            self.assertEqual(evidence_count, 0)
            self.assertEqual(statuses["600000"], "unknown")
            self.assertEqual(statuses["000001"], "unknown")


    def test_absent_security_is_downgraded_to_unknown_not_delisted(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            storage.upsert_securities([
                Security("600000", "现行上市", "SH"),
                Security("600001", "名单缺席", "SH"),
            ])
            storage.apply_listing_status_snapshot(
                source_id="sse_main_board_a", exchange="SH",
                board_scope="main_board_a",
                fetched_at="2026-11-10T15:00:00+08:00",
                source_as_of="2026-11-10",
                statuses={"600000": "active"},
            )
            with storage.connect() as connection:
                rows = dict(connection.execute(
                    "SELECT code,listing_status FROM security_master"
                ).fetchall())
            self.assertEqual(rows["600000"], "active")
            self.assertEqual(rows["600001"], "unknown")



    def test_corporate_action_upsert_and_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            storage.save_corporate_actions([{
                "corporate_action_id": "ca-1", "action_type": "cash_tender_offer",
                "action_name": "现金要约", "status": "announced", "evidence_grade": "unverified",
            }])
            storage.save_corporate_actions([{
                "corporate_action_id": "ca-1", "action_type": "cash_tender_offer",
                "action_name": "现金要约（更新）", "status": "completed", "evidence_grade": "official",
            }])
            self.assertEqual(storage.get_corporate_action("ca-1")["status"], "completed")
            self.assertEqual(storage.list_corporate_actions(status="completed")[0]["action_name"],
                             "现金要约（更新）")
            with self.assertRaises(ValueError):
                storage.save_corporate_actions([{
                    "corporate_action_id": "bad", "action_type": "not_an_action",
                }])

    def test_lifecycle_events_and_foreign_key_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            storage.save_corporate_actions([{
                "corporate_action_id": "ca-2", "action_type": "delisted_then_relisted",
                "evidence_grade": "official",
            }])
            storage.save_security_lifecycle_events([{
                "event_id": "life-1", "security_code": "000765", "exchange": "SZ",
                # 此用例验证生命周期事件的 corporate_action 外键；实际终止事件另由证据门禁专项测试覆盖。
                "event_type": "delisting_decision", "event_date": "2020-01-01",
                "date_status": "confirmed", "evidence_grade": "official", "corporate_action_id": "ca-2",
            }])
            rows = storage.list_security_lifecycle_events(
                security_code="000765", event_type="delisting_decision"
            )
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["corporate_action_id"], "ca-2")
            with self.assertRaises(Exception):
                storage.save_security_lifecycle_events([{
                    "event_id": "life-invalid", "security_code": "000765",
                    "event_type": "delisting_decision", "corporate_action_id": "missing",
                }])
            self.assertEqual(len(storage.list_security_lifecycle_events()), 1)

    def test_relationships_support_delisted_transfer_and_relisting_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            storage.save_corporate_actions([{
                "corporate_action_id": "ca-3", "action_type": "delisted_then_relisted",
                "evidence_grade": "official",
            }])
            storage.save_security_relationships([
                {
                    "relationship_id": "rel-transfer", "corporate_action_id": "ca-3",
                    "from_security_code": "000765", "to_security_code": "400038",
                    "relationship_type": "delisted_transfer", "is_listed_successor": 0,
                    "evidence_grade": "official",
                },
                {
                    "relationship_id": "rel-relist", "corporate_action_id": "ca-3",
                    "from_security_code": "000765", "to_security_code": "001267",
                    "relationship_type": "delisted_then_relisted", "is_listed_successor": 1,
                    "evidence_grade": "official",
                },
            ])
            rows = storage.list_security_relationships(from_security_code="000765")
            self.assertEqual(len(rows), 2)
            flags = {row["to_security_code"]: row["is_listed_successor"] for row in rows}
            self.assertEqual(flags, {"400038": 0, "001267": 1})
            with self.assertRaises(ValueError):
                storage.save_security_relationships([{
                    "relationship_id": "self", "from_security_code": "000765",
                    "to_security_code": "000765", "relationship_type": "other",
                }])

    def test_cash_tender_offer_does_not_implicitly_mark_successor_and_duplicate_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))
            storage.save_corporate_actions([{
                "corporate_action_id": "ca-cash", "action_type": "cash_tender_offer",
                "evidence_grade": "official",
            }])
            storage.save_security_relationships([{
                "relationship_id": "cash-rel", "corporate_action_id": "ca-cash",
                "from_security_code": "000618", "to_security_code": "601857",
                "relationship_type": "cash_tender_offer", "is_listed_successor": 0,
                "evidence_grade": "official",
            }])
            self.assertEqual(storage.list_security_relationships(
                corporate_action_id="ca-cash"
            )[0]["is_listed_successor"], 0)
            with self.assertRaises(Exception):
                storage.save_security_relationships([{
                    "relationship_id": "cash-rel-duplicate", "corporate_action_id": "ca-cash",
                    "from_security_code": "000618", "to_security_code": "601857",
                    "relationship_type": "cash_tender_offer",
                }])
            self.assertEqual(len(storage.list_security_relationships()), 1)


    def test_data_source_registration_and_metadata_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))

            source = storage.ensure_data_source(
                "eastmoney_security_master",
                "东方财富证券主数据",
                "security_master",
                provider_url="https://example.com/master",
            )

            self.assertEqual(source["source_id"], "eastmoney_security_master")
            self.assertEqual(source["source_name"], "东方财富证券主数据")
            self.assertEqual(source["enabled"], 1)
            self.assertEqual(source["last_success_at"], "")

            storage.mark_data_source_success(
                "eastmoney_security_master",
                completed_at="2026-11-24T08:00:00+08:00",
            )

            updated = storage.ensure_data_source(
                "eastmoney_security_master",
                "东方财富证券主数据（更新）",
                "security_master",
                provider_url="https://example.com/new-master",
                priority=10,
            )

            self.assertEqual(updated["source_name"], "东方财富证券主数据（更新）")
            self.assertEqual(updated["provider_url"], "https://example.com/new-master")
            self.assertEqual(updated["priority"], 10)
            self.assertEqual(
                updated["last_success_at"],
                "2026-11-24T08:00:00+08:00",
            )


    def test_data_source_metadata_update_preserves_enabled_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))

            storage.ensure_data_source(
                "test_source",
                "测试数据源",
                "security_master",
            )

            storage.ensure_data_source(
                "test_source",
                "测试数据源（更新）",
                "security_master",
                enabled=False,
            )

            updated = storage.ensure_data_source(
                "test_source",
                "测试数据源（再次更新）",
                "security_master",
                provider_url="https://example.com",
            )

            self.assertEqual(updated["enabled"], 0)
            self.assertEqual(
                updated["source_name"],
                "测试数据源（再次更新）",
            )

            reenabled = storage.ensure_data_source(
                "test_source",
                "测试数据源",
                "security_master",
                enabled=True,
            )

            self.assertEqual(reenabled["enabled"], 1)

    def test_data_source_registration_defaults_to_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))

            source = storage.ensure_data_source(
                "new_source",
                "新数据源",
                "security_master",
            )

            self.assertEqual(source["enabled"], 1)


    def test_data_source_refresh_due_uses_success_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))

            storage.ensure_data_source(
                "exchange_listing_status",
                "交易所上市状态",
                "security_master",
            )

            self.assertTrue(
                storage.is_data_source_refresh_due(
                    "exchange_listing_status",
                    now="2026-11-24T08:00:00+08:00",
                )
            )

            storage.mark_data_source_success(
                "exchange_listing_status",
                completed_at="2026-11-24T08:00:00+08:00",
            )

            self.assertFalse(
                storage.is_data_source_refresh_due(
                    "exchange_listing_status",
                    interval_hours=24,
                    now="2026-11-25T07:59:59+08:00",
                )
            )

            self.assertTrue(
                storage.is_data_source_refresh_due(
                    "exchange_listing_status",
                    interval_hours=24,
                    now="2026-11-25T08:00:00+08:00",
                )
            )

    def test_data_source_failure_preserves_last_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))

            storage.ensure_data_source(
                "eastmoney_security_master",
                "东方财富证券主数据",
                "security_master",
            )

            storage.mark_data_source_success(
                "eastmoney_security_master",
                completed_at="2026-11-24T08:00:00+08:00",
            )

            storage.mark_data_source_failure(
                "eastmoney_security_master",
                "网络连接超时",
                failed_at="2026-11-24T09:00:00+08:00",
            )

            source = storage.get_data_source("eastmoney_security_master")

            self.assertEqual(
                source["last_success_at"],
                "2026-11-24T08:00:00+08:00",
            )
            self.assertEqual(
                source["last_failure_at"],
                "2026-11-24T09:00:00+08:00",
            )
            self.assertEqual(source["last_error"], "网络连接超时")

    def test_data_source_success_clears_error_but_preserves_failure_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))

            storage.ensure_data_source(
                "exchange_listing_status",
                "交易所上市状态",
                "security_master",
            )

            storage.mark_data_source_failure(
                "exchange_listing_status",
                "接口暂时不可用",
                failed_at="2026-11-24T08:00:00+08:00",
            )

            storage.mark_data_source_success(
                "exchange_listing_status",
                completed_at="2026-11-24T09:00:00+08:00",
            )

            source = storage.get_data_source("exchange_listing_status")

            self.assertEqual(source["last_error"], "")
            self.assertEqual(
                source["last_failure_at"],
                "2026-11-24T08:00:00+08:00",
            )
            self.assertEqual(
                source["last_success_at"],
                "2026-11-24T09:00:00+08:00",
            )

    def test_data_source_refresh_due_handles_disabled_and_missing_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))

            self.assertTrue(
                storage.is_data_source_refresh_due("not_registered")
            )

            storage.ensure_data_source(
                "disabled_source",
                "停用的数据源",
                "security_master",
                enabled=False,
            )

            # 刷新时间判断与启用状态分离；是否执行由工作流决定。
            self.assertTrue(
                storage.is_data_source_refresh_due("disabled_source")
            )

    def test_data_source_rejects_invalid_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))

            with self.assertRaises(ValueError):
                storage.ensure_data_source("", "名称", "security_master")

            with self.assertRaises(ValueError):
                storage.ensure_data_source("source", "", "security_master")

            with self.assertRaises(ValueError):
                storage.ensure_data_source("source", "名称", "invalid_type")

            with self.assertRaises(ValueError):
                storage.mark_data_source_success("not_registered")

            with self.assertRaises(ValueError):
                storage.mark_data_source_failure(
                    "not_registered",
                    "网络错误",
                )

            with self.assertRaises(TypeError):
                storage.ensure_data_source(
                    "source",
                    "名称",
                    "security_master",
                    enabled=1,
                )

            storage.ensure_data_source(
                "source",
                "名称",
                "security_master",
            )

            with self.assertRaises(ValueError):
                storage.mark_data_source_failure("source", "")

            with self.assertRaises(ValueError):
                storage.is_data_source_refresh_due(
                    "source",
                    interval_hours=0,
                )

            for invalid_value in ("24", None, True):
                with self.subTest(interval_hours=invalid_value):
                    with self.assertRaises(TypeError):
                        storage.is_data_source_refresh_due(
                            "source",
                            interval_hours=invalid_value,
                        )

            for invalid_value in (
                -1,
                float("nan"),
                float("inf"),
                float("-inf"),
            ):
                with self.subTest(interval_hours=invalid_value):
                    with self.assertRaises(ValueError):
                        storage.is_data_source_refresh_due(
                            "source",
                            interval_hours=invalid_value,
                        )

    def test_data_source_naive_timestamp_is_interpreted_as_shanghai(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = MarketStorage(str(Path(tmp) / "market.db"))

            storage.ensure_data_source(
                "test_source",
                "测试数据源",
                "security_master",
            )

            storage.mark_data_source_success(
                "test_source",
                completed_at="2026-11-24T08:00:00",
            )

            source = storage.get_data_source("test_source")

            self.assertEqual(
                source["last_success_at"],
                "2026-11-24T08:00:00+08:00",
            )


    def test_v15_radar_runs_migration_preserves_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "market.db"
            storage = MarketStorage(str(db_path))
            storage.upsert_securities([Security("600000", "浦发银行", "SH")])
            with storage.connect() as conn:
                conn.execute(
                    "INSERT INTO radar_runs(run_at,run_type,status,candidate_count) VALUES(?,?,?,?)",
                    ("2026-12-01T14:33:00+08:00", "manual", "success", 1),
                )
                conn.execute(
                    "INSERT INTO radar_candidates(run_id,code,tier,score) VALUES(1,'600000','A',88.5)"
                )

            # Build a V14 fixture with FK enforcement disabled before the transaction.
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("PRAGMA foreign_keys=OFF")
                conn.execute("BEGIN")
                ddl = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='radar_runs'"
                ).fetchone()[0]
                import re
                old = re.sub(
                    r"(?is)CHECK\s*\(\s*run_type\s+IN\s*\(\s*"
                    r"'snapshot'\s*,\s*'intraday'\s*,\s*'backfill'\s*,\s*'manual'\s*,\s*'scheduled'\s*\)\s*\)",
                    "CHECK (run_type IN ('snapshot','intraday','backfill','manual'))",
                    ddl, count=1,
                )
                self.assertNotEqual(old, ddl)
                old = re.sub(r"(?is)CREATE\s+TABLE\s+radar_runs\b",
                             "CREATE TABLE radar_runs_v14", old, count=1)
                conn.execute(old)
                cols = [row[1] for row in conn.execute("PRAGMA table_info(radar_runs)")]
                names = ",".join('"' + name + '"' for name in cols)
                conn.execute("INSERT INTO radar_runs_v14 (" + names + ") SELECT " + names + " FROM radar_runs")
                conn.execute("DROP TABLE radar_runs")
                conn.execute("ALTER TABLE radar_runs_v14 RENAME TO radar_runs")
                conn.execute("UPDATE schema_meta SET value='14' WHERE key='schema_version'")
                conn.commit()

            migrated = MarketStorage(str(db_path))
            with migrated.connect() as conn:
                prior = conn.execute(
                    "SELECT run_type,status,candidate_count FROM radar_runs WHERE run_id=1"
                ).fetchone()
                candidate = conn.execute(
                    "SELECT code,tier,score FROM radar_candidates WHERE run_id=1"
                ).fetchone()
                conn.execute(
                    "INSERT INTO radar_runs(run_at,run_type) VALUES(?,?)",
                    ("2026-12-02T08:33:00+08:00", "scheduled"),
                )
                version = conn.execute(
                    "SELECT value FROM schema_meta WHERE key='schema_version'"
                ).fetchone()[0]
                violations = conn.execute("PRAGMA foreign_key_check").fetchall()
                indexes = {row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                )}
            self.assertEqual(tuple(prior), ("manual", "success", 1))
            self.assertEqual(tuple(candidate), ("600000", "A", 88.5))
            self.assertEqual(version, "15")
            self.assertEqual(violations, [])
            self.assertIn("idx_radar_candidates_run_score", indexes)
            MarketStorage(str(db_path))
            with closing(sqlite3.connect(db_path)) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM radar_candidates").fetchone()[0], 1)
                self.assertEqual(conn.execute(
                    "SELECT COUNT(*) FROM radar_runs WHERE run_type='scheduled'"
                ).fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
