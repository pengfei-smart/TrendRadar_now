"""V15 regression tests using disposable, populated V14 databases."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from trendradar.market_data.result_store import RadarResultStore
from trendradar.market_data.storage import MarketStorage


V14 = "CHECK (run_type IN ('snapshot','intraday','backfill','manual'))"
V15 = V14.replace("'manual'", "'manual','scheduled'")


def make_v14(path, check=V14):
    schema = Path(__file__).parents[2] / "trendradar/storage/market_schema.sql"
    ddl = schema.read_text(encoding="utf-8")
    if ddl.count(V15) != 1:
        raise AssertionError("Expected exactly one V15 run_type constraint")
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("PRAGMA foreign_keys=ON;\nBEGIN;\n" + ddl.replace(V15, check) + """
            UPDATE schema_meta SET value='14' WHERE key='schema_version';
            INSERT INTO security_master(code,name,exchange) VALUES('600000','fixture','SH');
            INSERT INTO radar_runs(run_id,run_at,run_type,notes) VALUES
                (3,'2026-01-01','manual','历史'), (12,'2026-02-01','backfill','second'),
                (87,'2026-03-01','snapshot','deleted');
            DELETE FROM radar_runs WHERE run_id=87;
            INSERT INTO radar_candidates(run_id,code,tier,score,pushed) VALUES
                (3,'600000','A',97,1), (12,'600000','B',80,0);
            CREATE INDEX test_runs ON radar_runs(notes) WHERE run_type='manual';
            CREATE INDEX test_candidates ON radar_candidates(tier,score DESC);
            CREATE TABLE writes(kind TEXT, item INTEGER);
            CREATE TRIGGER log_runs AFTER INSERT ON radar_runs BEGIN
                INSERT INTO writes VALUES('run',new.run_id);
            END;
            CREATE TRIGGER log_candidates AFTER INSERT ON radar_candidates BEGIN
                INSERT INTO writes VALUES('candidate',new.run_id);
            END;
        """)
        # The V14 initializer added these after executing the schema file.
        for name in (
            "last_trading_date", "decision_issued_date", "decision_received_date",
            "delisting_effective_date", "transfer_market_code", "transfer_market_start_date",
            "successor_security_code", "delisting_method", "lifecycle_notes",
        ):
            db.execute(f"ALTER TABLE security_master ADD COLUMN {name} TEXT")


def read_state(path):
    with closing(sqlite3.connect(path)) as db:
        return list(db.iterdump()), db.execute("PRAGMA foreign_key_check").fetchall()


class V15MigrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "old.db"
        make_v14(self.path)

    def execute(self, sql):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("PRAGMA foreign_keys=ON;\n" + sql)

    def assert_rejected_intact(self, error, pattern):
        before = read_state(self.path)
        with self.assertRaisesRegex(error, pattern):
            MarketStorage(str(self.path))
        self.assertEqual(read_state(self.path), before)

    def test_reject_cascade_from_candidate_before_ddl(self):
        self.execute("""
            CREATE TABLE detail(id INTEGER, code TEXT, FOREIGN KEY(id,code)
                REFERENCES Radar_Candidates(run_id,code) ON DELETE CASCADE);
            INSERT INTO detail VALUES(3,'600000');
        """)
        self.assert_rejected_intact(RuntimeError, "detail")

    def test_reject_mixed_case_parent_reference(self):
        self.execute("""
            CREATE TABLE other(r INTEGER REFERENCES RADAR_RUNS(run_id) ON DELETE CASCADE);
            INSERT INTO other VALUES(3);
        """)
        self.assert_rejected_intact(RuntimeError, "other")

    def test_reject_set_null_even_when_no_rows_exist(self):
        self.execute('CREATE TABLE "more history"(r REFERENCES Radar_Runs(run_id) ON DELETE SET NULL);')
        self.assert_rejected_intact(RuntimeError, "more history")

    def test_abort_on_index_recreation_and_on_child_copy(self):
        real_connect = sqlite3.connect
        for operation, target in [(sqlite3.SQLITE_CREATE_INDEX, "test_candidates"),
                                  (sqlite3.SQLITE_INSERT, "radar_candidates")]:
            with self.subTest(target=target):
                denied = []

                def authorize(action, name, *unused):
                    if action == operation and name == target:
                        denied.append(name)
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK

                def intercept(*args, **kwargs):
                    db = real_connect(*args, **kwargs)
                    db.set_authorizer(authorize)
                    return db

                before = read_state(self.path)
                with patch.object(sqlite3, "connect", intercept):
                    with self.assertRaises(sqlite3.DatabaseError):
                        MarketStorage(str(self.path))
                self.assertTrue(denied)
                self.assertEqual(read_state(self.path), before)

    def test_version_write_failure_restores_history_and_sequence(self):
        self.execute("""CREATE TRIGGER abort_version AFTER UPDATE OF value ON schema_meta
            WHEN new.value='15' BEGIN SELECT RAISE(ABORT,'version failure'); END;""")
        self.assert_rejected_intact(sqlite3.IntegrityError, "version failure")

    def test_future_and_malformed_markers_are_not_overwritten(self):
        for value in ("16", "15x", "0"):
            with self.subTest(value=value):
                self.execute(f"UPDATE schema_meta SET value='{value}' WHERE key='schema_version'")
                self.assert_rejected_intact(RuntimeError, "schema_version")

    def test_quotes_comments_and_legacy_without_check(self):
        for n, clause in enumerate([
            V14.replace("run_type", '"run_type"'),
            V14.replace("run_type", "[run_type]"),
            "/* " + V15 + " */ " + V14, "",
        ]):
            with self.subTest(clause=clause):
                path = self.root / f"variant{n}.db"
                make_v14(path, clause)
                MarketStorage(str(path))
                MarketStorage(str(path))
                with closing(sqlite3.connect(path)) as db, db:
                    self.assertEqual(db.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone(), ("15",))
                    self.assertEqual(db.execute("SELECT run_id,notes FROM radar_runs ORDER BY run_id").fetchall(),
                                     [(3, "历史"), (12, "second")])
                    self.assertEqual(db.execute("SELECT run_id,score,pushed FROM radar_candidates ORDER BY run_id").fetchall(),
                                     [(3, 97.0, 1), (12, 80.0, 0)])
                    self.assertEqual(db.execute("SELECT count(*) FROM sqlite_master WHERE name IN ('test_runs','test_candidates')").fetchone(), (2,))
                    self.assertEqual(db.execute("SELECT * FROM writes").fetchall(), [])
                    new_id = db.execute("INSERT INTO radar_runs(run_at,run_type) VALUES('now','scheduled')").lastrowid
                    self.assertEqual(new_id, 88)
                    db.execute("INSERT INTO radar_candidates(run_id,code,tier) VALUES(88,'600000','C')")
                    self.assertEqual(db.execute("SELECT * FROM writes ORDER BY rowid").fetchall(),
                                     [("run", 88), ("candidate", 88)])
                    with self.assertRaises(sqlite3.IntegrityError):
                        db.execute("INSERT INTO radar_runs(run_at,run_type) VALUES('bad','other')")
                    self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_unknown_or_conflicting_checks_fail_closed(self):
        for n, clause in enumerate([
            "CHECK (run_type <> 'scheduled')", V14 + " CHECK (run_type <> 'scheduled')",
            V15.replace("'scheduled'", "'SCHEDULED'"), V14.replace("'manual'", "'manual',42"),
        ]):
            with self.subTest(clause=clause):
                self.path = self.root / f"unsupported{n}.db"
                make_v14(self.path, clause)
                self.assert_rejected_intact(RuntimeError, "unsupported radar_runs")

    def test_invalid_legacy_row_does_not_get_dropped(self):
        self.path = self.root / "unchecked.db"
        make_v14(self.path, "")
        self.execute("UPDATE radar_runs SET run_type='unexpected' WHERE run_id=3")
        self.assert_rejected_intact(sqlite3.IntegrityError, "CHECK")

    def test_new_standalone_result_store_has_database_check(self):
        store = RadarResultStore(str(self.root / "standalone.db"))
        with store.connect() as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO radar_runs(run_at,run_type) VALUES('bad','other')")

    def test_sequence_uses_existing_high_water_and_maximum_live_id(self):
        for n, (setup, expected) in enumerate([
            ("DELETE FROM radar_runs", 88),
            ("DELETE FROM sqlite_sequence WHERE name='radar_runs'", 13),
            ("UPDATE sqlite_sequence SET seq=2 WHERE name='radar_runs'", 13),
            ("UPDATE sqlite_sequence SET seq=4294967297 WHERE name='radar_runs'", 4294967298),
        ]):
            with self.subTest(setup=setup):
                self.path = self.root / f"sequence{n}.db"
                make_v14(self.path)
                self.execute(setup)
                store = MarketStorage(str(self.path))
                with store.connect() as db:
                    run = db.execute("INSERT INTO radar_runs(run_at,run_type) VALUES('new','scheduled')")
                    self.assertEqual(run.lastrowid, expected)
                    self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_unrelated_foreign_key_failure_rolls_back_restored_objects(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("CREATE TABLE broken(code TEXT REFERENCES security_master(code))")
            db.execute("INSERT INTO broken VALUES('000000')")
        self.assert_rejected_intact(RuntimeError, "foreign_key_check")
