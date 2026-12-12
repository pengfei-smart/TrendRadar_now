"""Convert a closed local V14 snapshot into a NEW V15 file. No remote I/O."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile

from trendradar.market_data.database_snapshot import validate_snapshot
from trendradar.market_data.storage import MarketStorage


SIDECARS = ("-wal", "-shm", "-journal")


def _require_closed(path):
    if any(os.path.lexists(str(path) + suffix) for suffix in SIDECARS):
        raise ValueError(f"SQLite sidecar present. Use a closed standalone snapshot: {path}")


def _sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _inspect(path, version):
    validate_snapshot(path, expected_schema_version=version)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ValueError("Snapshot contains a foreign key violation")
        tables = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*'"
        )}
        if not {"radar_runs", "radar_candidates"} <= tables:
            raise ValueError("Incomplete radar history schema")
        # Fingerprint all user tables, excluding only the schema version row.
        # Order rebuilt tables by business keys, independent of physical rowids.
        summaries = {}
        for name in sorted(tables):
            order = {"radar_runs": "run_id", "radar_candidates": "run_id,code"}.get(name)
            query = 'SELECT * FROM "' + name.replace('"', '""') + '" NOT INDEXED'
            if name == "schema_meta":
                query += " WHERE key IS NOT 'schema_version'"
            if order:
                query += " ORDER BY " + order
            digest = hashlib.sha256()
            count = 0
            for row in db.execute(query):
                digest.update((repr(row) + "\n").encode("utf-8"))
                count += 1
            summaries[name] = (count, digest.hexdigest())
        objects = set(db.execute("""
            SELECT type,name,sql FROM sqlite_master WHERE type IN ('index','trigger')
            AND tbl_name IN ('radar_runs','radar_candidates') AND sql IS NOT NULL
        """))
        seq = db.execute("SELECT seq FROM sqlite_sequence WHERE name='radar_runs'").fetchall()
        if len(seq) > 1:
            raise ValueError("Ambiguous radar_runs sequence")
        high = db.execute("SELECT coalesce(max(run_id),0) FROM radar_runs").fetchone()[0]
        return summaries, objects, seq[0][0] if seq else 0, high


def upgrade_snapshot(source, destination):
    """Never migrate in place. Publish only after validation, without replacing files."""
    source = Path(source).expanduser().resolve(strict=True)
    destination = Path(destination).expanduser().absolute()
    if not source.is_file() or MarketStorage.SCHEMA_VERSION != 15:
        raise ValueError("Requires a V14 snapshot and a V15 build")
    if os.path.lexists(destination):
        raise FileExistsError(destination)
    _require_closed(source)
    _require_closed(destination)
    with tempfile.TemporaryDirectory(prefix=".v15-", dir=destination.parent) as tmp:
        staged = Path(tmp) / "market.db"
        # Never open the source with SQLite. Even a read-only WAL connection can
        # create sidecar files. Work entirely on a verified private copy.
        shutil.copyfile(source, staged)
        source_hash = _sha256(source)
        _require_closed(source)
        if _sha256(staged) != source_hash:
            raise ValueError("Source changed while copying")
        before, objects, seq, high = _inspect(staged, 14)
        MarketStorage(str(staged))
        with closing(sqlite3.connect(staged)) as db:
            # Consolidate WAL into the main file before publishing a single snapshot.
            if db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                raise RuntimeError("Could not consolidate SQLite WAL")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN")
            try:
                db.execute("INSERT INTO radar_runs(run_at,run_type) VALUES(CURRENT_TIMESTAMP,'scheduled')")
            finally:
                db.rollback()
        after, restored, new_seq, _ = _inspect(staged, 15)
        if any(after.get(name) != value for name, value in before.items()):
            raise RuntimeError("Snapshot data changed outside schema_version")
        if not objects.issubset(restored) or new_seq != max(seq, high):
            raise RuntimeError("Index, trigger or AUTOINCREMENT verification failed")
        _require_closed(staged)
        _require_closed(source)
        if _sha256(source) != source_hash:
            raise ValueError("Source changed during migration")
        result = {
            "source_sha256": source_hash, "destination_sha256": _sha256(staged),
            "source_version": 14, "destination_version": 15,
            "tables_compared": len(before), "radar_runs": after["radar_runs"][0],
            "radar_candidates": after["radar_candidates"][0], "sequence": new_seq,
            "destination": str(destination),
        }
        _require_closed(destination)
        # A same-filesystem hard link is atomic and cannot overwrite a racing writer.
        os.link(staged, destination)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Closed standalone V14 file")
    parser.add_argument("destination", type=Path, help="New path in an existing directory")
    args = parser.parse_args()
    try:
        result = upgrade_snapshot(args.source, args.destination)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        parser.exit(1, f"Upgrade refused: {exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
