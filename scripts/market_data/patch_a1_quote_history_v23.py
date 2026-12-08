#!/usr/bin/env python3
"""A1 v23 patcher for TrendRadar. Default: preflight + diff only. Use --apply to write."""
from __future__ import annotations

import argparse
import ast
import difflib
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path.cwd()
FILES = [
    "trendradar/market_data/storage.py",
    "trendradar/market_data/models.py",
    "trendradar/storage/market_schema.sql",
]
original: dict[Path, bytes] = {}
updated: dict[Path, str] = {}

def fail(message: str) -> None:
    raise RuntimeError(message)

def replace_once(text: str, pattern: str, replacement: str, label: str, flags=0) -> str:
    result, count = re.subn(pattern, replacement, text, count=1, flags=flags)
    if count != 1:
        fail(f"{label}: expected exactly one match, got {count}")
    return result

def epoch_ms(value: str) -> int | None:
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
    return delta.days * 86400000 + delta.seconds * 1000 + delta.microseconds // 1000

def patch_storage(text: str) -> str:
    protected_names = {
        "load_market_events",
        "load_event_mapping_evidence",
        "load_latest_quotes",
    }

    def protected_method_asts(source: str) -> dict[str, str]:
        tree = ast.parse(source)
        found = {
            node.name: ast.dump(node, include_attributes=False)
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name in protected_names
        }
        if set(found) != protected_names:
            fail("protected legacy methods missing or duplicated")
        return found

    protected_before = protected_method_asts(text)

    text = replace_once(
        text, r"from datetime import datetime, timedelta",
        "from datetime import datetime, timedelta, timezone",
        "storage datetime import",
    )
    text = replace_once(text, r"SCHEMA_VERSION = 22", "SCHEMA_VERSION = 23", "schema version")

    migration = r'''
    @staticmethod
    def _migrate_quote_timestamp_epochs_v23(connection: sqlite3.Connection) -> None:
        """Add UTC millisecond provenance without guessing legacy naive timestamps."""
        columns = {
            row["name"] for row in connection.execute(
                "PRAGMA table_info(market_snapshots)"
            ).fetchall()
        }
        added_source_epoch = "source_timestamp_epoch_ms" not in columns
        added_collected_epoch = "collected_at_epoch_ms" not in columns
        if added_source_epoch:
            connection.execute(
                "ALTER TABLE market_snapshots ADD COLUMN source_timestamp_epoch_ms INTEGER"
            )
        if added_collected_epoch:
            connection.execute(
                "ALTER TABLE market_snapshots ADD COLUMN collected_at_epoch_ms INTEGER"
            )
        # The migration is a one-time backfill. Do not rescan legacy rows whose
        # timezone is unknown on every subsequent database initialization.
        if not added_source_epoch and not added_collected_epoch:
            return
        rows = connection.execute(
            """SELECT snapshot_id, timestamp_quality, source_timestamp, collected_at
               FROM market_snapshots
               WHERE (timestamp_quality='provider' AND source_timestamp_epoch_ms IS NULL)
                  OR collected_at_epoch_ms IS NULL"""
        ).fetchall()
        for row in rows:
            source_ms = (
                MarketStorage._parse_epoch_ms(row["source_timestamp"])
                if row["timestamp_quality"] == "provider"
                else None
            )
            collected_ms = MarketStorage._parse_epoch_ms(row["collected_at"])
            connection.execute(
                """UPDATE market_snapshots
                   SET source_timestamp_epoch_ms=CASE
                           WHEN timestamp_quality='provider'
                           THEN COALESCE(source_timestamp_epoch_ms, ?)
                           ELSE NULL
                       END,
                       collected_at_epoch_ms=COALESCE(collected_at_epoch_ms, ?)
                   WHERE snapshot_id=?""",
                (source_ms, collected_ms, row["snapshot_id"]),
            )

    @staticmethod
    def _parse_epoch_ms(value: str) -> int | None:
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
        return delta.days * 86400000 + delta.seconds * 1000 + delta.microseconds // 1000

'''
    text = replace_once(
        text,
        r"    def _initialize\(self\) -> None:",
        migration + "    def _initialize(self) -> None:",
        "insert v23 migration methods",
    )
    text = replace_once(
        text,
        r"(self\._execute_schema_script\(connection, schema_script\)\s+self\._ensure_lifecycle_columns\(connection\))",
        r"\1\n                self._migrate_quote_timestamp_epochs_v23(connection)",
        "call v23 epoch migration",
    )

    # Provider timestamps are already validated as timezone-aware above.
    text = replace_once(
        text,
        r"        rows = \[\s*\(q\.code, q\.timestamp, q\.price, q\.change_pct, q\.turnover,\s*q\.volume_ratio, q\.source, int\(q\.delayed\), q\.collected_at,\s*q\.source_timestamp, q\.timestamp_quality\)\s*for q in quote_list\s*\]",
        """        rows = []
        for q in quote_list:
            collected_at = q.collected_at or datetime.now(timezone.utc).isoformat()
            source_ms = self._parse_epoch_ms(q.source_timestamp) if q.timestamp_quality == "provider" else None
            collected_ms = self._parse_epoch_ms(collected_at)
            rows.append((
                q.code, q.timestamp, q.price, q.change_pct, q.turnover,
                q.volume_ratio, q.source, int(q.delayed), collected_at,
                q.source_timestamp, q.timestamp_quality, source_ms, collected_ms,
            ))""",
        "save_quotes row construction",
        re.S,
    )
    text = replace_once(
        text,
        r"\(code,timestamp,price,change_pct,turnover,volume_ratio,source,delayed,\s*collected_at,source_timestamp,timestamp_quality\)\s*VALUES\(\?,\?,\?,\?,\?,\?,\?,\?,\s*COALESCE\(NULLIF\(\?,''\),CURRENT_TIMESTAMP\),\?,\?\)",
        """(code,timestamp,price,change_pct,turnover,volume_ratio,source,delayed,
                 collected_at,source_timestamp,timestamp_quality,
                 source_timestamp_epoch_ms,collected_at_epoch_ms)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        "save_quotes insert columns and values",
        re.S,
    )
    text = replace_once(
        text,
        r"                collected_at=excluded\.collected_at,\s*source_timestamp=CASE",
        """                collected_at=excluded.collected_at,
                collected_at_epoch_ms=excluded.collected_at_epoch_ms,
                source_timestamp_epoch_ms=CASE
                    WHEN excluded.timestamp_quality='provider'
                         AND excluded.source_timestamp<>''
                    THEN excluded.source_timestamp_epoch_ms
                    WHEN market_snapshots.timestamp_quality='provider'
                    THEN market_snapshots.source_timestamp_epoch_ms
                    ELSE COALESCE(
                        excluded.source_timestamp_epoch_ms,
                        market_snapshots.source_timestamp_epoch_ms
                    )
                END,
                source_timestamp=CASE""",
        "save_quotes conflict epoch update",
        re.S,
    )

    history = r'''
    def load_quote_history(
        self,
        start_at: datetime | str,
        end_at: datetime | str,
        *,
        codes: Iterable[str] | None = None,
        as_of: datetime | str | None = None,
        limit_per_code: int | None = None,
        limit: int | None = None,
    ) -> list[QuoteSnapshot]:
        """Load provider quote history ordered by absolute UTC time.

        All boundaries must be timezone-aware. With as_of, both source time and
        system collection time must be known and no later than the evaluation time.
        For an explicit code list, limit caps total returned rows. For a full-market
        query, only limit_per_code applies and a global limit is not accepted.
        """
        def to_ms(value: datetime | str, field: str) -> int:
            if isinstance(value, datetime):
                parsed = value
            elif isinstance(value, str):
                try:
                    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
                except ValueError as exc:
                    raise ValueError(f"{field}必须是有效ISO-8601时间") from exc
            else:
                raise TypeError(f"{field}必须是datetime或ISO-8601字符串")
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                raise ValueError(f"{field}必须包含时区")
            utc = parsed.astimezone(timezone.utc)
            delta = utc - datetime(1970, 1, 1, tzinfo=timezone.utc)
            return delta.days * 86400000 + delta.seconds * 1000 + delta.microseconds // 1000

        start_ms = to_ms(start_at, "start_at")
        end_ms = to_ms(end_at, "end_at")
        if start_ms > end_ms:
            raise ValueError("start_at不能晚于end_at")
        as_of_ms = to_ms(as_of, "as_of") if as_of is not None else None
        if codes is not None:
            if limit is None:
                limit = 20000
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 20000:
                raise ValueError("指定证券查询的limit必须在1到20000之间")
        elif limit is not None:
            raise ValueError("全市场查询使用limit_per_code，不接受全局limit")
        if codes is None and limit_per_code is None:
            raise ValueError("全市场查询必须指定limit_per_code")
        if limit_per_code is not None and (
            isinstance(limit_per_code, bool) or not isinstance(limit_per_code, int)
            or not 1 <= limit_per_code <= 10000
        ):
            raise ValueError("limit_per_code必须在1到10000之间")
        code_values = sorted({
            str(code).strip() for code in (codes or ()) if str(code).strip()
        })
        if codes is not None and not code_values:
            return []
        clauses = [
            "timestamp_quality='provider'",
            "source_timestamp_epoch_ms IS NOT NULL",
            "source_timestamp_epoch_ms>=?",
            "source_timestamp_epoch_ms<=?",
        ]
        params: list = [start_ms, end_ms]
        if code_values:
            clauses.append("code IN (" + ",".join("?" for _ in code_values) + ")")
            params.extend(code_values)
        if as_of_ms is not None:
            clauses.extend([
                "source_timestamp_epoch_ms<=?",
                "collected_at_epoch_ms IS NOT NULL",
                "collected_at_epoch_ms<=?",
            ])
            params.extend([as_of_ms, as_of_ms])
        sql = """SELECT snapshot_id,code,timestamp,price,change_pct,turnover,volume_ratio,
                        source,delayed,source_timestamp,collected_at,timestamp_quality,
                        source_timestamp_epoch_ms,collected_at_epoch_ms
                 FROM market_snapshots WHERE """ + " AND ".join(clauses)
        if limit_per_code is not None:
            sql = """SELECT * FROM (
                       SELECT base.*,
                         ROW_NUMBER() OVER (
                           PARTITION BY code
                           ORDER BY source_timestamp_epoch_ms DESC,snapshot_id DESC
                         ) AS history_row_number
                       FROM (""" + sql + """) AS base
                     ) WHERE history_row_number<=?"""
            params.append(limit_per_code)
        sql += " ORDER BY code,source_timestamp_epoch_ms,snapshot_id"
        if codes is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self.connect() as connection:
            rows = connection.execute(sql, params).fetchall()
        return [
            QuoteSnapshot(
                code=row["code"], timestamp=row["timestamp"], price=row["price"],
                change_pct=row["change_pct"], turnover=row["turnover"],
                volume_ratio=row["volume_ratio"], source=row["source"],
                delayed=bool(row["delayed"]), source_timestamp=row["source_timestamp"],
                collected_at=row["collected_at"], timestamp_quality=row["timestamp_quality"],
                source_timestamp_epoch_ms=row["source_timestamp_epoch_ms"],
                collected_at_epoch_ms=row["collected_at_epoch_ms"],
            )
            for row in rows
        ]

'''
    text = replace_once(
        text,
        r"    def load_security_sector_codes\(",
        history + "    def load_security_sector_codes(",
        "insert load_quote_history",
    )

    protected_after = protected_method_asts(text)
    if protected_after != protected_before:
        changed = [
            name for name in sorted(protected_names)
            if protected_after.get(name) != protected_before.get(name)
        ]
        fail("legacy method AST changed unexpectedly: " + ", ".join(changed))

    return text

def patch_models(text: str) -> str:
    return replace_once(
        text,
        r"(    timestamp_quality: str = \"legacy_unknown\")",
        r"\1\n    source_timestamp_epoch_ms: Optional[int] = None\n    collected_at_epoch_ms: Optional[int] = None",
        "QuoteSnapshot epoch fields",
    )

def patch_schema(text: str) -> str:
    return replace_once(
        text,
        r"(    timestamp_quality TEXT NOT NULL DEFAULT 'legacy_unknown'\s+CHECK \(timestamp_quality IN \('provider','missing','invalid','legacy_unknown'\)\),)",
        r"\1\n    source_timestamp_epoch_ms INTEGER,\n    collected_at_epoch_ms INTEGER,",
        "market_snapshots epoch columns",
        re.S,
    )

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="write changes; default is dry-run")
    args = parser.parse_args()

    for relative in FILES:
        path = ROOT / relative
        if not path.is_file():
            fail(f"missing target file: {relative}")
        original[path] = path.read_bytes()
        try:
            source = original[path].decode("utf-8")
        except UnicodeDecodeError:
            fail(f"not UTF-8: {relative}")
        updated[path] = source

    updated[ROOT / FILES[0]] = patch_storage(updated[ROOT / FILES[0]])
    updated[ROOT / FILES[1]] = patch_models(updated[ROOT / FILES[1]])
    updated[ROOT / FILES[2]] = patch_schema(updated[ROOT / FILES[2]])

    print("A1 v23 patch preflight passed. Proposed changes:")
    for path, new_text in updated.items():
        old_text = original[path].decode("utf-8")
        diff = difflib.unified_diff(
            old_text.splitlines(True), new_text.splitlines(True),
            fromfile=str(path) + " (before)", tofile=str(path) + " (after)",
        )
        sys.stdout.writelines(diff)

    if not args.apply:
        print("\nDRY RUN ONLY. No files changed. Review the diff, then rerun with --apply.")
        return 0

    backups: dict[Path, Path] = {}
    written: list[Path] = []
    try:
        for path, data in original.items():
            backup = path.with_name(path.name + ".a1_v23_" + uuid.uuid4().hex[:10] + ".bak")
            with backup.open("xb") as handle:
                handle.write(data)
            backups[path] = backup
        for path, new_text in updated.items():
            path.write_text(new_text, encoding="utf-8", newline="")
            written.append(path)
    except Exception:
        for path in written:
            path.write_bytes(original[path])
        raise
    print("\nA1 v23 source patch applied. Backups:")
    for path, backup in backups.items():
        print(f"  {backup}")
    print("No tests were run. Run the focused tests before proceeding.")
    return 0

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"PATCH ABORTED: {exc}", file=sys.stderr)
        raise SystemExit(2)
