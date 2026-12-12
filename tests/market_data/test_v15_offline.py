"""Offline-only V14 transition. Never contact a storage provider."""
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from scripts.market_data.audit_remote_security_master import audit_database, download_and_audit_remote
from scripts.market_data.upgrade_v14_snapshot import upgrade_snapshot
from tests.market_data.test_v15_migration import make_v14
from trendradar.market_data.database_backend import MarketDatabaseBackend, MarketDatabaseRemoteError
from trendradar.market_data.database_lifecycle import MarketDatabaseLifecycle
from trendradar.market_data.database_snapshot import (
    MarketDatabaseRestoreError, MarketDatabaseValidationError, validate_snapshot,
)
from trendradar.market_data.storage import MarketStorage


class OfflineTransitionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.old = self.root / "v14.db"
        self.new = self.root / "v15.db"
        make_v14(self.old)
        self.config = {k: "offline" for k in (
            "BUCKET_NAME", "ENDPOINT_URL", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY",
        )}

    def test_convert_then_restore_v15_offline(self):
        original = self.old.read_bytes()
        report = upgrade_snapshot(self.old, self.new)
        self.assertEqual(self.old.read_bytes(), original)
        self.assertEqual(report["radar_runs"], 2)
        self.assertEqual(report["radar_candidates"], 2)
        self.assertEqual(report["sequence"], 87)
        self.assertEqual(set(self.root.iterdir()), {self.old, self.new})
        self.assertEqual(audit_database(self.old)["schema_version"], 14)
        self.assertEqual(audit_database(self.new)["schema_version"], 15)
        client = Mock()
        client.download_file.side_effect = lambda bucket, key, path: shutil.copyfile(self.new, path)
        backend = MarketDatabaseBackend(self.config, client=client)
        lc = MarketDatabaseLifecycle(self.root / "local.db", backend=backend, storage_mode="remote")
        self.addCleanup(lc.abort)
        self.assertEqual(lc.start()["database_status"], "restored")
        with lc.storage.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM writes").fetchone()[0], 0)
            rowid = db.execute("INSERT INTO radar_runs(run_at,run_type) VALUES('now','scheduled')").lastrowid
            self.assertEqual(rowid, 88)
        lc.abort()
        client.upload_file.assert_not_called()

    def test_keep_remote_and_auto_strict_at_both_gates(self):
        for mode, expected, error in [
            ("remote", 15, MarketDatabaseRemoteError), ("auto", 15, MarketDatabaseRemoteError),
            ("remote", 14, MarketDatabaseRestoreError),
        ]:
            with self.subTest(mode=mode, expected=expected):
                client = Mock()
                client.download_file.side_effect = lambda bucket, key, path: shutil.copyfile(self.old, path)
                backend = MarketDatabaseBackend(self.config, client=client, expected_schema_version=expected)
                lc = MarketDatabaseLifecycle(self.new, backend=backend, storage_mode=mode)
                self.addCleanup(lc.abort)
                MarketStorage(str(self.new))
                previous = self.new.read_bytes()
                with self.assertRaisesRegex(error, "expected 15, got 14"):
                    lc.start()
                self.assertFalse(lc.lock_path.exists())
                self.assertEqual(previous, self.new.read_bytes())
                client.upload_file.assert_not_called()

    def test_readonly_remote_audit_requires_explicit_v15(self):
        upgrade_snapshot(self.old, self.new)
        client = Mock()
        client.download_file.side_effect = lambda bucket, key, path: shutil.copyfile(self.new, path)
        dest = self.root / "audit.db"
        with patch("trendradar.market_data.database_backend.boto3") as sdk:
            sdk.client.return_value = client
            with patch("trendradar.market_data.database_backend.BotoConfig", Mock()):
                with self.assertRaisesRegex(MarketDatabaseRemoteError, "expected 14, got 15"):
                    download_and_audit_remote(self.config, dest)
                self.assertFalse(dest.exists())
                report = download_and_audit_remote(self.config, dest, expected_schema_version=15)
        self.assertEqual(report["schema_version"], 15)
        self.assertFalse(report["write_performed"])
        client.upload_file.assert_not_called()

    def test_no_overwrite_or_inplace(self):
        self.new.write_bytes(b"keep")
        before = self.old.read_bytes()
        for dst in [self.old, self.new]:
            with self.assertRaises(FileExistsError):
                upgrade_snapshot(self.old, dst)
        self.assertEqual(self.new.read_bytes(), b"keep")
        self.assertEqual(self.old.read_bytes(), before)

    def test_sidecars_are_not_deleted_or_ignored(self):
        for name in [self.old, self.new]:
            for suffix in ("-wal", "-shm", "-journal"):
                path = Path(str(name) + suffix)
                path.write_bytes(b"sidecar")
                with self.assertRaisesRegex(ValueError, "sidecar"):
                    upgrade_snapshot(self.old, self.new)
                self.assertEqual(path.read_bytes(), b"sidecar")
                self.assertFalse(self.new.exists())
                path.unlink()

    def test_reject_wrong_versions_without_output(self):
        for version in ("13", "15", "16"):
            with closing(sqlite3.connect(self.old)) as db, db:
                db.execute("UPDATE schema_meta SET value=? WHERE key='schema_version'", (version,))
            before = self.old.read_bytes()
            with self.assertRaises(MarketDatabaseValidationError):
                upgrade_snapshot(self.old, self.new)
            self.assertEqual(before, self.old.read_bytes())
            self.assertEqual(set(self.root.iterdir()), {self.old})

    def test_unsafe_dependency_leaves_no_output(self):
        with closing(sqlite3.connect(self.old)) as db, db:
            db.execute("CREATE TABLE ext(r REFERENCES RADAR_RUNS(run_id) ON DELETE CASCADE)")
            db.execute("INSERT INTO ext VALUES(3)")
        before = self.old.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "ext"):
            upgrade_snapshot(self.old, self.new)
        self.assertEqual(before, self.old.read_bytes())
        self.assertEqual(set(self.root.iterdir()), {self.old})

    def test_reject_unexpected_data_change_on_copy(self):
        with closing(sqlite3.connect(self.old)) as db, db:
            db.execute("""CREATE TRIGGER unexpected AFTER UPDATE OF value ON schema_meta
                          BEGIN INSERT INTO writes VALUES('unexpected',3); END""")
        before = self.old.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "data changed"):
            upgrade_snapshot(self.old, self.new)
        self.assertEqual(before, self.old.read_bytes())
        self.assertFalse(self.new.exists())
        self.assertEqual(validate_snapshot(self.old, expected_schema_version=14)["status"], "valid")
