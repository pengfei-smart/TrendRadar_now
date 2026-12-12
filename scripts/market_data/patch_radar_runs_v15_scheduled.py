from __future__ import annotations
import ast
import hashlib
import re
import shutil
from pathlib import Path

ROOT = Path.cwd().resolve()
if ROOT.name != "TrendRadar_quote-diagnostics-release":
    raise SystemExit("请在 TrendRadar_quote-diagnostics-release 候选目录根目录运行。")

paths = [
    Path("trendradar/market_data/storage.py"),
    Path("trendradar/storage/market_schema.sql"),
    Path("tests/market_data/test_market_storage.py"),
    Path("tests/market_data/test_storage_integration.py"),
]
if any(not p.is_file() for p in paths):
    raise SystemExit("目标文件缺失，未修改任何文件。")
original = {p: p.read_text(encoding="utf-8") for p in paths}
storage, schema, tm, ti = (original[p] for p in paths)

def once(s, old, new, label):
    if s.count(old) != 1:
        raise RuntimeError(f"{label}: 锚点数量不是1")
    return s.replace(old, new, 1)

if "SCHEMA_VERSION = 14" not in storage:
    raise SystemExit("storage.py不是预期V14基线。")
if "CHECK (run_type IN ('snapshot','intraday','backfill','manual'))" not in schema:
    raise SystemExit("schema不是预期V14约束。")
if "def _migrate_radar_runs_scheduled" in storage:
    raise SystemExit("检测到V15迁移已存在，停止。")
if "test_v15_radar_runs_migration_preserves_history" in tm or "test_v15_radar_runs_migration_rolls_back_atomically" in ti:
    raise SystemExit("V15测试已存在，停止。")

helper = r'''
    @classmethod
    def _migrate_radar_runs_scheduled(cls, connection: sqlite3.Connection) -> None:
        """V15: allow scheduled runs without losing historical runs or candidates."""
        import re

        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='radar_runs'"
        ).fetchone()
        if row is None:
            return
        original_sql = row["sql"] or ""
        normalized = " ".join(original_sql.lower().split())
        match = re.search(
            r"check\s*\(\s*run_type\s+in\s*\(([^)]*)\)\s*\)", normalized
        )
        if match is None:
            return
        allowed = re.findall(r"'([^']+)'", match.group(1))
        if "scheduled" in allowed:
            return
        if set(allowed) != {"snapshot", "intraday", "backfill", "manual"} or len(allowed) != 4:
            raise RuntimeError("unsupported radar_runs.run_type CHECK; V15 fails closed")

        tables = {
            item["name"] for item in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        children = []
        for table in sorted(tables):
            if table.startswith("sqlite_"):
                continue
            refs = connection.execute(
                'PRAGMA foreign_key_list("' + table.replace('"', '""') + '")'
            ).fetchall()
            if any(ref["table"] == "radar_runs" for ref in refs):
                if table != "radar_candidates":
                    raise RuntimeError("unexpected radar_runs child table: " + table)
                children.append(table)
        if "radar_candidates" in tables and "radar_candidates" not in children:
            children.append("radar_candidates")

        def saved_objects(table):
            rows = connection.execute(
                "SELECT sql FROM sqlite_master WHERE tbl_name=? "
                "AND type IN ('index','trigger') AND sql IS NOT NULL ORDER BY type,name",
                (table,),
            ).fetchall()
            return [item["sql"] for item in rows if item["sql"]]

        parent_columns = [
            item["name"] for item in connection.execute('PRAGMA table_info("radar_runs")')
        ]
        parent_rows = [
            tuple(item) for item in connection.execute("SELECT * FROM radar_runs").fetchall()
        ]
        parent_objects = saved_objects("radar_runs")
        child_data = {}
        for child in children:
            ddl = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (child,)
            ).fetchone()
            if ddl is None or not ddl["sql"]:
                raise RuntimeError("cannot inspect child DDL: " + child)
            columns = [
                item["name"] for item in connection.execute(
                    'PRAGMA table_info("' + child.replace('"', '""') + '")'
                )
            ]
            child_data[child] = (
                ddl["sql"], columns,
                [tuple(item) for item in connection.execute(
                    'SELECT * FROM "' + child.replace('"', '""') + '"'
                ).fetchall()],
                saved_objects(child),
            )

        seq = 0
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'"
        ).fetchone():
            item = connection.execute(
                "SELECT seq FROM sqlite_sequence WHERE name='radar_runs'"
            ).fetchone()
            seq = int(item["seq"]) if item else 0
        max_id = max((int(item[0]) for item in parent_rows), default=0)

        # Drop child first: never let ON DELETE CASCADE erase candidate history.
        for child in children:
            connection.execute('DROP TABLE "' + child.replace('"', '""') + '"')

        new_ddl = re.sub(
            r'(?is)CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:"radar_runs"|radar_runs)\b',
            "CREATE TABLE radar_runs_v15", original_sql, count=1,
        )
        new_ddl, count = re.subn(
            r"(?is)CHECK\s*\(\s*run_type\s+IN\s*\(\s*"
            r"'snapshot'\s*,\s*'intraday'\s*,\s*'backfill'\s*,\s*'manual'\s*\)\s*\)",
            "CHECK (run_type IN ('snapshot','intraday','backfill','manual','scheduled'))",
            new_ddl, count=1,
        )
        if count != 1 or "CREATE TABLE radar_runs_v15" not in new_ddl:
            raise RuntimeError("cannot safely construct V15 radar_runs DDL")
        connection.execute(new_ddl)
        cols = ",".join('"' + c.replace('"', '""') + '"' for c in parent_columns)
        marks = ",".join("?" for _ in parent_columns)
        if parent_rows:
            connection.executemany(
                "INSERT INTO radar_runs_v15 (" + cols + ") VALUES (" + marks + ")",
                parent_rows,
            )
        connection.execute("DROP TABLE radar_runs")
        connection.execute("ALTER TABLE radar_runs_v15 RENAME TO radar_runs")
        for statement in parent_objects:
            connection.execute(statement)

        for child, (ddl, columns, rows, objects) in child_data.items():
            connection.execute(ddl)
            if rows:
                child_cols = ",".join('"' + c.replace('"', '""') + '"' for c in columns)
                child_marks = ",".join("?" for _ in columns)
                connection.executemany(
                    'INSERT INTO "' + child + '" (' + child_cols + ') VALUES (' + child_marks + ')',
                    rows,
                )
            for statement in objects:
                connection.execute(statement)

        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'"
        ).fetchone():
            current = connection.execute(
                "SELECT seq FROM sqlite_sequence WHERE name='radar_runs'"
            ).fetchone()
            desired = max(seq, max_id)
            if current is None:
                connection.execute(
                    "INSERT INTO sqlite_sequence(name,seq) VALUES('radar_runs',?)", (desired,)
                )
            elif int(current["seq"]) < desired:
                connection.execute(
                    "UPDATE sqlite_sequence SET seq=? WHERE name='radar_runs'", (desired,)
                )
        violations = connection.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise RuntimeError("V15 foreign_key_check failed: " + repr([tuple(x) for x in violations[:10]]))
'''
storage = storage.replace("SCHEMA_VERSION = 14", "SCHEMA_VERSION = 15", 1)
storage = once(storage,
    "    def _ensure_lifecycle_columns(self, connection: sqlite3.Connection) -> None:\n",
    helper + "\n    def _ensure_lifecycle_columns(self, connection: sqlite3.Connection) -> None:\n",
    "insert migration")
storage = once(storage,
    "            self._preflight_legacy_schema(connection)\n            self._migrate_snapshot_uniqueness(connection)\n",
    "            self._preflight_legacy_schema(connection)\n"
    "            self._migrate_radar_runs_scheduled(connection)\n"
    "            self._migrate_snapshot_uniqueness(connection)\n",
    "wire migration")
schema = once(schema,
    "CHECK (run_type IN ('snapshot','intraday','backfill','manual'))",
    "CHECK (run_type IN ('snapshot','intraday','backfill','manual','scheduled'))",
    "new schema check")

market_test = r'''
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
            with sqlite3.connect(db_path) as conn:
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
            with sqlite3.connect(db_path) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM radar_candidates").fetchone()[0], 1)
                self.assertEqual(conn.execute(
                    "SELECT COUNT(*) FROM radar_runs WHERE run_type='scheduled'"
                ).fetchone()[0], 1)
'''
integration_test = r'''
    def test_v15_radar_runs_migration_rolls_back_atomically(self):
        db_path = self.storage.db_path
        self.storage.upsert_securities([Security("600000", "浦发银行", "SH")])
        with self.storage.connect() as conn:
            conn.execute(
                "INSERT INTO radar_runs(run_at,run_type,status,candidate_count) VALUES(?,?,?,?)",
                ("2026-12-01T14:33:00+08:00", "manual", "success", 1),
            )
            conn.execute(
                "INSERT INTO radar_candidates(run_id,code,tier,score) VALUES(1,'600000','A',88.5)"
            )
        with sqlite3.connect(db_path) as conn:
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
            conn.commit()

        with patch.object(
            MarketStorage, "_ensure_lifecycle_columns",
            side_effect=RuntimeError("injected post-migration failure"),
        ):
            with self.assertRaisesRegex(RuntimeError, "injected post-migration failure"):
                MarketStorage(str(db_path))

        with sqlite3.connect(db_path) as conn:
            ddl = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='radar_runs'"
            ).fetchone()[0]
            run = conn.execute("SELECT run_type,status FROM radar_runs WHERE run_id=1").fetchone()
            count = conn.execute(
                "SELECT COUNT(*) FROM radar_candidates WHERE run_id=1"
            ).fetchone()[0]
            version = conn.execute(
                "SELECT value FROM schema_meta WHERE key='schema_version'"
            ).fetchone()[0]
            violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        self.assertNotIn("'scheduled'", ddl)
        self.assertEqual(tuple(run), ("manual", "success"))
        self.assertEqual(count, 1)
        self.assertEqual(version, "14")
        self.assertEqual(violations, [])
'''

anchor = '\n\nif __name__ == "__main__":'
tm = once(tm, anchor, "\n" + market_test + anchor, "append preservation test")
ti = once(ti, anchor, "\n" + integration_test + anchor, "append rollback test")
updated = dict(zip(paths, [storage, schema, tm, ti]))
for p, value in updated.items():
    if value == original[p]:
        raise RuntimeError("no-op patch: " + str(p))
for p in [paths[0], paths[2], paths[3]]:
    ast.parse(updated[p], filename=str(p))

backups = {}
try:
    for p in paths:
        backup = p.with_name(p.name + ".v15_20261212.bak")
        if backup.exists():
            raise RuntimeError("备份文件已存在，停止：" + str(backup))
        shutil.copy2(p, backup)
        backups[p] = backup
    for p, value in updated.items():
        p.write_text(value, encoding="utf-8", newline="\n")
except Exception:
    for p, value in original.items():
        p.write_text(value, encoding="utf-8", newline="\n")
    raise

print("PATCH_STATUS=applied")
print("PATCH_SCOPE=4 files; result_store.py and test_result_store.py intentionally unchanged")
for p in paths:
    print(f"{p.as_posix()} SHA256={hashlib.sha256(p.read_bytes()).hexdigest()} BACKUP={backups[p].name}")
