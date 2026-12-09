#!/usr/bin/env python3
"""Apply the remote-missing fail-closed lifecycle guard and regression test.

This patch changes only:
  - trendradar/market_data/database_lifecycle.py
  - tests/market_data/test_database_lifecycle.py

It creates timestamped backups, validates exact source anchors, writes atomically,
and restores original bytes if either file update fails.
"""
from __future__ import annotations

import argparse
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path


SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = next(
    (
        candidate
        for candidate in (SCRIPT_DIR, *SCRIPT_DIR.parents)
        if (candidate / "trendradar" / "market_data").is_dir()
        and (candidate / "tests" / "market_data").is_dir()
    ),
    Path.cwd().resolve(),
)
LIFECYCLE = ROOT / "trendradar" / "market_data" / "database_lifecycle.py"
TESTS = ROOT / "tests" / "market_data" / "test_database_lifecycle.py"

OLD_LIFECYCLE = '''        if not self.backend.remote_database_exists():
            # A missing remote object is different from a remote service error.
            # Preserve an existing local database instead of replacing it.
            return self._initialize_local_database()
'''

NEW_LIFECYCLE = '''        if not self.backend.remote_database_exists():
            # Explicit remote mode must never bootstrap a missing production
            # object from a local database. Bootstrap requires a separate,
            # deliberate operation; normal scheduled runs fail closed.
            if self.storage_mode == "remote":
                raise MarketDatabaseLifecycleError(
                    "Remote database object is missing; refusing to initialize "
                    "or upload a local database"
                )

            # Auto mode retains its existing local fallback behavior.
            return self._initialize_local_database()
'''

TEST_ANCHOR = '''    def test_remote_check_failure_releases_lock(self):
'''
NEW_TEST = '''    def test_remote_mode_fails_closed_when_remote_database_is_missing(self):
        backend = FakeBackend(exists=False)

        lifecycle = MarketDatabaseLifecycle(
            self.db_path,
            backend=backend,
            storage_mode="remote",
            run_id="remote-missing-fail-closed",
        )

        with self.assertRaisesRegex(
            MarketDatabaseLifecycleError,
            "Remote database object is missing",
        ):
            lifecycle.start()

        self.assertFalse(self.db_path.exists())
        self.assertEqual(backend.download_calls, 0)
        self.assertEqual(backend.upload_calls, 0)
        self.assertFalse(lifecycle.lock_path.exists())
        self.assertFalse(lifecycle._started)

'''


def atomic_write(path: Path, data: bytes) -> None:
    temp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temp_path.write_bytes(data)
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    if not LIFECYCLE.is_file() or not TESTS.is_file():
        print("ERROR: expected source/test files were not found.")
        return 2

    original_lifecycle = LIFECYCLE.read_bytes()
    original_tests = TESTS.read_bytes()

    try:
        lifecycle_text = original_lifecycle.decode("utf-8")
        tests_text = original_tests.decode("utf-8")
    except UnicodeDecodeError:
        print("ERROR: target files are not valid UTF-8.")
        return 2

    if lifecycle_text.count(OLD_LIFECYCLE) != 1:
        print("ERROR: lifecycle patch anchor must occur exactly once.")
        return 2
    if tests_text.count(TEST_ANCHOR) != 1:
        print("ERROR: test insertion anchor must occur exactly once.")
        return 2
    if "test_remote_mode_fails_closed_when_remote_database_is_missing" in tests_text:
        print("ERROR: regression test already exists; refusing duplicate insertion.")
        return 2

    updated_lifecycle = lifecycle_text.replace(
        OLD_LIFECYCLE, NEW_LIFECYCLE, 1
    )
    updated_tests = tests_text.replace(
        TEST_ANCHOR, NEW_TEST + TEST_ANCHOR, 1
    )

    print("Preflight passed.")
    print(f"Target 1: {LIFECYCLE.relative_to(ROOT)}")
    print(f"Target 2: {TESTS.relative_to(ROOT)}")
    print("Behavior: remote missing => fail closed; auto/local unchanged.")

    if not args.apply:
        print("Dry run only. Re-run with --apply to modify the two files.")
        return 0

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_suffix = f".remote_missing_fail_closed_{stamp}_{uuid.uuid4().hex[:8]}.bak"
    backups = {
        LIFECYCLE: LIFECYCLE.with_name(LIFECYCLE.name + backup_suffix),
        TESTS: TESTS.with_name(TESTS.name + backup_suffix),
    }

    try:
        for path, backup in backups.items():
            shutil.copy2(path, backup)

        atomic_write(LIFECYCLE, updated_lifecycle.encode("utf-8"))
        atomic_write(TESTS, updated_tests.encode("utf-8"))

        # Verify exact intended changes and ensure both files remain readable.
        check_lifecycle = LIFECYCLE.read_text(encoding="utf-8")
        check_tests = TESTS.read_text(encoding="utf-8")
        if NEW_LIFECYCLE not in check_lifecycle:
            raise RuntimeError("post-write lifecycle verification failed")
        if NEW_TEST not in check_tests:
            raise RuntimeError("post-write test verification failed")

    except Exception:
        for path, backup in backups.items():
            if backup.exists():
                atomic_write(path, backup.read_bytes())
        print("ERROR: patch failed; original files restored from backups.")
        raise

    print("Patch applied successfully.")
    for path, backup in backups.items():
        print(f"Backup: {backup}")
    print("No tests were executed by this patch script.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
