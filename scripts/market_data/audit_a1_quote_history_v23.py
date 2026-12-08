#!/usr/bin/env python3
"""Strictly read-only audit of a downloaded TrendRadar schema-v23 market database.

This script never initializes MarketStorage and never invokes upload_database().
It downloads one object to a temporary directory, audits that local copy through
SQLite mode=ro + query_only, removes the database, then writes a JSON report.
"""
from __future__ import annotations

import argparse
import inspect
import json
import os
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Running a file by path puts scripts/market_data on sys.path, not the repo root.
# Add the checkout root so the project's trendradar package is importable in CI.
import sys

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from trendradar.market_data.database_backend import MarketDatabaseBackend

EXPECTED_SCHEMA_VERSION = 23
OBJECT_KEY = "market/market.db"
MIN_EPOCH_MS = 946684800000       # 2000-01-01T00:00:00Z
MAX_EPOCH_MS = 4102444800000      # 2100-01-01T00:00:00Z

REQUIRED_QUOTE_COLUMNS = {
    "snapshot_id",
    "code",
    "timestamp",
    "source_timestamp",
    "collected_at",
    "timestamp_quality",
    "source_timestamp_epoch_ms",
    "collected_at_epoch_ms",
}


def _parse_aware_epoch_ms(value: Any) -> int | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    utc = parsed.astimezone(timezone.utc)
    delta = utc - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (
        delta.days * 86400000
        + delta.seconds * 1000
        + delta.microseconds // 1000
    )


def _parse_cutoff(value: str | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("--as-of must be a valid ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("--as-of must include a timezone")
    return parsed.astimezone(timezone.utc)


def _read_schema_version(connection: sqlite3.Connection) -> int:
    row = connection.execute(
        "SELECT value FROM schema_meta WHERE key='schema_version'"
    ).fetchone()
    if row is None:
        raise ValueError("schema_meta.schema_version is missing")
    try:
        return int(row[0])
    except (TypeError, ValueError) as exc:
        raise ValueError("schema_meta.schema_version is invalid") from exc


def _require_quote_schema(connection: sqlite3.Connection) -> None:
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    if "market_snapshots" not in tables:
        raise ValueError("market_snapshots table is missing")
    columns = {
        row[1]
        for row in connection.execute("PRAGMA table_info(market_snapshots)")
    }
    missing = sorted(REQUIRED_QUOTE_COLUMNS - columns)
    if missing:
        raise ValueError(
            "market_snapshots is missing required columns: "
            + ", ".join(missing)
        )


def _audit_database(db_path: str | Path, cutoff: datetime) -> dict[str, Any]:
    path = Path(db_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError("Downloaded audit database does not exist")

    connection = sqlite3.connect(
        path.as_uri() + "?mode=ro",
        uri=True,
        timeout=30,
    )
    connection.row_factory = sqlite3.Row

    try:
        connection.execute("PRAGMA query_only=ON")
        query_only = int(connection.execute("PRAGMA query_only").fetchone()[0])
        if query_only != 1:
            raise RuntimeError("SQLite query_only could not be enabled")

        integrity_rows = connection.execute("PRAGMA integrity_check").fetchall()
        integrity_ok = (
            len(integrity_rows) == 1 and integrity_rows[0][0] == "ok"
        )
        if not integrity_ok:
            raise ValueError("SQLite integrity_check failed")

        schema_version = _read_schema_version(connection)
        if schema_version != EXPECTED_SCHEMA_VERSION:
            raise ValueError(
                f"Expected schema {EXPECTED_SCHEMA_VERSION}, got {schema_version}"
            )
        _require_quote_schema(connection)

        total_rows = int(connection.execute(
            "SELECT COUNT(*) FROM market_snapshots"
        ).fetchone()[0])
        provider_rows = int(connection.execute(
            "SELECT COUNT(*) FROM market_snapshots "
            "WHERE timestamp_quality='provider'"
        ).fetchone()[0])

        aggregate = connection.execute("""
            SELECT
                COUNT(*) AS total_rows,
                SUM(CASE WHEN timestamp_quality='provider' THEN 1 ELSE 0 END) AS provider_rows,
                SUM(CASE WHEN timestamp_quality='provider'
                          AND source_timestamp_epoch_ms IS NOT NULL THEN 1 ELSE 0 END) AS provider_source_epoch_present,
                SUM(CASE WHEN timestamp_quality='provider'
                          AND source_timestamp_epoch_ms IS NULL THEN 1 ELSE 0 END) AS provider_source_epoch_missing,
                SUM(CASE WHEN collected_at_epoch_ms IS NOT NULL THEN 1 ELSE 0 END) AS collected_epoch_present,
                SUM(CASE WHEN collected_at_epoch_ms IS NULL THEN 1 ELSE 0 END) AS collected_epoch_missing,
                SUM(CASE WHEN source_timestamp_epoch_ms IS NOT NULL
                          AND typeof(source_timestamp_epoch_ms) <> 'integer' THEN 1 ELSE 0 END) AS source_epoch_non_integer,
                SUM(CASE WHEN collected_at_epoch_ms IS NOT NULL
                          AND typeof(collected_at_epoch_ms) <> 'integer' THEN 1 ELSE 0 END) AS collected_epoch_non_integer,
                SUM(CASE WHEN source_timestamp_epoch_ms IS NOT NULL
                          AND (source_timestamp_epoch_ms < ? OR source_timestamp_epoch_ms >= ?) THEN 1 ELSE 0 END) AS source_epoch_out_of_range,
                SUM(CASE WHEN collected_at_epoch_ms IS NOT NULL
                          AND (collected_at_epoch_ms < ? OR collected_at_epoch_ms >= ?) THEN 1 ELSE 0 END) AS collected_epoch_out_of_range,
                SUM(CASE WHEN timestamp_quality <> 'provider'
                          AND source_timestamp_epoch_ms IS NOT NULL THEN 1 ELSE 0 END) AS non_provider_source_epoch_present
            FROM market_snapshots
        """, (MIN_EPOCH_MS, MAX_EPOCH_MS, MIN_EPOCH_MS, MAX_EPOCH_MS)).fetchone()

        counts = {
            key: int(aggregate[key] or 0)
            for key in aggregate.keys()
        }
        if counts["total_rows"] != total_rows or counts["provider_rows"] != provider_rows:
            raise RuntimeError("Inconsistent aggregate counts during audit")

        source_iso_aware = 0
        source_iso_naive_or_invalid = 0
        source_epoch_mismatch = 0
        collected_iso_aware = 0
        collected_iso_naive_or_invalid = 0
        collected_epoch_mismatch = 0
        source_non_utc_offset = 0
        collected_non_utc_offset = 0

        cursor = connection.execute("""
            SELECT timestamp_quality, source_timestamp, collected_at,
                   source_timestamp_epoch_ms, collected_at_epoch_ms
            FROM market_snapshots
        """)
        while True:
            batch = cursor.fetchmany(10000)
            if not batch:
                break
            for row in batch:
                source_ms = _parse_aware_epoch_ms(row["source_timestamp"])
                if row["timestamp_quality"] == "provider":
                    if source_ms is None:
                        source_iso_naive_or_invalid += 1
                    else:
                        source_iso_aware += 1
                        try:
                            parsed_source = datetime.fromisoformat(
                                row["source_timestamp"].strip().replace("Z", "+00:00")
                            )
                            if parsed_source.utcoffset().total_seconds() != 0:
                                source_non_utc_offset += 1
                        except (AttributeError, ValueError):
                            pass
                        stored = row["source_timestamp_epoch_ms"]
                        if stored is not None and (
                            isinstance(stored, bool)
                            or not isinstance(stored, int)
                            or stored != source_ms
                        ):
                            source_epoch_mismatch += 1

                collected_ms = _parse_aware_epoch_ms(row["collected_at"])
                if collected_ms is None:
                    collected_iso_naive_or_invalid += 1
                else:
                    collected_iso_aware += 1
                    try:
                        parsed_collected = datetime.fromisoformat(
                            row["collected_at"].strip().replace("Z", "+00:00")
                        )
                        if parsed_collected.utcoffset().total_seconds() != 0:
                            collected_non_utc_offset += 1
                    except (AttributeError, ValueError):
                        pass
                    stored = row["collected_at_epoch_ms"]
                    if stored is not None and (
                        isinstance(stored, bool)
                        or not isinstance(stored, int)
                        or stored != collected_ms
                    ):
                        collected_epoch_mismatch += 1

        # A lexical ISO-8601 ordering is not necessarily absolute-time ordering
        # when strings carry different UTC offsets. Count adjacent inversions.
        lexical_order_inversions = 0
        previous_epoch: int | None = None
        lexical_cursor = connection.execute("""
            SELECT source_timestamp_epoch_ms
            FROM market_snapshots
            WHERE timestamp_quality='provider'
              AND source_timestamp_epoch_ms IS NOT NULL
            ORDER BY source_timestamp COLLATE BINARY ASC, snapshot_id ASC
        """)
        while True:
            batch = lexical_cursor.fetchmany(10000)
            if not batch:
                break
            for row in batch:
                current_epoch = row[0]
                if previous_epoch is not None and current_epoch < previous_epoch:
                    lexical_order_inversions += 1
                previous_epoch = current_epoch

        cutoff_ms = int(
            (cutoff - datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds()
            * 1000
        )
        as_of = connection.execute("""
            SELECT
                SUM(CASE WHEN timestamp_quality='provider'
                          AND source_timestamp_epoch_ms IS NOT NULL
                          AND source_timestamp_epoch_ms > ? THEN 1 ELSE 0 END) AS source_after_cutoff,
                SUM(CASE WHEN timestamp_quality='provider'
                          AND source_timestamp_epoch_ms IS NOT NULL
                          AND (collected_at_epoch_ms IS NULL
                               OR collected_at_epoch_ms > ?) THEN 1 ELSE 0 END) AS excluded_by_collection_time,
                SUM(CASE WHEN timestamp_quality='provider'
                          AND source_timestamp_epoch_ms IS NOT NULL
                          AND source_timestamp_epoch_ms <= ?
                          AND collected_at_epoch_ms IS NOT NULL
                          AND collected_at_epoch_ms <= ? THEN 1 ELSE 0 END) AS rows_eligible_under_as_of,
                SUM(CASE WHEN timestamp_quality='provider'
                          AND source_timestamp_epoch_ms IS NOT NULL
                          AND source_timestamp_epoch_ms <= ?
                          AND (collected_at_epoch_ms IS NULL
                               OR collected_at_epoch_ms > ?) THEN 1 ELSE 0 END) AS source_before_but_collection_after_or_missing
            FROM market_snapshots
        """, (
            cutoff_ms, cutoff_ms, cutoff_ms, cutoff_ms,
            cutoff_ms, cutoff_ms,
        )).fetchone()

        as_of_counts = {
            key: int(as_of[key] or 0)
            for key in as_of.keys()
        }

        mismatch_total = source_epoch_mismatch + collected_epoch_mismatch
        invalid_total = (
            counts["source_epoch_non_integer"]
            + counts["collected_epoch_non_integer"]
            + counts["source_epoch_out_of_range"]
            + counts["collected_epoch_out_of_range"]
            + counts["non_provider_source_epoch_present"]
        )
        structural_status = "passed"
        quality_status = (
            "complete"
            if counts["provider_source_epoch_missing"] == 0
            and counts["collected_epoch_missing"] == 0
            else "partial"
        )

        integrity_status = (
            "passed"
            if mismatch_total == 0
            and invalid_total == 0
            and lexical_order_inversions == 0
            else "attention_required"
        )

        return {
            "status": "completed",
            "integrity_status": integrity_status,
            "quality_status": quality_status,
            "schema_version": schema_version,
            "sqlite_integrity_check": "ok",
            "quote_rows": counts,
            "iso_timestamp_validation": {
                "provider_source_iso_aware_count": source_iso_aware,
                "provider_source_iso_naive_or_invalid_count": source_iso_naive_or_invalid,
                "collected_iso_aware_count": collected_iso_aware,
                "collected_iso_naive_or_invalid_count": collected_iso_naive_or_invalid,
                "source_epoch_mismatch_count": source_epoch_mismatch,
                "collected_epoch_mismatch_count": collected_epoch_mismatch,
                "mismatch_total": mismatch_total,
                "source_non_utc_offset_count": source_non_utc_offset,
                "collected_non_utc_offset_count": collected_non_utc_offset,
            },
            "ordering_validation": {
                "lexical_iso_order_adjacent_epoch_inversions": lexical_order_inversions,
                "note": "An inversion demonstrates that lexical ISO timestamp order differs from absolute UTC order for at least one adjacent pair.",
            },
            "as_of_validation": {
                "cutoff_utc": cutoff.isoformat(),
                "cutoff_epoch_ms": cutoff_ms,
                **as_of_counts,
                "predicate": (
                    "source_timestamp_epoch_ms <= as_of AND "
                    "collected_at_epoch_ms IS NOT NULL AND "
                    "collected_at_epoch_ms <= as_of"
                ),
            },
            "assessment": {
                "epoch_mismatch_count": mismatch_total,
                "invalid_epoch_value_count": invalid_total,
                "legacy_or_unparseable_source_timestamp_count": source_iso_naive_or_invalid,
                "legacy_or_unparseable_collected_at_count": collected_iso_naive_or_invalid,
                "missing_epoch_values_are_not_imputed_by_this_audit": True,
            },
            "database_open_mode": "ro",
            "sqlite_query_only": True,
            "database_write_performed": False,
            "schema_migration_performed": False,
            "remote_upload_performed": False,
            "database_artifact_uploaded": False,
        }
    finally:
        connection.close()


def _build_backend(remote_config: dict[str, str]) -> MarketDatabaseBackend:
    """Support both the current local backend API and the older master API."""
    parameters = inspect.signature(MarketDatabaseBackend.__init__).parameters
    kwargs: dict[str, Any] = {"object_key": OBJECT_KEY}
    if "download_allowed_schema_versions" in parameters:
        kwargs["download_allowed_schema_versions"] = (EXPECTED_SCHEMA_VERSION,)
        kwargs["upload_expected_schema_version"] = EXPECTED_SCHEMA_VERSION
    elif "expected_schema_version" in parameters:
        kwargs["expected_schema_version"] = EXPECTED_SCHEMA_VERSION
    else:
        raise RuntimeError("Unsupported MarketDatabaseBackend constructor")
    return MarketDatabaseBackend(remote_config, **kwargs)


def _download_and_audit(
    remote_config: dict[str, str],
    cutoff: datetime,
) -> dict[str, Any]:
    backend = _build_backend(remote_config)
    with tempfile.TemporaryDirectory(
        prefix="trendradar-a1-v23-audit-"
    ) as temp_dir:
        database_path = Path(temp_dir) / "market.db"
        if database_path.exists():
            raise FileExistsError("Temporary audit database path unexpectedly exists")
        download_result = backend.download_database(database_path)
        report = _audit_database(database_path, cutoff)
        report["remote_download"] = {
            "status": download_result.get("status", "success"),
            "object_key": OBJECT_KEY,
            "schema_version": download_result.get("schema_version"),
            "size_bytes": download_result.get("size_bytes"),
        }
    # TemporaryDirectory has removed the downloaded database at this point.
    report["remote_download_performed"] = True
    report["remote_upload_performed"] = False
    report["database_artifact_uploaded"] = False
    return report


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read-only audit of A1 schema-v23 quote history"
    )
    parser.add_argument("--remote", action="store_true", required=True)
    parser.add_argument("--report", required=True)
    parser.add_argument(
        "--as-of",
        help="Optional timezone-aware ISO-8601 cutoff; defaults to current UTC time",
    )
    args = parser.parse_args()

    required_env = {
        "BUCKET_NAME": "S3_BUCKET_NAME",
        "ENDPOINT_URL": "S3_ENDPOINT_URL",
        "ACCESS_KEY_ID": "S3_ACCESS_KEY_ID",
        "SECRET_ACCESS_KEY": "S3_SECRET_ACCESS_KEY",
    }
    missing = [
        env_name
        for env_name in required_env.values()
        if not os.environ.get(env_name, "").strip()
    ]
    if missing:
        parser.error(
            "Remote audit configuration is incomplete; missing: "
            + ", ".join(missing)
        )

    remote_config = {
        config_name: os.environ[env_name]
        for config_name, env_name in required_env.items()
    }
    remote_config["REGION"] = os.environ.get("S3_REGION", "")

    try:
        cutoff = _parse_cutoff(args.as_of)
        report = _download_and_audit(remote_config, cutoff)
        output_path = Path(args.report).expanduser().resolve()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        failure = {
            "status": "failed",
            "error_type": type(exc).__name__,
            "database_write_performed": False,
            "schema_migration_performed": False,
            "remote_upload_performed": False,
            "database_artifact_uploaded": False,
        }
        output_path = Path(args.report).expanduser().resolve()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(failure, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(json.dumps(failure, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
