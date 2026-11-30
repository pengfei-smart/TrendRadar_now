# 本文件负责独立市场SQLite初始化、版本迁移、事务写入与行情/事件持久化。

"""Standalone SQLite storage and safe schema migration for market radar."""



import math

import hashlib

import json

import sqlite3

from datetime import datetime, timedelta

from zoneinfo import ZoneInfo

from contextlib import contextmanager

from pathlib import Path

from typing import Iterable, Iterator



from trendradar.market_data.models import MarketEvent, MappingEvidence, QuoteSnapshot, Security

from trendradar.market_data.security_master import is_risk_warning_name





class MarketStorage:

    """Local market DB storage with explicit transactions and compatibility migration."""



    SCHEMA_VERSION = 20



    def __init__(self, db_path: str = "output/market/market.db"):

        self.db_path = Path(db_path).expanduser().resolve()

        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self._initialize()



    @contextmanager

    def connect(self) -> Iterator[sqlite3.Connection]:

        """Yield a configured connection and always close it after the transaction."""

        connection = sqlite3.connect(str(self.db_path), timeout=20)

        try:

            connection.row_factory = sqlite3.Row

            connection.execute("PRAGMA foreign_keys=ON")

            connection.execute("PRAGMA busy_timeout=20000")

            connection.execute("PRAGMA journal_mode=WAL")

            connection.execute("PRAGMA synchronous=FULL")

            yield connection

            connection.commit()

        except Exception:

            connection.rollback()

            raise

        finally:

            connection.close()



    @contextmanager

    def _connection_scope(

        self, connection: sqlite3.Connection | None = None,

    ) -> Iterator[sqlite3.Connection]:

        """Reuse an outer transaction when supplied; otherwise own a normal transaction."""

        if connection is None:

            with self.connect() as active_connection:

                yield active_connection

        else:

            yield connection



    @staticmethod

    def _columns(connection: sqlite3.Connection, table: str) -> set[str]:

        return {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}



    @classmethod

    def _add_missing_columns(cls, connection: sqlite3.Connection, table: str,

                             columns: dict[str, str]) -> None:

        present = cls._columns(connection, table)

        for name, definition in columns.items():

            if name not in present:

                connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")



    @classmethod

    def _preflight_legacy_schema(cls, connection: sqlite3.Connection) -> None:

        """Add columns referenced by V2 indexes before applying the full schema script."""

        if connection.execute(

            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='security_master'"

        ).fetchone():

            cls._add_missing_columns(connection, "security_master", {

                "name_en": "TEXT NOT NULL DEFAULT ''", "board": "TEXT NOT NULL DEFAULT ''",

                "listing_date": "TEXT NOT NULL DEFAULT ''", "delisting_date": "TEXT NOT NULL DEFAULT ''",

                "source": "TEXT NOT NULL DEFAULT ''", "source_updated_at": "TEXT NOT NULL DEFAULT ''",

                "listing_status_source": "TEXT NOT NULL DEFAULT ''",

                "listing_status_updated_at": "TEXT NOT NULL DEFAULT ''",

                "first_seen_at": "TEXT NOT NULL DEFAULT ''", "last_seen_at": "TEXT NOT NULL DEFAULT ''",

            })

        if connection.execute(

            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sector_master'"

        ).fetchone():

            cls._add_missing_columns(connection, "sector_master", {

                "sector_type": "TEXT NOT NULL DEFAULT 'industry'", "parent_sector_code": "TEXT NOT NULL DEFAULT ''",

                "provider": "TEXT NOT NULL DEFAULT ''", "source_url": "TEXT NOT NULL DEFAULT ''",

                "source_updated_at": "TEXT NOT NULL DEFAULT ''",

            })

        if connection.execute(

            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sector_membership'"

        ).fetchone():

            cls._add_missing_columns(connection, "sector_membership", {

                "source_url": "TEXT NOT NULL DEFAULT ''", "updated_at": "TEXT NOT NULL DEFAULT ''",

            })

        if connection.execute(

            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cross_market_map'"

        ).fetchone():

            cls._add_missing_columns(connection, "cross_market_map", {

                "us_ticker": "TEXT NOT NULL DEFAULT ''", "reviewer": "TEXT NOT NULL DEFAULT ''",

                "valid_from": "TEXT NOT NULL DEFAULT ''", "valid_to": "TEXT NOT NULL DEFAULT ''",

            })

        if connection.execute(

            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_events'"

        ).fetchone():

            cls._add_missing_columns(connection, "market_events", {

                "source_event_id": "TEXT NOT NULL DEFAULT ''", "language": "TEXT NOT NULL DEFAULT ''",

                "content_hash": "TEXT NOT NULL DEFAULT ''", "updated_at": "TEXT NOT NULL DEFAULT ''",

            })

        if connection.execute(

            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='event_candidates'"

        ).fetchone():

            cls._add_missing_columns(connection, "event_candidates", {

                "evidence_hash": "TEXT NOT NULL DEFAULT ''", "updated_at": "TEXT NOT NULL DEFAULT ''",

                "evidence_type": "TEXT NOT NULL DEFAULT 'legacy_unknown'",

                "related_sector_code": "TEXT NOT NULL DEFAULT ''",

                "relation_evidence": "TEXT NOT NULL DEFAULT ''",

            })

        if connection.execute(

            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_snapshots'"

        ).fetchone():

            cls._add_missing_columns(connection, "market_snapshots", {

                "trading_date": "TEXT NOT NULL DEFAULT ''",

                "collected_at": "TEXT NOT NULL DEFAULT ''",

                "source_timestamp": "TEXT NOT NULL DEFAULT ''",

                "timestamp_quality": (

                    "TEXT NOT NULL DEFAULT 'legacy_unknown' "

                    "CHECK (timestamp_quality IN ('provider','missing','invalid','legacy_unknown'))"

                ),

            })

        if connection.execute(

            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='radar_runs'"

        ).fetchone():

            cls._add_missing_columns(connection, "radar_runs", {

                "run_type": "TEXT NOT NULL DEFAULT 'snapshot'", "status": "TEXT NOT NULL DEFAULT 'started'",

                "quote_source": "TEXT NOT NULL DEFAULT ''", "quote_data_at": "TEXT NOT NULL DEFAULT ''",

                "duration_ms": "INTEGER NOT NULL DEFAULT 0",

            })



    @classmethod

    def _migrate_snapshot_uniqueness(cls, connection: sqlite3.Connection) -> None:

        """Rebuild legacy snapshots to permit multiple quote sources per timestamp."""

        row = connection.execute(

            "SELECT sql FROM sqlite_master WHERE type='table' AND name='market_snapshots'"

        ).fetchone()

        if not row or "UNIQUE(code, timestamp, source)" in (row["sql"] or "").replace("\n", " "):

            return

        connection.execute("DROP INDEX IF EXISTS idx_market_snapshot_time")

        connection.execute("DROP INDEX IF EXISTS idx_market_snapshot_code_time")

        connection.execute("DROP INDEX IF EXISTS idx_market_snapshot_trading_date")

        connection.execute("ALTER TABLE market_snapshots RENAME TO market_snapshots_legacy")

        connection.execute("""CREATE TABLE market_snapshots (

            snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,

            code TEXT NOT NULL,

            timestamp TEXT NOT NULL,

            trading_date TEXT NOT NULL DEFAULT '',

            price REAL CHECK (price IS NULL OR price >= 0),

            change_pct REAL,

            turnover REAL CHECK (turnover IS NULL OR turnover >= 0),

            volume_ratio REAL CHECK (volume_ratio IS NULL OR volume_ratio >= 0),

            source TEXT NOT NULL DEFAULT '',

            delayed INTEGER NOT NULL DEFAULT 1 CHECK (delayed IN (0, 1)),

            collected_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,

            source_timestamp TEXT NOT NULL DEFAULT '',

            timestamp_quality TEXT NOT NULL DEFAULT 'legacy_unknown'

                CHECK (timestamp_quality IN ('provider','missing','invalid','legacy_unknown')),

            UNIQUE(code, timestamp, source),

            FOREIGN KEY (code) REFERENCES security_master(code) ON UPDATE CASCADE

        )""")

        connection.execute("""INSERT INTO market_snapshots

            (snapshot_id,code,timestamp,trading_date,price,change_pct,turnover,

             volume_ratio,source,delayed,collected_at,source_timestamp,timestamp_quality)

            SELECT snapshot_id,code,timestamp,trading_date,price,change_pct,turnover,

                   volume_ratio,source,delayed,collected_at,source_timestamp,timestamp_quality

            FROM market_snapshots_legacy""")

        connection.execute("DROP TABLE market_snapshots_legacy")

        connection.execute("CREATE INDEX idx_market_snapshot_time ON market_snapshots(timestamp DESC)")

        connection.execute("CREATE INDEX idx_market_snapshot_code_time ON market_snapshots(code, timestamp DESC)")

        connection.execute("CREATE INDEX idx_market_snapshot_trading_date ON market_snapshots(trading_date, code)")



    def _ensure_lifecycle_columns(self, connection: sqlite3.Connection) -> None:

        # 为旧数据库补齐 v4 可空生命周期字段。

        tables = {row[0] for row in connection.execute(

            "SELECT name FROM sqlite_master WHERE type='table'"

        )}

        if "security_master" not in tables:

            return

        existing = self._columns(connection, "security_master")

        for column in (

            "last_trading_date", "decision_issued_date", "decision_received_date",

            "delisting_effective_date", "transfer_market_code",

            "transfer_market_start_date", "successor_security_code",

            "delisting_method", "lifecycle_notes",

        ):

            if column not in existing:

                connection.execute(

                    f"ALTER TABLE security_master ADD COLUMN {column} TEXT"

                )



    @staticmethod

    def _execute_schema_script(

        connection: sqlite3.Connection,

        script: str,

    ) -> None:

        """Execute a SQL script statement by statement without implicit commits."""

        pending = ""



        for line in script.splitlines(keepends=True):

            pending += line



            if sqlite3.complete_statement(pending):

                statement = pending.strip()

                if statement:

                    connection.execute(statement)

                pending = ""



        if pending.strip():

            # Permit trailing SQL comments, but reject incomplete SQL.

            if not sqlite3.complete_statement(pending + "\n;"):

                raise ValueError("market schema SQL contains an incomplete statement")

            connection.execute(pending)



    @staticmethod

    def _migrate_corporate_action_trigger_v17(

        connection: sqlite3.Connection,

    ) -> None:

        """Remove the v16 trigger so the current schema recreates its full definition."""

        table = connection.execute(

            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_meta'"

        ).fetchone()

        if table is None:

            return



        row = connection.execute(

            "SELECT value FROM schema_meta WHERE key='schema_version'"

        ).fetchone()



        # A missing version is treated as a legacy database.

        if row is not None and int(row["value"]) >= 17:

            return



        connection.execute(

            "DROP TRIGGER IF EXISTS trg_linked_corporate_action_facts_immutable"

        )







    @staticmethod

    def _migrate_radar_runs_v19(connection: sqlite3.Connection) -> bool:

        """Rebuild v18 radar_runs to permit scheduled runs without losing history."""

        schema_meta_exists = connection.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type='table' AND name='schema_meta'"
        ).fetchone()
        if schema_meta_exists is None:
            return False

        version_row = connection.execute(

            "SELECT value FROM schema_meta WHERE key='schema_version'"

        ).fetchone()

        if version_row is None:
            return False

        version = int(version_row["value"])
        if version <= 0 or version >= 19:
            return False



        table_row = connection.execute(

            "SELECT sql FROM sqlite_master "

            "WHERE type='table' AND name='radar_runs'"

        ).fetchone()

        if table_row is None:

            return False



        table_sql = (table_row["sql"] or "").lower()

        if "'scheduled'" in table_sql or '"scheduled"' in table_sql:

            return False



        indexes = [

            row["sql"]

            for row in connection.execute(

                """

                SELECT sql FROM sqlite_master

                WHERE type='index' AND tbl_name='radar_runs' AND sql IS NOT NULL

                """

            )

        ]



        connection.execute("""

            CREATE TABLE radar_runs_v19 (

                run_id INTEGER PRIMARY KEY AUTOINCREMENT,

                run_at TEXT NOT NULL,

                run_type TEXT NOT NULL DEFAULT 'snapshot'

                    CHECK (run_type IN (

                        'snapshot','intraday','backfill','manual','scheduled'

                    )),

                status TEXT NOT NULL DEFAULT 'started'

                    CHECK (status IN ('started','success','partial','failed')),

                candidate_count INTEGER NOT NULL DEFAULT 0,

                pushed_count INTEGER NOT NULL DEFAULT 0,

                source_status TEXT NOT NULL DEFAULT '',

                quote_source TEXT NOT NULL DEFAULT '',

                quote_data_at TEXT NOT NULL DEFAULT '',

                duration_ms INTEGER NOT NULL DEFAULT 0 CHECK (duration_ms >= 0),

                notes TEXT NOT NULL DEFAULT ''

            )

        """)



        columns = (

            "run_id, run_at, run_type, status, candidate_count, pushed_count, "

            "source_status, quote_source, quote_data_at, duration_ms, notes"

        )

        connection.execute(

            f"INSERT INTO radar_runs_v19 ({columns}) "

            f"SELECT {columns} FROM radar_runs"

        )



        # 不重命名旧父表，避免 SQLite 自动改写子表外键目标。

        connection.execute("DROP TABLE radar_runs")

        connection.execute(

            "ALTER TABLE radar_runs_v19 RENAME TO radar_runs"

        )



        for index_sql in indexes:

            connection.execute(index_sql)



        return True



    def _initialize(self) -> None:

        schema_path = Path(__file__).resolve().parent.parent / "storage" / "market_schema.sql"

        schema_script = schema_path.read_text(encoding="utf-8")



        with self.connect() as connection:

            # 必须在事务开始前关闭外键，避免重建父表触发级联删除。

            connection.execute("PRAGMA foreign_keys=OFF")

            try:

                connection.execute("BEGIN IMMEDIATE")



                self._migrate_corporate_action_trigger_v17(connection)

                self._preflight_legacy_schema(connection)



                radar_runs_migrated = self._migrate_radar_runs_v19(connection)



                self._migrate_snapshot_uniqueness(connection)

                self._execute_schema_script(connection, schema_script)

                self._ensure_lifecycle_columns(connection)



                connection.execute(

                    """INSERT INTO schema_meta(key,value) VALUES('schema_version',?)

                    ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=CURRENT_TIMESTAMP""",

                    (str(self.SCHEMA_VERSION),),

                )



                connection.execute(

                    """UPDATE security_master SET listing_status='unknown',

                    updated_at=CURRENT_TIMESTAMP

                    WHERE listing_status='active' AND listing_status_source=''"""

                )



                if radar_runs_migrated:

                    errors = connection.execute(

                        "PRAGMA foreign_key_check(radar_candidates)"

                    ).fetchall()

                    if errors:

                        raise sqlite3.IntegrityError(

                            f"radar_runs v19 migration foreign-key check failed: {errors}"

                        )



                # 先提交，再重新启用连接级外键约束。

                connection.commit()

            finally:

                if not connection.in_transaction:

                    connection.execute("PRAGMA foreign_keys=ON")







    @staticmethod

    def _normalize_data_source_time(value: datetime | str | None = None) -> str:

        """Normalize data-source timestamps to Asia/Shanghai ISO-8601."""

        shanghai_tz = ZoneInfo("Asia/Shanghai")



        if value is None:

            parsed = datetime.now(shanghai_tz)

        elif isinstance(value, datetime):

            parsed = value

        elif isinstance(value, str):

            try:

                parsed = datetime.fromisoformat(value)

            except ValueError as exc:

                raise ValueError(f"无效的数据源时间: {value!r}") from exc

        else:

            raise TypeError("时间必须是 datetime、ISO-8601 字符串或 None")



        if parsed.tzinfo is None:

            parsed = parsed.replace(tzinfo=shanghai_tz)

        else:

            parsed = parsed.astimezone(shanghai_tz)



        return parsed.isoformat(timespec="seconds")





    def ensure_data_source(

        self,

        source_id: str,

        source_name: str,

        source_type: str,

        *,

        provider_url: str = "",

        terms_url: str = "",

        enabled: bool | None = None,

        priority: int = 100,

    ) -> dict:

        """Create a data-source registry entry or update its metadata."""

        source_id = str(source_id or "").strip()

        source_name = str(source_name or "").strip()



        if not source_id:

            raise ValueError("source_id不能为空")

        if not source_name:

            raise ValueError("source_name不能为空")



        self._validate_enum(

            source_type,

            {"security_master", "sector", "quote", "news", "macro", "mapping"},

            "source_type",

        )



        if enabled is not None and not isinstance(enabled, bool):

            raise TypeError("enabled必须是bool或None")



        if isinstance(priority, bool) or not isinstance(priority, int):

            raise TypeError("priority必须是整数")



        # 新数据源默认启用；已有数据源默认保留原启用状态。

        enabled_value = 1 if enabled is None else int(enabled)

        enabled_override = int(enabled is not None)



        with self.connect() as connection:

            connection.execute(

                """

                INSERT INTO data_sources (

                    source_id, source_name, source_type,

                    provider_url, terms_url, enabled, priority

                )

                VALUES (?, ?, ?, ?, ?, ?, ?)

                ON CONFLICT(source_id) DO UPDATE SET

                    source_name=excluded.source_name,

                    source_type=excluded.source_type,

                    provider_url=excluded.provider_url,

                    terms_url=excluded.terms_url,

                    enabled=CASE

                        WHEN ? = 1 THEN excluded.enabled

                        ELSE data_sources.enabled

                    END,

                    priority=excluded.priority,

                    updated_at=CURRENT_TIMESTAMP

                """,

                (

                    source_id,

                    source_name,

                    source_type,

                    str(provider_url or ""),

                    str(terms_url or ""),

                    enabled_value,

                    priority,

                    enabled_override,

                ),

            )



        result = self.get_data_source(source_id)

        assert result is not None

        return result



    def get_data_source(self, source_id: str) -> dict | None:

        """Return one registered data source, or None if it does not exist."""

        source_id = str(source_id or "").strip()

        if not source_id:

            raise ValueError("source_id不能为空")



        with self.connect() as connection:

            row = connection.execute(

                "SELECT * FROM data_sources WHERE source_id=?",

                (source_id,),

            ).fetchone()



        return dict(row) if row else None



    def mark_data_source_success(

        self,

        source_id: str,

        *,

        completed_at: datetime | str | None = None,

    ) -> None:

        """Record successful refresh without erasing historical failure time."""

        source_id = str(source_id or "").strip()

        if not source_id:

            raise ValueError("source_id不能为空")



        timestamp = self._normalize_data_source_time(completed_at)



        with self.connect() as connection:

            cursor = connection.execute(

                """

                UPDATE data_sources

                SET last_success_at=?,

                    last_error='',

                    updated_at=CURRENT_TIMESTAMP

                WHERE source_id=?

                """,

                (timestamp, source_id),

            )

            if cursor.rowcount != 1:

                raise ValueError(f"数据源不存在: {source_id}")



    def mark_data_source_failure(

        self,

        source_id: str,

        error: str,

        *,

        failed_at: datetime | str | None = None,

    ) -> None:

        """Record refresh failure while preserving the last successful time."""

        source_id = str(source_id or "").strip()

        if not source_id:

            raise ValueError("source_id不能为空")



        error = str(error or "").strip()

        if not error:

            raise ValueError("失败原因不能为空")



        timestamp = self._normalize_data_source_time(failed_at)



        with self.connect() as connection:

            cursor = connection.execute(

                """

                UPDATE data_sources

                SET last_failure_at=?,

                    last_error=?,

                    updated_at=CURRENT_TIMESTAMP

                WHERE source_id=?

                """,

                (timestamp, error[:2000], source_id),

            )

            if cursor.rowcount != 1:

                raise ValueError(f"数据源不存在: {source_id}")



    def is_data_source_refresh_due(

        self,

        source_id: str,

        *,

        interval_hours: float = 24,

        now: datetime | str | None = None,

    ) -> bool:

        """Return whether a source has never succeeded or its success is expired."""

        if isinstance(interval_hours, bool) or not isinstance(

            interval_hours, (int, float)

        ):

            raise TypeError("interval_hours必须是数字")



        if (

            interval_hours <= 0

            or (

                isinstance(interval_hours, float)

                and not math.isfinite(interval_hours)

            )

        ):

            raise ValueError("interval_hours必须是有限的正数")



        source = self.get_data_source(source_id)



        if source is None or not source["last_success_at"]:

            return True



        current_time = datetime.fromisoformat(

            self._normalize_data_source_time(now)

        )

        last_success = datetime.fromisoformat(source["last_success_at"])



        if last_success.tzinfo is None:

            last_success = last_success.replace(

                tzinfo=ZoneInfo("Asia/Shanghai")

            )

        else:

            last_success = last_success.astimezone(

                ZoneInfo("Asia/Shanghai")

            )



        return current_time >= last_success + timedelta(hours=interval_hours)



    def count_securities(self) -> int:

        with self.connect() as connection:

            row = connection.execute("SELECT COUNT(*) AS count FROM security_master").fetchone()

            return int(row["count"])



    def upsert_securities(self, securities: Iterable[Security]) -> int:

        rows = [

            (s.code, s.name, s.exchange, s.listing_status, int(s.risk_flag))

            for s in securities

        ]



        # Reject conflicting exchange identities within the incoming batch.

        batch_exchanges: dict[str, str] = {}

        for code, _, exchange, _, _ in rows:

            previous_exchange = batch_exchanges.get(code, "")

            if previous_exchange and exchange and previous_exchange != exchange:

                raise ValueError(

                    f"证券交易所归属冲突：{code}，"

                    f"{previous_exchange} != {exchange}"

                )

            if exchange:

                batch_exchanges[code] = exchange



        with self.connect() as connection:

            # Check existing identities inside the same transaction as the upsert.

            for code, incoming_exchange in batch_exchanges.items():

                existing = connection.execute(

                    "SELECT exchange FROM security_master WHERE code=?",

                    (code,),

                ).fetchone()



                if (

                    existing is not None

                    and existing["exchange"]

                    and existing["exchange"] != incoming_exchange

                ):

                    raise ValueError(

                        f"证券交易所归属冲突：{code}，"

                        f"数据库为 {existing['exchange']}，"

                        f"新数据为 {incoming_exchange}"

                    )



            connection.executemany(

                """INSERT INTO security_master(code,name,exchange,listing_status,risk_flag)

                VALUES(?,?,?,?,?)

                ON CONFLICT(code) DO UPDATE SET

                name=excluded.name,

                exchange=CASE

                    WHEN excluded.exchange=''

                    THEN security_master.exchange

                    ELSE excluded.exchange

                END,

                listing_status=CASE

                    WHEN security_master.listing_status='delisted'

                    THEN security_master.listing_status

                    WHEN excluded.listing_status='unknown'

                        OR security_master.listing_status_source<>''

                    THEN security_master.listing_status

                    ELSE excluded.listing_status

                END,

                risk_flag=excluded.risk_flag,

                last_seen_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP""",

                rows,

            )

        return len(rows)



    def apply_listing_status_snapshots(self, snapshots: list[dict]) -> dict[str, int]:

        """Persist all validated exchange-board snapshots in one SQLite transaction."""

        allowed = {"active", "suspended", "delisted", "pending", "unknown"}

        if not snapshots:

            raise ValueError("上市状态快照不得为空")

        keys: set[tuple[str, str, str]] = set()

        for item in snapshots:

            source_id = item.get("source_id", "")

            exchange = item.get("exchange", "")

            board_scope = item.get("board_scope", "")

            fetched_at = item.get("fetched_at", "")

            statuses = item.get("statuses", {})

            if not source_id or exchange not in {"SH", "SZ"} or not board_scope:

                raise ValueError("上市状态快照必须提供来源、沪深交易所和板块范围")

            if not fetched_at or not statuses:

                raise ValueError("上市状态快照时间不能为空，且名单不得为空")

            key = (source_id, exchange, board_scope)

            if key in keys:

                raise ValueError("同一批次包含重复交易所/板块来源")

            keys.add(key)

            if any(len(code) != 6 or not code.isdigit() or status not in allowed

                   for code, status in statuses.items()):

                raise ValueError("上市状态快照包含非法证券代码或状态")

            for code in statuses:

                valid_board = (

                    (exchange == "SH" and board_scope == "main_board_a" and code.startswith("60"))

                    or (exchange == "SZ" and board_scope == "main_board_a"

                        and code.startswith(("000", "001", "002", "003")))

                    or (exchange == "SZ" and board_scope == "chinext"

                        and code.startswith(("300", "301", "302")))

                )

                if not valid_board:

                    raise ValueError(f"证券代码与交易所/板块范围不匹配: {code}/{exchange}/{board_scope}")

        results: dict[str, int] = {}

        with self.connect() as connection:

            for item in snapshots:

                source_id = item["source_id"]

                exchange = item["exchange"]

                board_scope = item["board_scope"]

                fetched_at = item["fetched_at"]

                source_as_of = item.get("source_as_of", "")

                statuses = item["statuses"]

                latest = connection.execute(

                    """SELECT fetched_at FROM listing_status_snapshots

                    WHERE source_id=? AND exchange=? AND board_scope=?

                    ORDER BY fetched_at DESC LIMIT 1""",

                    (source_id, exchange, board_scope),

                ).fetchone()

                if latest and fetched_at <= latest["fetched_at"]:

                    raise ValueError("拒绝使用不新于当前有效快照的状态数据")

                cursor = connection.execute(

                    """INSERT INTO listing_status_snapshots

                    (source_id,exchange,board_scope,fetched_at,source_as_of,record_count,content_sha256)

                    VALUES(?,?,?,?,?,?,?)""",

                    (source_id, exchange, board_scope, fetched_at, source_as_of,

                     len(statuses), item.get("content_sha256", "")),

                )

                snapshot_id = cursor.lastrowid

                for code, status in statuses.items():

                    existing = connection.execute(

                        "SELECT listing_status FROM security_master WHERE code=? AND exchange=?",

                        (code, exchange),

                    ).fetchone()

                    if not existing:

                        continue

                    if (

                        existing["listing_status"] == "delisted"

                        and status != "delisted"

                    ):

                        raise ValueError(

                            f"普通上市状态快照不得覆盖已退市证券状态: "

                            f"{code} delisted -> {status}"

                        )

                    connection.execute(

                        """INSERT INTO listing_status_evidence

                        (snapshot_id,code,listing_status,source_url,source_as_of)

                        VALUES(?,?,?,?,?)""",

                        (snapshot_id, code, status, item.get("source_url", ""), source_as_of),

                    )

                    connection.execute(

                        """UPDATE security_master SET listing_status=?,

                        listing_status_source=?,listing_status_updated_at=?,

                        updated_at=CURRENT_TIMESTAMP WHERE code=? AND exchange=?""",

                        (status, source_id, source_as_of or fetched_at, code, exchange),

                    )

                # A complete positive-membership snapshot can downgrade absent local records

                # to unknown, but absence is never sufficient evidence for delisting.

                known_rows = connection.execute(

                    "SELECT code, listing_status FROM security_master WHERE exchange=?",

                    (exchange,),

                ).fetchall()

                def in_scope(code: str) -> bool:

                    if exchange == "SH":

                        return board_scope == "main_board_a" and code.startswith("60")

                    if board_scope == "main_board_a":

                        return code.startswith(("000", "001", "002", "003"))

                    if board_scope == "chinext":

                        return code.startswith(("300", "301", "302"))

                    return False

                for row in known_rows:

                    code = row["code"]

                    if in_scope(code) and code not in statuses:

                        # 普通完整名单的缺席不能推翻已记录的退市状态。

                        if row["listing_status"] == "delisted":

                            continue

                        connection.execute(

                            """INSERT INTO listing_status_evidence

                            (snapshot_id,code,listing_status,source_url,source_as_of)

                            VALUES(?,?,'unknown',?,?)""",

                            (snapshot_id, code, item.get("source_url", ""), source_as_of),

                        )

                        connection.execute(

                            """UPDATE security_master SET listing_status='unknown',

                            listing_status_source=?,listing_status_updated_at=?,

                            updated_at=CURRENT_TIMESTAMP WHERE code=? AND exchange=?""",

                            (source_id, source_as_of or fetched_at, code, exchange),

                        )

                results[f"{exchange}_{board_scope}"] = len(statuses)

        return results



    def apply_listing_status_snapshot(

        self, *, source_id: str, exchange: str, board_scope: str,

        fetched_at: str, source_as_of: str, statuses: dict[str, str],

        source_url: str = "", content_sha256: str = "",

    ) -> int:

        """Compatibility wrapper for applying a single validated listing snapshot."""

        result = self.apply_listing_status_snapshots([{

            "source_id": source_id, "exchange": exchange, "board_scope": board_scope,

            "fetched_at": fetched_at, "source_as_of": source_as_of,

            "statuses": statuses, "source_url": source_url,

            "content_sha256": content_sha256,

        }])

        return result[f"{exchange}_{board_scope}"]





    def load_industry_sectors(self, *, provider: str = "akshare_sw") -> list[dict[str, str]]:

        """Load the current provider's industry catalog for keyword mapping.



        Returns both SW1 and SW2 rows so callers can validate hierarchy, while

        keyword matching itself remains restricted to SW2 codes.

        """

        with self.connect() as connection:

            rows = connection.execute(

                """SELECT sector_code, sector_name, parent_sector_code

                FROM sector_master

                WHERE provider=? AND sector_type='industry'

                  AND (sector_code LIKE 'SW1:%' OR sector_code LIKE 'SW2:%')

                ORDER BY sector_code""",

                (provider,),

            ).fetchall()

        return [

            {

                "sector_code": row["sector_code"],

                "sector_name": row["sector_name"],

                "parent_sector_code": row["parent_sector_code"],

            }

            for row in rows

        ]



    def load_securities(self, *, eligible_only: bool = False) -> list[Security]:

        """Load the persisted security universe with currently valid sector memberships.



        The default returns the complete master universe so callers can inspect

        suspended, delisted, pending and unknown records. Set eligible_only=True

        to restrict it to active, non-risk-warning SH/SZ securities, excluding

        the STAR Market in line with eligible_securities().

        """

        query = """

            SELECT sm.code, sm.name, sm.exchange, sm.listing_status, sm.risk_flag,

                   GROUP_CONCAT(DISTINCT sector.sector_code) AS sector_codes,

                   GROUP_CONCAT(DISTINCT CASE WHEN sector.provider='akshare_sw'

                       THEN sector.sector_name END) AS sector_names

            FROM security_master AS sm

            LEFT JOIN sector_membership AS membership

                ON membership.security_code = sm.code

                AND (membership.valid_from = '' OR membership.valid_from <= date('now'))

                AND (membership.valid_to = '' OR membership.valid_to >= date('now'))

            LEFT JOIN sector_master AS sector

                ON sector.sector_code = membership.sector_code

        """

        params: tuple = ()

        if eligible_only:

            query += """

                WHERE sm.exchange IN ('SH', 'SZ')

                  AND NOT (sm.exchange = 'SH' AND sm.code GLOB '68[89]*')

                  AND sm.listing_status = 'active'

                  AND sm.risk_flag = 0

            """

        query += """

            GROUP BY sm.code, sm.name, sm.exchange, sm.listing_status, sm.risk_flag

            ORDER BY sm.code

        """

        with self.connect() as connection:

            rows = connection.execute(query, params).fetchall()

        securities = [

            Security(

                code=row["code"],

                name=row["name"],

                exchange=row["exchange"],

                listing_status=row["listing_status"],

                risk_flag=bool(row["risk_flag"]),

                sectors=tuple(sorted(

                    set(filter(None, (row["sector_codes"] or "").split(",")))

                    | set(filter(None, (row["sector_names"] or "").split(",")))

                )),

            )

            for row in rows

        ]

        if eligible_only:

            securities = [

                item for item in securities

                if not is_risk_warning_name(item.name)

            ]

        return securities



    def save_events(self, events: Iterable[MarketEvent]) -> int:

        rows = [(e.event_id, e.source, e.title, e.published_at, e.event_type,

                 e.direction, e.region, e.url, e.summary) for e in events]

        with self.connect() as connection:

            connection.executemany(

                """INSERT INTO market_events

                (event_id,source,title,published_at,event_type,direction,region,url,summary)

                VALUES(?,?,?,?,?,?,?,?,?)

                ON CONFLICT(event_id) DO UPDATE SET

                title=excluded.title,published_at=excluded.published_at,

                event_type=excluded.event_type,direction=excluded.direction,

                summary=excluded.summary,updated_at=CURRENT_TIMESTAMP""", rows)

        return len(rows)



    def save_mapping_evidence(self, event_id: str, evidence: Iterable[MappingEvidence]) -> int:

        allowed_evidence_types = {"direct", "official_name", "upstream", "downstream"}

        items = list(evidence)

        for item in items:

            if item.evidence_type not in allowed_evidence_types:

                raise ValueError(f"行业映射证据类型不合法: {item.evidence_type!r}")

            if item.evidence_type in {"upstream", "downstream"} and not (

                item.related_sector_code and item.relation_evidence.strip()

            ):

                raise ValueError("上下游传导证据必须提供关联行业代码和传导依据")

        rows = [(event_id, e.target_code, e.mapping_type, e.confidence, e.evidence,

                 e.source, e.source_url, e.direction, int(e.verified), e.evidence_type,

                 e.related_sector_code, e.relation_evidence) for e in items]

        with self.connect() as connection:

            connection.executemany(

                """INSERT INTO event_candidates

                (event_id,target_code,mapping_type,confidence,evidence,source,source_url,

                 direction,verified,evidence_type,related_sector_code,relation_evidence)

                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)

                ON CONFLICT(event_id,target_code,mapping_type) DO UPDATE SET

                confidence=excluded.confidence,evidence=excluded.evidence,

                source=excluded.source,source_url=excluded.source_url,

                direction=excluded.direction,verified=excluded.verified,

                evidence_type=excluded.evidence_type,

                related_sector_code=excluded.related_sector_code,

                relation_evidence=excluded.relation_evidence,

                updated_at=CURRENT_TIMESTAMP""", rows)

        return len(rows)



    def save_quotes(self, quotes: Iterable[QuoteSnapshot]) -> int:

        quote_list = list(quotes)



        # Validate the entire batch before opening a database transaction.

        # This prevents invalid quotes from causing partial persistence.

        for quote in quote_list:

            code = getattr(quote, "code", "<unknown>")



            if isinstance(quote.price, bool) or not isinstance(

                quote.price, (int, float)

            ):

                raise ValueError(f"{code}行情价格必须是数值")



            if not math.isfinite(quote.price) or quote.price <= 0:

                raise ValueError(f"{code}行情价格必须是有限正数")



            for field in ("change_pct", "turnover", "volume_ratio"):

                value = getattr(quote, field)



                if value is None:

                    continue



                if isinstance(value, bool) or not isinstance(value, (int, float)):

                    raise ValueError(f"{code}{field}必须是数值或None")



                if not math.isfinite(value):

                    raise ValueError(f"{code}{field}必须是有限数值")



                if field in ("turnover", "volume_ratio") and value < 0:

                    raise ValueError(f"{code}{field}不能为负数")



        rows = [

            (q.code, q.timestamp, q.price, q.change_pct, q.turnover,

             q.volume_ratio, q.source, int(q.delayed), q.collected_at,

             q.source_timestamp, q.timestamp_quality)

            for q in quote_list

        ]



        with self.connect() as connection:

            connection.executemany(

                """INSERT INTO market_snapshots

                (code,timestamp,price,change_pct,turnover,volume_ratio,source,delayed,

                 collected_at,source_timestamp,timestamp_quality)

                VALUES(?,?,?,?,?,?,?,?,

                       COALESCE(NULLIF(?,''),CURRENT_TIMESTAMP),?,?)

                ON CONFLICT(code,timestamp,source) DO UPDATE SET

                price=CASE

                    WHEN excluded.price IS NOT NULL AND excluded.price > 0

                    THEN excluded.price ELSE market_snapshots.price

                END,

                change_pct=COALESCE(excluded.change_pct,market_snapshots.change_pct),

                turnover=COALESCE(excluded.turnover,market_snapshots.turnover),

                volume_ratio=COALESCE(excluded.volume_ratio,market_snapshots.volume_ratio),

                delayed=excluded.delayed,

                collected_at=excluded.collected_at,

                source_timestamp=CASE

                    WHEN excluded.timestamp_quality='provider'

                         AND excluded.source_timestamp<>''

                    THEN excluded.source_timestamp

                    WHEN market_snapshots.timestamp_quality='provider'

                    THEN market_snapshots.source_timestamp

                    ELSE COALESCE(

                        NULLIF(excluded.source_timestamp,''),

                        market_snapshots.source_timestamp

                    )

                END,

                timestamp_quality=CASE

                    WHEN market_snapshots.timestamp_quality='provider'

                         AND excluded.timestamp_quality<>'provider'

                    THEN market_snapshots.timestamp_quality

                    ELSE excluded.timestamp_quality

                END""", rows)

        return len(rows)



    def load_market_events(

        self, *, start_published_at: str | None = None,

        end_published_at: str | None = None, regions: Iterable[str] | None = None,

        limit: int = 1000,

    ) -> list[MarketEvent]:

        """Load events in a publication-time window, newest first."""

        if not 1 <= limit <= 10000:

            raise ValueError("limit必须在1到10000之间")

        clauses, params = [], []

        if start_published_at is not None:

            clauses.append("published_at >= ?")

            params.append(start_published_at)

        if end_published_at is not None:

            clauses.append("published_at <= ?")

            params.append(end_published_at)

        region_values = sorted({str(value).strip() for value in (regions or ()) if str(value).strip()})

        if region_values:

            clauses.append("region IN (" + ",".join("?" for _ in region_values) + ")")

            params.extend(region_values)

        where = " WHERE " + " AND ".join(clauses) if clauses else ""

        with self.connect() as connection:

            rows = connection.execute(

                "SELECT event_id,source,title,published_at,event_type,direction,region,url,summary "

                "FROM market_events" + where

                + " ORDER BY published_at DESC,event_id DESC LIMIT ?",

                (*params, limit),

            ).fetchall()

        return [

            MarketEvent(

                event_id=row["event_id"], source=row["source"], title=row["title"],

                published_at=row["published_at"], event_type=row["event_type"],

                direction=row["direction"], region=row["region"], url=row["url"],

                summary=row["summary"],

            )

            for row in rows

        ]



    def load_event_mapping_evidence(

        self, *, event_id: str | None = None,

        event_ids: Iterable[str] | None = None,

        target_code: str | None = None, verified_only: bool = False,

        min_confidence: float = 0.0, limit: int = 5000,

    ) -> list[dict]:

        """Load typed event evidence, optionally scoped to a set of event IDs.



        Unverified candidates remain unverified; this method never promotes them.

        """

        if not 1 <= limit <= 20000:

            raise ValueError("limit必须在1到20000之间")

        if not 0.0 <= min_confidence <= 1.0:

            raise ValueError("min_confidence必须在0到1之间")

        if event_id is not None and event_ids is not None:

            raise ValueError("event_id和event_ids不能同时指定")

        clauses, params = ["confidence >= ?"], [min_confidence]

        if event_id is not None:

            clauses.append("event_id = ?")

            params.append(event_id)

        if event_ids is not None:

            values = sorted({str(value).strip() for value in event_ids if str(value).strip()})

            if not values:

                return []

            clauses.append("event_id IN (" + ",".join("?" for _ in values) + ")")

            params.extend(values)

        if target_code is not None:

            clauses.append("target_code = ?")

            params.append(target_code)

        if verified_only:

            clauses.append("verified = 1")

        with self.connect() as connection:

            rows = connection.execute(

                "SELECT event_id,target_code,mapping_type,confidence,evidence,source,source_url,"

                "direction,verified,evidence_type,related_sector_code,relation_evidence "

                "FROM event_candidates WHERE " + " AND ".join(clauses)

                + " ORDER BY confidence DESC,event_id,target_code LIMIT ?",

                (*params, limit),

            ).fetchall()

        return [dict(row) for row in rows]



    def load_latest_quotes(

        self, codes: Iterable[str] | None = None, *, limit: int = 10000,

    ) -> list[QuoteSnapshot]:

        """Load the latest quote per security, accepting provider timestamps only.



        This method deliberately excludes missing, invalid and legacy-unknown

        timestamps. Freshness age limits remain the caller's responsibility.

        """

        if not 1 <= limit <= 20000:

            raise ValueError("limit必须在1到20000之间")

        code_values = sorted({str(code).strip() for code in (codes or ()) if str(code).strip()})

        if codes is not None and not code_values:

            return []

        clauses = ["timestamp_quality = 'provider'", "source_timestamp <> ''"]

        params: list = []

        if code_values:

            clauses.append("code IN (" + ",".join("?" for _ in code_values) + ")")

            params.extend(code_values)

        with self.connect() as connection:

            rows = connection.execute(

                """SELECT code,timestamp,price,change_pct,turnover,volume_ratio,

                          source,delayed,source_timestamp,collected_at,timestamp_quality

                FROM (

                    SELECT code,timestamp,price,change_pct,turnover,volume_ratio,

                           source,delayed,source_timestamp,collected_at,timestamp_quality,

                           ROW_NUMBER() OVER (

                               PARTITION BY code

                               ORDER BY source_timestamp DESC,collected_at DESC,snapshot_id DESC

                           ) AS row_number

                    FROM market_snapshots

                    WHERE """ + " AND ".join(clauses) + """

                ) WHERE row_number = 1

                ORDER BY code LIMIT ?""",

                (*params, limit),

            ).fetchall()

        return [

            QuoteSnapshot(

                code=row["code"], timestamp=row["timestamp"], price=row["price"],

                change_pct=row["change_pct"], turnover=row["turnover"],

                volume_ratio=row["volume_ratio"], source=row["source"],

                delayed=bool(row["delayed"]), source_timestamp=row["source_timestamp"],

                collected_at=row["collected_at"], timestamp_quality=row["timestamp_quality"],

            )

            for row in rows

        ]



    def load_security_sector_codes(

        self, codes: Iterable[str] | None = None, *, provider: str = "akshare_sw",

    ) -> dict[str, tuple[str, ...]]:

        """Load current official SW industry codes per security, excluding sector names."""

        code_values = sorted({str(code).strip() for code in (codes or ()) if str(code).strip()})

        if codes is not None and not code_values:

            return {}

        clauses = [

            "sector.provider = ?", "sector.sector_type = 'industry'",

            "(sector.sector_code LIKE 'SW1:%' OR sector.sector_code LIKE 'SW2:%')",

            "(membership.valid_from = '' OR membership.valid_from <= date('now'))",

            "(membership.valid_to = '' OR membership.valid_to >= date('now'))",

        ]

        params: list = [provider]

        if code_values:

            clauses.append("membership.security_code IN (" + ",".join("?" for _ in code_values) + ")")

            params.extend(code_values)

        with self.connect() as connection:

            rows = connection.execute(

                "SELECT membership.security_code,sector.sector_code "

                "FROM sector_membership AS membership "

                "JOIN sector_master AS sector ON sector.sector_code = membership.sector_code "

                "WHERE " + " AND ".join(clauses)

                + " ORDER BY membership.security_code,sector.sector_code",

                params,

            ).fetchall()

        result: dict[str, list[str]] = {}

        for row in rows:

            result.setdefault(row["security_code"], []).append(row["sector_code"])

        return {code: tuple(sector_codes) for code, sector_codes in result.items()}





    @staticmethod

    def _validate_enum(value: str, allowed: set[str], field: str) -> None:

        if value not in allowed:

            raise ValueError(f"{field} 不合法: {value!r}")



    def _validate_relisting_corporate_action(

        self, item: dict, *, connection: sqlite3.Connection | None = None,

    ) -> None:

        """重新上市公司行为必须绑定已审核的官方公司行为证据候选。"""

        from trendradar.market_data.lifecycle_source_registry import (

            is_allowed_url, list_sources,

        )



        candidate_id = str(item.get("evidence_candidate_id") or "").strip()

        if not candidate_id:

            raise ValueError("delisted_then_relisted公司行为必须提供evidence_candidate_id")



        if connection is None:

            with self.connect() as active_connection:

                row = active_connection.execute(

                    "SELECT * FROM lifecycle_evidence_candidates WHERE candidate_id=?",

                    (candidate_id,),

                ).fetchone()

        else:

            row = connection.execute(

                "SELECT * FROM lifecycle_evidence_candidates WHERE candidate_id=?",

                (candidate_id,),

            ).fetchone()



        if row is None:

            raise ValueError(f"重新上市公司行为证据候选不存在: {candidate_id}")



        candidate = dict(row)



        if candidate.get("review_status") != "verified":

            raise ValueError("重新上市公司行为证据候选必须先审核为verified")



        if candidate.get("candidate_kind") != "corporate_action":

            raise ValueError("重新上市公司行为必须关联corporate_action类型证据候选")



        if candidate.get("action_type") != "delisted_then_relisted":

            raise ValueError("重新上市公司行为候选action_type必须为delisted_then_relisted")



        if candidate.get("event_type") != "relisting":

            raise ValueError("重新上市公司行为候选event_type必须为relisting")



        security_code = str(candidate.get("security_code") or "")

        if len(security_code) != 6 or not security_code.isdigit():

            raise ValueError("重新上市公司行为候选security_code必须为六位数字")



        effective_date = item.get("effective_date")

        if not effective_date:

            raise ValueError("正式重新上市公司行为必须提供effective_date")



        if candidate.get("event_date") != effective_date:

            raise ValueError("重新上市公司行为effective_date必须与证据候选日期完全一致")



        if candidate.get("date_status") != "confirmed":

            raise ValueError("重新上市公司行为证据候选date_status必须为confirmed")



        if candidate.get("evidence_grade") != "official":

            raise ValueError("重新上市公司行为证据候选evidence_grade必须为official")



        if item.get("evidence_grade") != "official":

            raise ValueError("正式重新上市公司行为evidence_grade必须为official")



        try:

            payload = json.loads(candidate.get("payload_json") or "{}")

        except (TypeError, ValueError) as exc:

            raise ValueError("重新上市公司行为证据候选payload_json无效") from exc



        if not isinstance(payload, dict):

            raise ValueError("重新上市公司行为证据候选payload_json必须是对象")



        parsed_evidence = payload.get("parsed_evidence")

        if not isinstance(parsed_evidence, dict):

            raise ValueError("重新上市公司行为证据候选缺少parsed_evidence")



        parsed_codes = parsed_evidence.get("security_codes")

        parsed_events = parsed_evidence.get("event_types")



        if not isinstance(parsed_codes, list) or security_code not in parsed_codes:

            raise ValueError("重新上市公司行为parsed_evidence未包含目标security_code")



        if not isinstance(parsed_events, list) or "relisting" not in parsed_events:

            raise ValueError("重新上市公司行为parsed_evidence未包含relisting事件")



        candidate_url = str(candidate.get("source_url") or "")

        if not candidate_url.startswith("https://"):

            raise ValueError("重新上市公司行为证据候选必须提供HTTPS官方来源URL")



        matching_source = next(

            (

                source for source in list_sources()

                if source.source_type in {"exchange", "regulator"}

                and source.name == candidate.get("source_name")

                and is_allowed_url(source.source_id, candidate_url)

            ),

            None,

        )

        if matching_source is None:

            raise ValueError("重新上市公司行为证据必须来自来源注册表中的交易所或监管机构官方域名")



        requested_url = str(payload.get("requested_url") or "")

        final_url = str(payload.get("final_url") or "")



        if (

            not requested_url

            or not is_allowed_url(matching_source.source_id, requested_url)

            or not final_url

            or not is_allowed_url(matching_source.source_id, final_url)

            or final_url != candidate_url

        ):

            raise ValueError("重新上市公司行为证据请求URL、最终URL与官方来源不一致")



        if item.get("source_url") != candidate_url:

            raise ValueError("正式重新上市公司行为source_url必须与证据候选一致")



        if item.get("source_title") != candidate.get("source_title"):

            raise ValueError("正式重新上市公司行为source_title必须与证据候选一致")



    def save_corporate_actions(self, actions: Iterable[dict]) -> int:

        """保存公司行动；重新上市公司行为必须原子绑定已审核的官方证据候选。"""

        allowed_types = {"share_swap_merger", "cash_tender_offer", "asset_restructuring",

                         "delisted_then_relisted", "code_change", "spin_off", "other"}

        allowed_status = {"announced", "in_progress", "completed", "cancelled", "unknown"}

        allowed_evidence = {"official", "reliable_secondary", "unverified", "unknown"}



        actions = list(actions)

        rows = []

        evidence_links = {}

        seen_action_ids = {}



        for item in actions:

            action_id = item.get("corporate_action_id")

            action_type = item.get("action_type")



            if not action_id:

                raise ValueError("corporate_action_id 不能为空")



            self._validate_enum(action_type, allowed_types, "action_type")

            self._validate_enum(item.get("status", "unknown"), allowed_status, "status")

            self._validate_enum(

                item.get("evidence_grade", "unknown"), allowed_evidence, "evidence_grade"

            )



            candidate_id = ""

            if action_type == "delisted_then_relisted":

                candidate_id = str(item.get("evidence_candidate_id") or "").strip()

                self._validate_relisting_corporate_action(item)



            previous = seen_action_ids.get(action_id)

            if previous is not None and previous != candidate_id:

                raise ValueError("同一批次的公司行为不能绑定不同证据候选")

            seen_action_ids[action_id] = candidate_id



            if candidate_id:

                evidence_links[action_id] = candidate_id



            rows.append((

                action_id, action_type, item.get("action_name", ""),

                item.get("announced_date"), item.get("effective_date"),

                item.get("status", "unknown"), item.get("evidence_grade", "unknown"),

                item.get("source_title", ""), item.get("source_url", ""), item.get("notes", ""),

            ))



        with self.connect() as connection:

            # 在事务内重新验证证据，避免审核状态在预检查后发生变化。

            for item in actions:

                if item.get("action_type") == "delisted_then_relisted":

                    self._validate_relisting_corporate_action(

                        item, connection=connection,

                    )



            # 已有正式关联不能被另一个候选静默替换。

            for action_id, candidate_id in evidence_links.items():

                existing = connection.execute(

                    """SELECT candidate_id FROM corporate_action_evidence

                    WHERE corporate_action_id=?""",

                    (action_id,),

                ).fetchall()

                existing_ids = {row["candidate_id"] for row in existing}

                if existing_ids and existing_ids != {candidate_id}:

                    raise ValueError("正式公司行为已经关联其他证据候选，不允许替换")



            connection.executemany(

                """INSERT INTO corporate_actions

                (corporate_action_id,action_type,action_name,announced_date,effective_date,

                 status,evidence_grade,source_title,source_url,notes)

                VALUES(?,?,?,?,?,?,?,?,?,?)

                ON CONFLICT(corporate_action_id) DO UPDATE SET

                action_type=excluded.action_type,action_name=excluded.action_name,

                announced_date=excluded.announced_date,effective_date=excluded.effective_date,

                status=CASE

                    WHEN corporate_actions.status='completed'

                    THEN corporate_actions.status

                    ELSE excluded.status

                END,

                evidence_grade=CASE

                    WHEN corporate_actions.evidence_grade='official'

                    THEN corporate_actions.evidence_grade

                    ELSE excluded.evidence_grade

                END,

                source_title=excluded.source_title,source_url=excluded.source_url,

                notes=excluded.notes,updated_at=CURRENT_TIMESTAMP""", rows

            )



            # 正式公司行为和证据关联在同一个事务中提交。

            for action_id, candidate_id in evidence_links.items():

                connection.execute(

                    """INSERT OR IGNORE INTO corporate_action_evidence

                    (corporate_action_id,candidate_id,relation_type)

                    VALUES(?,?,'supports_corporate_action')""",

                    (action_id, candidate_id),

                )



        return len(rows)



    def get_corporate_action(self, corporate_action_id: str) -> dict | None:

        with self.connect() as connection:

            row = connection.execute(

                "SELECT * FROM corporate_actions WHERE corporate_action_id=?",

                (corporate_action_id,),

            ).fetchone()

            return dict(row) if row else None



    def list_corporate_actions(self, *, action_type: str | None = None,

                               status: str | None = None,

                               evidence_grade: str | None = None,

                               limit: int = 500) -> list[dict]:

        if limit < 1:

            raise ValueError("limit 必须大于 0")

        clauses, params = [], []

        for field, value, allowed in (

            ("action_type", action_type, {"share_swap_merger", "cash_tender_offer",

             "asset_restructuring", "delisted_then_relisted", "code_change", "spin_off", "other"}),

            ("status", status, {"announced", "in_progress", "completed", "cancelled", "unknown"}),

            ("evidence_grade", evidence_grade, {"official", "reliable_secondary", "unverified", "unknown"}),

        ):

            if value is not None:

                self._validate_enum(value, allowed, field)

                clauses.append(f"{field}=?")

                params.append(value)

        where = " WHERE " + " AND ".join(clauses) if clauses else ""

        with self.connect() as connection:

            rows = connection.execute(

                "SELECT * FROM corporate_actions" + where +

                " ORDER BY COALESCE(announced_date,'') DESC, corporate_action_id LIMIT ?",

                (*params, limit),

            ).fetchall()

            return [dict(row) for row in rows]



    def _validate_actual_delisting_event(

        self, item: dict, security_code: str, *, connection: sqlite3.Connection | None = None,

    ) -> None:

        """实际退市事件必须绑定已审核通过且能直接证明实际日期的官方证据候选。"""

        from trendradar.market_data.neeq_termination_date_validation import (

            validate_neeq_date_mapping,

        )



        candidate_id = str(item.get("evidence_candidate_id") or "").strip()

        if not candidate_id:

            raise ValueError("delisting_effective事件必须提供evidence_candidate_id")

        if connection is None:

            with self.connect() as active_connection:

                row = active_connection.execute(

                    "SELECT * FROM lifecycle_evidence_candidates WHERE candidate_id=?",

                    (candidate_id,),

                ).fetchone()

        else:

            row = connection.execute(

                "SELECT * FROM lifecycle_evidence_candidates WHERE candidate_id=?",

                (candidate_id,),

            ).fetchone()

        if row is None:

            raise ValueError(f"实际退市事件证据候选不存在: {candidate_id}")

        candidate = dict(row)

        if candidate.get("review_status") != "verified":

            raise ValueError("实际退市事件证据候选必须先审核为verified")

        if candidate.get("candidate_kind") != "event":

            raise ValueError("实际退市事件必须关联event类型证据候选")

        if candidate.get("event_type") != "delisting_effective":

            raise ValueError("实际退市事件必须关联delisting_effective类型证据候选")

        if candidate.get("security_code") != security_code:

            raise ValueError("实际退市事件证券代码与证据候选不一致")

        event_date = item.get("delisting_effective_date")

        if not event_date:

            raise ValueError("正式实际退市事件必须提供delisting_effective_date")

        if not item.get("event_date") or item.get("event_date") != event_date:

            raise ValueError("delisting_effective事件的event_date必须与delisting_effective_date一致")

        if candidate.get("event_date") != event_date:

            raise ValueError("实际退市日期必须与已审核证据候选日期完全一致")

        try:

            payload = json.loads(candidate.get("payload_json") or "{}")

        except (TypeError, ValueError) as exc:

            raise ValueError("实际退市证据候选payload_json无效") from exc

        metadata = payload.get("metadata") if isinstance(payload, dict) else {}

        if not isinstance(metadata, dict):

            metadata = {}

        authority = str(metadata.get("source_authority") or "")

        trusted_sources = {

            "neeq_official": "neeq_official",

            "issuer_official": "issuer_official",

            "government_or_registry": "government_or_registry",

        }

        source_authority = trusted_sources.get(authority)

        if source_authority is None or candidate.get("source_name") != source_authority:

            raise ValueError("证据候选source_name必须与审核确认的可信source_authority一致")

        evidence = {

            "evidence_kind": metadata.get("evidence_kind"),

            "source_authority": source_authority,

            "evidence_status": metadata.get("evidence_status"),

            "metadata": metadata,

        }

        procedure = {

            "procedure_type": "final_termination",

            "date_semantics": metadata.get("date_semantics"),

            "event_date": event_date,

            "date_status": candidate.get("date_status"),

        }

        result = validate_neeq_date_mapping(

            "actual_termination", "delisting_date",

            procedure=procedure, evidence=evidence,

            relation_type="supports_procedure",

        )

        if not result.get("valid"):

            errors = "; ".join(x.get("message", "") for x in result.get("errors", []))

            raise ValueError(f"实际退市事件证据校验失败: {errors}")

        if candidate.get("evidence_grade") != "official":

            raise ValueError("实际退市事件证据候选的evidence_grade必须为official")

        if item.get("date_status") != "confirmed" or item.get("evidence_grade") != "official":

            raise ValueError("正式实际退市事件自身必须标记date_status=confirmed且evidence_grade=official")

        candidate_url = str(candidate.get("source_url") or "")

        if not candidate_url.startswith("https://"):

            raise ValueError("实际退市事件证据候选必须提供HTTPS官方来源URL")

        if item.get("source_url") != candidate_url:

            raise ValueError("正式实际退市事件source_url必须与已审核证据候选一致")



    def _validate_actual_relisting_event(

        self, item: dict, security_code: str, *, connection: sqlite3.Connection | None = None,

    ) -> None:

        """重新上市事件必须绑定已审核的官方公告证据候选。"""

        from trendradar.market_data.lifecycle_source_registry import (

            is_allowed_url, list_sources,

        )



        candidate_id = str(item.get("evidence_candidate_id") or "").strip()

        if not candidate_id:

            raise ValueError("relisting事件必须提供evidence_candidate_id")



        if connection is None:

            with self.connect() as active_connection:

                row = active_connection.execute(

                    "SELECT * FROM lifecycle_evidence_candidates WHERE candidate_id=?",

                    (candidate_id,),

                ).fetchone()

        else:

            row = connection.execute(

                "SELECT * FROM lifecycle_evidence_candidates WHERE candidate_id=?",

                (candidate_id,),

            ).fetchone()



        if row is None:

            raise ValueError(f"重新上市事件证据候选不存在: {candidate_id}")



        candidate = dict(row)

        if candidate.get("review_status") != "verified":

            raise ValueError("重新上市事件证据候选必须先审核为verified")

        if candidate.get("candidate_kind") != "event":

            raise ValueError("重新上市事件必须关联event类型证据候选")

        if candidate.get("event_type") != "relisting":

            raise ValueError("重新上市事件必须关联relisting类型证据候选")

        if candidate.get("security_code") != security_code:

            raise ValueError("重新上市事件证券代码与证据候选不一致")



        event_date = item.get("event_date")

        if not event_date:

            raise ValueError("正式重新上市事件必须提供event_date")

        if candidate.get("event_date") != event_date:

            raise ValueError("重新上市事件日期必须与已审核证据候选日期完全一致")

        if candidate.get("date_status") != "confirmed":

            raise ValueError("重新上市事件证据候选的date_status必须为confirmed")

        if item.get("date_status") != "confirmed":

            raise ValueError("正式重新上市事件自身必须标记date_status=confirmed")



        if candidate.get("evidence_grade") != "official":

            raise ValueError("重新上市事件证据候选的evidence_grade必须为official")

        if item.get("evidence_grade") != "official":

            raise ValueError("正式重新上市事件自身必须标记evidence_grade=official")



        try:

            payload = json.loads(candidate.get("payload_json") or "{}")

        except (TypeError, ValueError) as exc:

            raise ValueError("重新上市证据候选payload_json无效") from exc



        if not isinstance(payload, dict):

            raise ValueError("重新上市证据候选payload_json必须是对象")



        parsed_evidence = payload.get("parsed_evidence")

        if not isinstance(parsed_evidence, dict):

            raise ValueError("重新上市证据候选缺少parsed_evidence")



        parsed_codes = parsed_evidence.get("security_codes")

        parsed_events = parsed_evidence.get("event_types")

        if not isinstance(parsed_codes, list) or security_code not in parsed_codes:

            raise ValueError("重新上市证据正文解析结果未包含目标证券代码")

        if not isinstance(parsed_events, list) or "relisting" not in parsed_events:

            raise ValueError("重新上市证据正文解析结果未包含relisting事件")



        candidate_url = str(candidate.get("source_url") or "")

        if not candidate_url.startswith("https://"):

            raise ValueError("重新上市事件证据候选必须提供HTTPS官方来源URL")



        matching_source = next(

            (

                source for source in list_sources()

                if source.source_type in {"exchange", "regulator"}

                and source.name == candidate.get("source_name")

                and is_allowed_url(source.source_id, candidate_url)

            ),

            None,

        )

        if matching_source is None:

            raise ValueError("重新上市证据候选必须来自来源注册表中的交易所或监管机构官方域名")



        requested_url = str(payload.get("requested_url") or "")

        final_url = str(payload.get("final_url") or "")

        if (

            not requested_url

            or not is_allowed_url(matching_source.source_id, requested_url)

            or not final_url

            or not is_allowed_url(matching_source.source_id, final_url)

            or final_url != candidate_url

        ):

            raise ValueError("重新上市证据候选请求URL、最终URL与官方来源不一致")



        if item.get("source_url") != candidate_url:

            raise ValueError("正式重新上市事件source_url必须与已审核证据候选一致")

        if item.get("source_title") != candidate.get("source_title"):

            raise ValueError("正式重新上市事件source_title必须与已审核证据候选一致")



    def save_security_lifecycle_events(self, events: Iterable[dict]) -> int:

        """保存证券生命周期事件；外键和 CHECK 约束由 SQLite 最终兜底。"""

        event_types = {"listing", "trading_suspension", "trading_resumption",

                       "delisting_decision", "last_trading_day", "delisting_effective",

                       "transfer_market_entry", "relisting", "code_change", "status_correction", "other"}

        date_statuses = {"confirmed", "approximate", "pending", "unknown"}

        evidence_grades = {"official", "reliable_secondary", "unverified", "unknown"}

        events = list(events)

        rows = []

        for item in events:

            event_id, code, event_type = item.get("event_id"), item.get("security_code"), item.get("event_type")

            if not event_id or not code:

                raise ValueError("event_id 和 security_code 不能为空")

            self._validate_enum(event_type, event_types, "event_type")

            if event_type == "delisting_effective":

                self._validate_actual_delisting_event(item, code)

            elif event_type == "relisting":

                self._validate_actual_relisting_event(item, code)

            self._validate_enum(item.get("date_status", "unknown"), date_statuses, "date_status")

            self._validate_enum(item.get("evidence_grade", "unknown"), evidence_grades, "evidence_grade")

            rows.append((

                event_id, code, item.get("exchange", ""), event_type, item.get("event_date"),

                item.get("decision_issued_date"), item.get("decision_received_date"),

                item.get("last_trading_date"), item.get("delisting_effective_date"),

                item.get("transfer_market_code"), item.get("transfer_market_start_date"),

                item.get("date_status", "unknown"), item.get("evidence_grade", "unknown"),

                item.get("source_title", ""), item.get("source_url", ""),

                item.get("corporate_action_id"), item.get("notes", ""),

            ))

        with self.connect() as connection:

            # 在正式写入事务内再次核验，避免候选审核状态在预校验后发生变化。

            for item in events:

                event_type = item.get("event_type")

                if event_type == "delisting_effective":

                    self._validate_actual_delisting_event(

                        item, item.get("security_code"), connection=connection,

                    )

                elif event_type == "relisting":

                    self._validate_actual_relisting_event(

                        item, item.get("security_code"), connection=connection,

                    )



                # 只要正式事件已经关联证据候选，就不能通过改变传入事件类型

                # 绕过身份保护；检查必须独立于 incoming event_type。

                existing_link = connection.execute(

                    """SELECT 1 FROM security_lifecycle_event_evidence

                    WHERE event_id=? LIMIT 1""",

                    (item["event_id"],),

                ).fetchone()

                if existing_link:

                    existing_event = connection.execute(

                        """SELECT security_code,event_type,event_date,delisting_effective_date

                        FROM security_lifecycle_events WHERE event_id=?""",

                        (item["event_id"],),

                    ).fetchone()

                    incoming_identity = (

                        item.get("security_code"), item.get("event_type"),

                        item.get("event_date"), item.get("delisting_effective_date"),

                    )

                    if existing_event is None or tuple(existing_event) != incoming_identity:

                        raise ValueError(

                            "已有证据关联的正式生命周期事件不可通过UPSERT修改证券身份、事件类型或日期"

                        )

            connection.executemany(

                """INSERT INTO security_lifecycle_events

                (event_id,security_code,exchange,event_type,event_date,decision_issued_date,

                 decision_received_date,last_trading_date,delisting_effective_date,

                 transfer_market_code,transfer_market_start_date,date_status,evidence_grade,

                 source_title,source_url,corporate_action_id,notes)

                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)

                ON CONFLICT(event_id) DO UPDATE SET

                security_code=excluded.security_code,exchange=excluded.exchange,

                event_type=excluded.event_type,event_date=excluded.event_date,

                decision_issued_date=excluded.decision_issued_date,

                decision_received_date=excluded.decision_received_date,

                last_trading_date=excluded.last_trading_date,

                delisting_effective_date=excluded.delisting_effective_date,

                transfer_market_code=excluded.transfer_market_code,

                transfer_market_start_date=excluded.transfer_market_start_date,

                date_status=excluded.date_status,evidence_grade=excluded.evidence_grade,

                source_title=excluded.source_title,source_url=excluded.source_url,

                corporate_action_id=excluded.corporate_action_id,notes=excluded.notes,

                updated_at=CURRENT_TIMESTAMP""", rows)

            connection.executemany(

                """INSERT INTO security_lifecycle_event_evidence

                (event_id,candidate_id,relation_type)

                VALUES(?,?,'supports_procedure')

                ON CONFLICT(event_id,candidate_id,relation_type) DO NOTHING""",

                [

                    (item["event_id"], str(item["evidence_candidate_id"]).strip())

                    for item in events

                    if item.get("event_type") in {"delisting_effective", "relisting"}

                ],

            )

        return len(rows)



    def list_security_lifecycle_events(self, *, security_code: str | None = None,

                                       event_type: str | None = None,

                                       corporate_action_id: str | None = None,

                                       limit: int = 1000) -> list[dict]:

        if limit < 1:

            raise ValueError("limit 必须大于 0")

        clauses, params = [], []

        if security_code is not None:

            clauses.append("security_code=?")

            params.append(security_code)

        if event_type is not None:

            self._validate_enum(event_type, {"listing", "trading_suspension", "trading_resumption",

                "delisting_decision", "last_trading_day", "delisting_effective",

                "transfer_market_entry", "relisting", "code_change", "status_correction", "other"}, "event_type")

            clauses.append("event_type=?")

            params.append(event_type)

        if corporate_action_id is not None:

            clauses.append("corporate_action_id=?")

            params.append(corporate_action_id)

        where = " WHERE " + " AND ".join(clauses) if clauses else ""

        with self.connect() as connection:

            rows = connection.execute(

                "SELECT * FROM security_lifecycle_events" + where +

                " ORDER BY COALESCE(event_date,'') DESC,event_id LIMIT ?",

                (*params, limit),

            ).fetchall()

            return [dict(row) for row in rows]



    def list_security_lifecycle_event_evidence(

        self, *, event_id: str | None = None, candidate_id: str | None = None,

    ) -> list[dict]:

        """查询正式生命周期事件与审核证据候选之间的持久化关联。"""

        clauses, params = [], []

        if event_id is not None:

            clauses.append("event_id=?")

            params.append(event_id)

        if candidate_id is not None:

            clauses.append("candidate_id=?")

            params.append(candidate_id)

        where = " WHERE " + " AND ".join(clauses) if clauses else ""

        with self.connect() as connection:

            rows = connection.execute(

                "SELECT * FROM security_lifecycle_event_evidence" + where +

                " ORDER BY linked_at,event_id,candidate_id",

                params,

            ).fetchall()

            return [dict(row) for row in rows]



    def _validate_listed_successor_relationship(

        self, item: dict, *, connection: sqlite3.Connection,

    ) -> str:

        """验证正式重新上市关系绑定的官方审核候选。"""

        rel_type = item.get("relationship_type")

        successor = int(item.get("is_listed_successor", 0))

        if rel_type != "delisted_then_relisted" and successor != 1:

            return ""

        if rel_type == "delisted_then_relisted" and successor != 1:

            raise ValueError("delisted_then_relisted关系必须标记is_listed_successor=1")



        candidate_id = str(item.get("evidence_candidate_id") or "").strip()

        if not candidate_id:

            raise ValueError("正式重新上市关系必须提供evidence_candidate_id")



        row = connection.execute(

            "SELECT * FROM lifecycle_evidence_candidates WHERE candidate_id=?",

            (candidate_id,),

        ).fetchone()

        if row is None:

            raise ValueError("正式重新上市关系证据候选不存在")

        candidate = dict(row)



        if candidate["review_status"] != "verified":

            raise ValueError("正式关系证据候选必须先审核为verified")

        if candidate["candidate_kind"] != "relationship":

            raise ValueError("正式关系必须关联relationship类型候选")

        if candidate["evidence_grade"] != "official" or item.get("evidence_grade") != "official":

            raise ValueError("正式关系及其证据候选必须为official")



        source = str(item.get("from_security_code") or "").strip()

        target = str(item.get("to_security_code") or "").strip()

        if candidate["security_code"] != source:

            raise ValueError("关系起点与候选security_code不一致")

        if candidate["related_security_code"] != target:

            raise ValueError("关系终点与候选related_security_code不一致")

        if candidate["relationship_type"] != rel_type:

            raise ValueError("关系类型与候选relationship_type不一致")



        effective_date = str(item.get("effective_date") or "").strip()

        if not effective_date or candidate["event_date"] != effective_date:

            raise ValueError("关系effective_date必须与候选event_date一致")

        if candidate["date_status"] != "confirmed":

            raise ValueError("关系证据候选date_status必须为confirmed")



        try:

            payload = json.loads(candidate["payload_json"] or "{}")

        except (TypeError, ValueError) as exc:

            raise ValueError("关系证据候选payload_json无效") from exc

        if not isinstance(payload, dict):

            raise ValueError("关系证据候选payload_json必须为对象")



        parsed = payload.get("parsed_evidence")

        codes = parsed.get("security_codes") if isinstance(parsed, dict) else None

        if not isinstance(codes, list) or source not in codes or target not in codes:

            raise ValueError("证据解析结果必须同时包含关系双方证券代码")

        if payload.get("relationship_direction_inferred") is not False:

            raise ValueError("正式关系方向必须来自明确证据，不能由系统推断")



        hint = payload.get("relationship_hint")

        if not isinstance(hint, dict) or (

            str(hint.get("security_code") or "").strip() != source

            or str(hint.get("related_security_code") or "").strip() != target

            or str(hint.get("relationship_type") or "").strip() != rel_type

        ):

            raise ValueError("关系方向或类型与relationship_hint不一致")



        from trendradar.market_data.lifecycle_source_registry import is_allowed_url, list_sources



        candidate_url = str(candidate["source_url"] or "").strip()

        official_source = next((

            source_info for source_info in list_sources()

            if source_info.source_type in {"exchange", "regulator"}

            and source_info.name == candidate["source_name"]

            and is_allowed_url(source_info.source_id, candidate_url)

        ), None)

        if official_source is None:

            raise ValueError("关系证据必须来自注册表中的交易所或监管机构官方来源")



        requested_url = str(payload.get("requested_url") or "").strip()

        final_url = str(payload.get("final_url") or "").strip()

        if (

            not requested_url

            or not is_allowed_url(official_source.source_id, requested_url)

            or not final_url

            or not is_allowed_url(official_source.source_id, final_url)

            or final_url != candidate_url

        ):

            raise ValueError("关系证据候选请求URL、最终URL与官方来源不一致")

        if str(item.get("source_url") or "").strip() != candidate_url:

            raise ValueError("正式关系source_url必须与候选一致")

        if str(item.get("source_title") or "").strip() != str(candidate["source_title"] or "").strip():

            raise ValueError("正式关系source_title必须与候选一致")



        return candidate_id



    def save_security_relationships(self, relationships: Iterable[dict]) -> int:

        """保存证券关系；正式重新上市关系必须绑定官方审核证据。"""

        relationship_types = {

            "share_swap_merger", "cash_tender_offer", "same_entity_code_change",

            "delisted_transfer", "delisted_then_relisted", "spin_off",

            "merger_into", "restructuring_successor", "other",

        }

        evidence_grades = {"official", "reliable_secondary", "unverified", "unknown"}

        prepared = []



        for item in relationships:

            rid = item.get("relationship_id")

            source = item.get("from_security_code")

            target = item.get("to_security_code")

            rel_type = item.get("relationship_type")

            if not rid or not source or not target:

                raise ValueError("relationship_id、from_security_code、to_security_code不能为空")

            if source == target:

                raise ValueError("证券关系的起点和终点不能相同")

            self._validate_enum(rel_type, relationship_types, "relationship_type")

            self._validate_enum(item.get("evidence_grade", "unknown"), evidence_grades, "evidence_grade")



            successor = item.get("is_listed_successor", 0)

            if successor not in (0, 1, False, True):

                raise ValueError("is_listed_successor必须为0或1")



            prepared.append({

                "item": item,

                "row": (

                    rid, item.get("corporate_action_id"), source, target, rel_type,

                    item.get("effective_date"), item.get("ratio_from"), item.get("ratio_to"),

                    int(successor), item.get("evidence_grade", "unknown"),

                    item.get("source_title", ""), item.get("source_url", ""),

                    item.get("notes", ""),

                ),

            })



        immutable_fields = (

            "corporate_action_id", "from_security_code", "to_security_code",

            "relationship_type", "effective_date", "ratio_from", "ratio_to",

            "is_listed_successor", "evidence_grade", "source_title", "source_url", "notes",

        )



        with self.connect() as connection:

            # 第一阶段：验证整批数据，不执行任何写入。

            for entry in prepared:

                item = entry["item"]

                rid = entry["row"][0]

                candidate_id = self._validate_listed_successor_relationship(

                    item, connection=connection,

                )

                entry["candidate_id"] = candidate_id



                existing = connection.execute(

                    "SELECT * FROM security_relationships WHERE relationship_id=?",

                    (rid,),

                ).fetchone()

                links = connection.execute(

                    """SELECT candidate_id FROM security_relationship_evidence

                    WHERE relationship_id=?""",

                    (rid,),

                ).fetchall()



                linked_ids = {link["candidate_id"] for link in links}

                if linked_ids:

                    if candidate_id not in linked_ids or linked_ids != {candidate_id}:

                        raise ValueError("已关联证据的正式关系不可解除关联或更换证据候选")

                    if existing is None:

                        raise ValueError("关系证据关联记录缺少对应的正式关系主体")

                    for field in immutable_fields:

                        default = 0 if field == "is_listed_successor" else (

                            "" if field in {"source_title", "source_url", "notes"} else None

                        )

                        if existing[field] != item.get(field, default):

                            raise ValueError("已关联证据的正式证券关系身份和内容不可修改")



            # 第二阶段：所有数据验证通过后，统一写入关系及证据关联。

            for entry in prepared:

                connection.execute(

                    """INSERT INTO security_relationships

                    (relationship_id,corporate_action_id,from_security_code,to_security_code,

                     relationship_type,effective_date,ratio_from,ratio_to,is_listed_successor,

                     evidence_grade,source_title,source_url,notes)

                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)

                    ON CONFLICT(relationship_id) DO UPDATE SET

                    corporate_action_id=excluded.corporate_action_id,

                    from_security_code=excluded.from_security_code,

                    to_security_code=excluded.to_security_code,

                    relationship_type=excluded.relationship_type,

                    effective_date=excluded.effective_date,

                    ratio_from=excluded.ratio_from,ratio_to=excluded.ratio_to,

                    is_listed_successor=excluded.is_listed_successor,

                    evidence_grade=excluded.evidence_grade,

                    source_title=excluded.source_title,source_url=excluded.source_url,

                    notes=excluded.notes,updated_at=CURRENT_TIMESTAMP""",

                    entry["row"],

                )



                candidate_id = entry["candidate_id"]

                if candidate_id:

                    connection.execute(

                        """INSERT OR IGNORE INTO security_relationship_evidence

                        (relationship_id,candidate_id,relation_type)

                        VALUES(?,?,'supports_relationship')""",

                        (entry["row"][0], candidate_id),

                    )



        return len(prepared)



    def list_security_relationships(self, *, from_security_code: str | None = None,

                                    to_security_code: str | None = None,

                                    corporate_action_id: str | None = None,

                                    relationship_type: str | None = None,

                                    limit: int = 1000) -> list[dict]:

        if limit < 1:

            raise ValueError("limit 必须大于 0")

        clauses, params = [], []

        if from_security_code is not None:

            clauses.append("from_security_code=?")

            params.append(from_security_code)

        if to_security_code is not None:

            clauses.append("to_security_code=?")

            params.append(to_security_code)

        if corporate_action_id is not None:

            clauses.append("corporate_action_id=?")

            params.append(corporate_action_id)

        if relationship_type is not None:

            self._validate_enum(relationship_type, {"share_swap_merger", "cash_tender_offer",

                "same_entity_code_change", "delisted_transfer", "delisted_then_relisted",

                "spin_off", "merger_into", "restructuring_successor", "other"}, "relationship_type")

            clauses.append("relationship_type=?")

            params.append(relationship_type)

        where = " WHERE " + " AND ".join(clauses) if clauses else ""

        with self.connect() as connection:

            rows = connection.execute(

                "SELECT * FROM security_relationships" + where +

                " ORDER BY COALESCE(effective_date,'') DESC,relationship_id LIMIT ?",

                (*params, limit),

            ).fetchall()

            return [dict(row) for row in rows]



    def list_security_relationship_evidence(

        self, *, relationship_id: str | None = None,

        candidate_id: str | None = None,

    ) -> list[dict]:

        """查询正式证券关系与审核证据候选的关联。"""

        clauses, params = [], []

        if relationship_id is not None:

            clauses.append("relationship_id=?")

            params.append(relationship_id)

        if candidate_id is not None:

            clauses.append("candidate_id=?")

            params.append(candidate_id)

        where = " WHERE " + " AND ".join(clauses) if clauses else ""

        with self.connect() as connection:

            rows = connection.execute(

                "SELECT * FROM security_relationship_evidence" + where

                + " ORDER BY linked_at,relationship_id,candidate_id",

                params,

            ).fetchall()

            return [dict(row) for row in rows]



    def list_corporate_action_evidence(

        self, *, corporate_action_id: str | None = None,

        candidate_id: str | None = None,

    ) -> list[dict]:

        """查询正式公司行为与审核证据候选的关联。"""

        clauses, params = [], []

        if corporate_action_id is not None:

            clauses.append("corporate_action_id=?")

            params.append(corporate_action_id)

        if candidate_id is not None:

            clauses.append("candidate_id=?")

            params.append(candidate_id)

        where = " WHERE " + " AND ".join(clauses) if clauses else ""

        with self.connect() as connection:

            rows = connection.execute(

                "SELECT * FROM corporate_action_evidence" + where

                + " ORDER BY linked_at,corporate_action_id,candidate_id",

                params,

            ).fetchall()

            return [dict(row) for row in rows]



    def save_lifecycle_evidence_candidates(

        self, candidates: Iterable[dict], *, connection: sqlite3.Connection | None = None,

    ) -> int:

        """保存待核验线索；采集行为绝不自动写入正式生命周期事实表。"""

        kinds = {"event", "corporate_action", "relationship"}

        date_statuses = {"confirmed", "approximate", "pending", "unknown"}

        evidence_grades = {"official", "reliable_secondary", "unverified", "unknown"}

        rows = []

        for item in candidates:

            candidate_id = str(item.get("candidate_id") or "").strip()

            source_name = str(item.get("source_name") or "").strip()

            source_title = str(item.get("source_title") or "").strip()

            source_url = str(item.get("source_url") or "").strip()

            retrieved_at = str(item.get("retrieved_at") or "").strip()

            content_sha256 = str(item.get("content_sha256") or "").lower().strip()

            if not all((candidate_id, source_name, source_title, source_url, retrieved_at)):

                raise ValueError("candidate_id、来源名称、标题、URL和采集时间不能为空")

            if len(content_sha256) != 64 or any(ch not in "0123456789abcdef" for ch in content_sha256):

                raise ValueError("content_sha256 必须是64位十六进制SHA-256")

            self._validate_enum(item.get("candidate_kind"), kinds, "candidate_kind")

            self._validate_enum(item.get("date_status", "unknown"), date_statuses, "date_status")

            self._validate_enum(item.get("evidence_grade", "unknown"), evidence_grades, "evidence_grade")

            payload = item.get("payload_json", "{}")

            if isinstance(payload, (dict, list)):

                payload = json.dumps(payload, ensure_ascii=False, sort_keys=True)

            try:

                json.loads(payload)

            except (TypeError, ValueError) as exc:

                raise ValueError("payload_json 必须是有效JSON") from exc

            rows.append((

                candidate_id, item["candidate_kind"], item.get("security_code", ""),

                item.get("related_security_code", ""), item.get("exchange", ""),

                item.get("event_type", ""), item.get("action_type", ""),

                item.get("relationship_type", ""), item.get("event_date", ""),

                item.get("date_status", "unknown"), source_name, source_title, source_url,

                item.get("source_published_at", ""), retrieved_at, content_sha256,

                item.get("evidence_excerpt", ""), payload, item.get("evidence_grade", "unknown"),

            ))

        with self._connection_scope(connection) as connection:

            # 已经支撑正式事件的证据候选视为冻结记录，防止后续更新改变历史证据含义。

            immutable_columns = (

                "candidate_kind", "security_code", "related_security_code", "exchange",

                "event_type", "action_type", "relationship_type", "event_date", "date_status",

                "source_name", "source_title", "source_url", "source_published_at",

                "content_sha256", "evidence_excerpt", "payload_json", "evidence_grade",

            )

            for row in rows:

                candidate_id = row[0]

                existing = connection.execute(

                    "SELECT " + ",".join(immutable_columns) +

                    " FROM lifecycle_evidence_candidates WHERE candidate_id=?",

                    (candidate_id,),

                ).fetchone()

                if existing is None:

                    continue

                linked = connection.execute(

                    """SELECT 1 FROM security_lifecycle_event_evidence

                    WHERE candidate_id=?

                    UNION ALL

                    SELECT 1 FROM security_relationship_evidence

                    WHERE candidate_id=?

                    UNION ALL

                    SELECT 1 FROM corporate_action_evidence

                    WHERE candidate_id=? LIMIT 1""",

                    (candidate_id, candidate_id, candidate_id),

                ).fetchone()

                incoming = (

                    row[1], row[2], row[3], row[4], row[5], row[6], row[7], row[8],

                    row[9], row[10], row[11], row[12], row[13], row[15], row[16], row[17], row[18],

                )

                if linked and tuple(existing) != incoming:

                    raise ValueError("已被正式生命周期事件引用的证据候选不可修改证据内容")

            connection.executemany(

                """INSERT INTO lifecycle_evidence_candidates

                (candidate_id,candidate_kind,security_code,related_security_code,exchange,

                 event_type,action_type,relationship_type,event_date,date_status,source_name,

                 source_title,source_url,source_published_at,retrieved_at,content_sha256,

                 evidence_excerpt,payload_json,evidence_grade)

                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)

                ON CONFLICT(candidate_id) DO UPDATE SET

                candidate_kind=excluded.candidate_kind,security_code=excluded.security_code,

                related_security_code=excluded.related_security_code,exchange=excluded.exchange,

                event_type=excluded.event_type,action_type=excluded.action_type,

                relationship_type=excluded.relationship_type,event_date=excluded.event_date,

                date_status=excluded.date_status,source_name=excluded.source_name,

                source_title=excluded.source_title,source_url=excluded.source_url,

                source_published_at=excluded.source_published_at,retrieved_at=excluded.retrieved_at,

                evidence_excerpt=excluded.evidence_excerpt,payload_json=excluded.payload_json,

                evidence_grade=excluded.evidence_grade,

                review_status=CASE WHEN (lifecycle_evidence_candidates.candidate_kind IS NOT excluded.candidate_kind

                    OR lifecycle_evidence_candidates.security_code IS NOT excluded.security_code

                    OR lifecycle_evidence_candidates.related_security_code IS NOT excluded.related_security_code

                    OR lifecycle_evidence_candidates.exchange IS NOT excluded.exchange

                    OR lifecycle_evidence_candidates.event_type IS NOT excluded.event_type

                    OR lifecycle_evidence_candidates.action_type IS NOT excluded.action_type

                    OR lifecycle_evidence_candidates.relationship_type IS NOT excluded.relationship_type

                    OR lifecycle_evidence_candidates.event_date IS NOT excluded.event_date

                    OR lifecycle_evidence_candidates.date_status IS NOT excluded.date_status

                    OR lifecycle_evidence_candidates.source_name IS NOT excluded.source_name

                    OR lifecycle_evidence_candidates.source_title IS NOT excluded.source_title

                    OR lifecycle_evidence_candidates.source_url IS NOT excluded.source_url

                    OR lifecycle_evidence_candidates.source_published_at IS NOT excluded.source_published_at

                    OR lifecycle_evidence_candidates.content_sha256 IS NOT excluded.content_sha256

                    OR lifecycle_evidence_candidates.evidence_excerpt IS NOT excluded.evidence_excerpt

                    OR lifecycle_evidence_candidates.payload_json IS NOT excluded.payload_json

                    OR lifecycle_evidence_candidates.evidence_grade IS NOT excluded.evidence_grade)

                    THEN 'pending' ELSE lifecycle_evidence_candidates.review_status END,

                reviewer=CASE WHEN (lifecycle_evidence_candidates.candidate_kind IS NOT excluded.candidate_kind

                    OR lifecycle_evidence_candidates.security_code IS NOT excluded.security_code

                    OR lifecycle_evidence_candidates.related_security_code IS NOT excluded.related_security_code

                    OR lifecycle_evidence_candidates.exchange IS NOT excluded.exchange

                    OR lifecycle_evidence_candidates.event_type IS NOT excluded.event_type

                    OR lifecycle_evidence_candidates.action_type IS NOT excluded.action_type

                    OR lifecycle_evidence_candidates.relationship_type IS NOT excluded.relationship_type

                    OR lifecycle_evidence_candidates.event_date IS NOT excluded.event_date

                    OR lifecycle_evidence_candidates.date_status IS NOT excluded.date_status

                    OR lifecycle_evidence_candidates.source_name IS NOT excluded.source_name

                    OR lifecycle_evidence_candidates.source_title IS NOT excluded.source_title

                    OR lifecycle_evidence_candidates.source_url IS NOT excluded.source_url

                    OR lifecycle_evidence_candidates.source_published_at IS NOT excluded.source_published_at

                    OR lifecycle_evidence_candidates.content_sha256 IS NOT excluded.content_sha256

                    OR lifecycle_evidence_candidates.evidence_excerpt IS NOT excluded.evidence_excerpt

                    OR lifecycle_evidence_candidates.payload_json IS NOT excluded.payload_json

                    OR lifecycle_evidence_candidates.evidence_grade IS NOT excluded.evidence_grade)

                    THEN '' ELSE lifecycle_evidence_candidates.reviewer END,

                reviewed_at=CASE WHEN (lifecycle_evidence_candidates.candidate_kind IS NOT excluded.candidate_kind

                    OR lifecycle_evidence_candidates.security_code IS NOT excluded.security_code

                    OR lifecycle_evidence_candidates.related_security_code IS NOT excluded.related_security_code

                    OR lifecycle_evidence_candidates.exchange IS NOT excluded.exchange

                    OR lifecycle_evidence_candidates.event_type IS NOT excluded.event_type

                    OR lifecycle_evidence_candidates.action_type IS NOT excluded.action_type

                    OR lifecycle_evidence_candidates.relationship_type IS NOT excluded.relationship_type

                    OR lifecycle_evidence_candidates.event_date IS NOT excluded.event_date

                    OR lifecycle_evidence_candidates.date_status IS NOT excluded.date_status

                    OR lifecycle_evidence_candidates.source_name IS NOT excluded.source_name

                    OR lifecycle_evidence_candidates.source_title IS NOT excluded.source_title

                    OR lifecycle_evidence_candidates.source_url IS NOT excluded.source_url

                    OR lifecycle_evidence_candidates.source_published_at IS NOT excluded.source_published_at

                    OR lifecycle_evidence_candidates.content_sha256 IS NOT excluded.content_sha256

                    OR lifecycle_evidence_candidates.evidence_excerpt IS NOT excluded.evidence_excerpt

                    OR lifecycle_evidence_candidates.payload_json IS NOT excluded.payload_json

                    OR lifecycle_evidence_candidates.evidence_grade IS NOT excluded.evidence_grade)

                    THEN '' ELSE lifecycle_evidence_candidates.reviewed_at END,

                review_notes=CASE WHEN (lifecycle_evidence_candidates.candidate_kind IS NOT excluded.candidate_kind

                    OR lifecycle_evidence_candidates.security_code IS NOT excluded.security_code

                    OR lifecycle_evidence_candidates.related_security_code IS NOT excluded.related_security_code

                    OR lifecycle_evidence_candidates.exchange IS NOT excluded.exchange

                    OR lifecycle_evidence_candidates.event_type IS NOT excluded.event_type

                    OR lifecycle_evidence_candidates.action_type IS NOT excluded.action_type

                    OR lifecycle_evidence_candidates.relationship_type IS NOT excluded.relationship_type

                    OR lifecycle_evidence_candidates.event_date IS NOT excluded.event_date

                    OR lifecycle_evidence_candidates.date_status IS NOT excluded.date_status

                    OR lifecycle_evidence_candidates.source_name IS NOT excluded.source_name

                    OR lifecycle_evidence_candidates.source_title IS NOT excluded.source_title

                    OR lifecycle_evidence_candidates.source_url IS NOT excluded.source_url

                    OR lifecycle_evidence_candidates.source_published_at IS NOT excluded.source_published_at

                    OR lifecycle_evidence_candidates.content_sha256 IS NOT excluded.content_sha256

                    OR lifecycle_evidence_candidates.evidence_excerpt IS NOT excluded.evidence_excerpt

                    OR lifecycle_evidence_candidates.payload_json IS NOT excluded.payload_json

                    OR lifecycle_evidence_candidates.evidence_grade IS NOT excluded.evidence_grade)

                    THEN '' ELSE lifecycle_evidence_candidates.review_notes END,

                content_sha256=excluded.content_sha256,updated_at=CURRENT_TIMESTAMP""",

                rows,

            )

        return len(rows)



    def list_lifecycle_evidence_candidates(

        self, *, review_status: str | None = None, candidate_kind: str | None = None,

        security_code: str | None = None, evidence_grade: str | None = None,

        limit: int = 500,

    ) -> list[dict]:

        """按审核状态、类型、证券代码筛选候选线索。"""

        if not 1 <= limit <= 5000:

            raise ValueError("limit 必须在1到5000之间")

        clauses, params = [], []

        for field, value, allowed in (

            ("review_status", review_status,

             {"pending", "verified", "rejected", "needs_more_evidence"}),

            ("candidate_kind", candidate_kind, {"event", "corporate_action", "relationship"}),

            ("evidence_grade", evidence_grade,

             {"official", "reliable_secondary", "unverified", "unknown"}),

        ):

            if value is not None:

                self._validate_enum(value, allowed, field)

                clauses.append(f"{field}=?")

                params.append(value)

        if security_code is not None:

            clauses.append("security_code=?")

            params.append(security_code)

        where = " WHERE " + " AND ".join(clauses) if clauses else ""

        with self.connect() as connection:

            rows = connection.execute(

                "SELECT * FROM lifecycle_evidence_candidates" + where +

                " ORDER BY CASE review_status WHEN 'pending' THEN 0 "

                "WHEN 'needs_more_evidence' THEN 1 ELSE 2 END, retrieved_at DESC, candidate_id LIMIT ?",

                (*params, limit),

            ).fetchall()

            return [dict(row) for row in rows]



    def review_lifecycle_evidence_candidate(

        self, candidate_id: str, *, review_status: str, reviewer: str,

        reviewed_at: str, review_notes: str = "",

    ) -> None:

        """只更新候选线索审核结果；verified 不等于自动晋升为正式事实。"""

        self._validate_enum(

            review_status, {"pending", "verified", "rejected", "needs_more_evidence"},

            "review_status",

        )

        if not candidate_id or not reviewer.strip() or not reviewed_at.strip():

            raise ValueError("candidate_id、审核人和审核时间不能为空")

        with self.connect() as connection:

            linked = connection.execute(

                """SELECT 1 FROM security_lifecycle_event_evidence

                WHERE candidate_id=?

                UNION ALL

                SELECT 1 FROM security_relationship_evidence

                WHERE candidate_id=?

                UNION ALL

                SELECT 1 FROM corporate_action_evidence

                WHERE candidate_id=? LIMIT 1""",

                (candidate_id, candidate_id, candidate_id),

            ).fetchone()

            if linked and review_status != "verified":

                raise ValueError("已被正式生命周期事件引用的证据候选不得降级或撤销verified状态")

            cursor = connection.execute(

                """UPDATE lifecycle_evidence_candidates SET review_status=?,reviewer=?,

                reviewed_at=?,review_notes=?,updated_at=CURRENT_TIMESTAMP

                WHERE candidate_id=?""",

                (review_status, reviewer.strip(), reviewed_at.strip(), review_notes, candidate_id),

            )

            if cursor.rowcount != 1:

                raise ValueError(f"生命周期证据候选不存在: {candidate_id}")



    def save_neeq_issuer_identity_candidates(

        self, candidates: Iterable[dict], *, connection: sqlite3.Connection | None = None,

    ) -> int:

        """保存NEEQ公告元数据身份候选；即使审核为verified也不自动创建发行人主档。"""

        rows = []

        for item in candidates:

            candidate_id = str(item.get("identity_candidate_id") or "").strip()

            company_code = str(item.get("company_code") or "").strip()

            company_name = str(item.get("company_name") or "").strip()

            attachment_url = str(item.get("attachment_url") or "").strip()

            metadata_source_url = str(item.get("metadata_source_url") or "").strip()

            response_hash = str(item.get("metadata_response_sha256") or "").lower().strip()

            retrieved_at = str(item.get("retrieved_at") or "").strip()

            if not candidate_id or len(company_code) != 6 or not company_code.isdigit():

                raise ValueError("身份候选必须提供候选ID和六位数字company_code")

            if not company_name or not attachment_url.startswith("https://") or not metadata_source_url.startswith("https://"):

                raise ValueError("身份候选必须提供企业名称和HTTPS附件/元数据来源URL")

            if len(response_hash) != 64 or any(ch not in "0123456789abcdef" for ch in response_hash):

                raise ValueError("metadata_response_sha256 必须是64位十六进制SHA-256")

            if not retrieved_at:

                raise ValueError("retrieved_at 不能为空")

            raw_record = item.get("raw_record", {})

            if not isinstance(raw_record, dict):

                raise ValueError("raw_record 必须是对象")

            rows.append((

                candidate_id, company_code, company_name,

                str(item.get("disclosure_title") or ""),

                str(item.get("publish_date") or ""), attachment_url,

                metadata_source_url, response_hash, retrieved_at,

                json.dumps(raw_record, ensure_ascii=False, sort_keys=True),

            ))

        with self._connection_scope(connection) as connection:

            connection.executemany(

                """INSERT INTO neeq_issuer_identity_candidates

                (identity_candidate_id,company_code,company_name,disclosure_title,publish_date,

                 attachment_url,metadata_source_url,metadata_response_sha256,retrieved_at,raw_record_json)

                VALUES(?,?,?,?,?,?,?,?,?,?)

                ON CONFLICT(identity_candidate_id) DO UPDATE SET

                company_code=excluded.company_code,company_name=excluded.company_name,

                disclosure_title=excluded.disclosure_title,publish_date=excluded.publish_date,

                attachment_url=excluded.attachment_url,metadata_source_url=excluded.metadata_source_url,

                metadata_response_sha256=excluded.metadata_response_sha256,

                retrieved_at=excluded.retrieved_at,raw_record_json=excluded.raw_record_json,

                review_status=CASE WHEN neeq_issuer_identity_candidates.metadata_response_sha256

                    <> excluded.metadata_response_sha256 THEN 'pending'

                    ELSE neeq_issuer_identity_candidates.review_status END,

                reviewer=CASE WHEN neeq_issuer_identity_candidates.metadata_response_sha256

                    <> excluded.metadata_response_sha256 THEN '' ELSE neeq_issuer_identity_candidates.reviewer END,

                reviewed_at=CASE WHEN neeq_issuer_identity_candidates.metadata_response_sha256

                    <> excluded.metadata_response_sha256 THEN '' ELSE neeq_issuer_identity_candidates.reviewed_at END,

                review_notes=CASE WHEN neeq_issuer_identity_candidates.metadata_response_sha256

                    <> excluded.metadata_response_sha256 THEN '' ELSE neeq_issuer_identity_candidates.review_notes END,

                updated_at=CURRENT_TIMESTAMP""", rows)

        return len(rows)



    def save_neeq_lifecycle_candidate_batch(

        self, identity_candidates: Iterable[dict],

        lifecycle_candidates: Iterable[dict],

    ) -> dict[str, int | bool]:

        """Atomically persist both NEEQ review queues and verify committed rows by ID."""

        identity_rows = list(identity_candidates)

        lifecycle_rows = list(lifecycle_candidates)

        identity_ids = [str(row.get("identity_candidate_id") or "").strip() for row in identity_rows]

        lifecycle_ids = [str(row.get("candidate_id") or "").strip() for row in lifecycle_rows]

        if any(not value for value in identity_ids + lifecycle_ids):

            raise ValueError("NEEQ候选批次中的候选ID不得为空")



        with self.connect() as connection:

            identity_saved = self.save_neeq_issuer_identity_candidates(

                identity_rows, connection=connection,

            )

            lifecycle_saved = self.save_lifecycle_evidence_candidates(

                lifecycle_rows, connection=connection,

            )

            for table, column, expected_ids in (

                ("neeq_issuer_identity_candidates", "identity_candidate_id", identity_ids),

                ("lifecycle_evidence_candidates", "candidate_id", lifecycle_ids),

            ):

                if not expected_ids:

                    continue

                placeholders = ",".join("?" for _ in expected_ids)

                found = {

                    row[0] for row in connection.execute(

                        f"SELECT {column} FROM {table} WHERE {column} IN ({placeholders})",

                        expected_ids,

                    ).fetchall()

                }

                if found != set(expected_ids):

                    raise RuntimeError(f"NEEQ候选批次事务内回读不完整: {table}")



        # Verify again through a fresh connection after COMMIT, not the write transaction.

        with self.connect() as connection:

            for table, column, expected_ids in (

                ("neeq_issuer_identity_candidates", "identity_candidate_id", identity_ids),

                ("lifecycle_evidence_candidates", "candidate_id", lifecycle_ids),

            ):

                if not expected_ids:

                    continue

                placeholders = ",".join("?" for _ in expected_ids)

                found = {

                    row[0] for row in connection.execute(

                        f"SELECT {column} FROM {table} WHERE {column} IN ({placeholders})",

                        expected_ids,

                    ).fetchall()

                }

                if found != set(expected_ids):

                    raise RuntimeError(f"NEEQ候选提交后回读不完整: {table}")



        return {

            "identity_candidates_saved": identity_saved,

            "lifecycle_candidates_saved": lifecycle_saved,

            "readback_verified": True,

        }



    def list_neeq_issuer_identity_candidates(

        self, *, review_status: str | None = None, company_code: str | None = None,

        limit: int = 500,

    ) -> list[dict]:

        if not 1 <= limit <= 5000:

            raise ValueError("limit 必须在1到5000之间")

        clauses, params = [], []

        if review_status is not None:

            self._validate_enum(review_status, {"pending", "verified", "rejected", "needs_more_evidence"}, "review_status")

            clauses.append("review_status=?")

            params.append(review_status)

        if company_code is not None:

            if len(company_code) != 6 or not company_code.isdigit():

                raise ValueError("company_code 必须是六位数字")

            clauses.append("company_code=?")

            params.append(company_code)

        where = " WHERE " + " AND ".join(clauses) if clauses else ""

        with self.connect() as connection:

            rows = connection.execute(

                "SELECT * FROM neeq_issuer_identity_candidates" + where +

                " ORDER BY CASE review_status WHEN 'pending' THEN 0 "

                "WHEN 'needs_more_evidence' THEN 1 ELSE 2 END,retrieved_at DESC LIMIT ?",

                (*params, limit),

            ).fetchall()

            result = [dict(row) for row in rows]

            for item in result:

                item["raw_record"] = json.loads(item.pop("raw_record_json"))

            return result



    def review_neeq_issuer_identity_candidate(

        self, identity_candidate_id: str, *, review_status: str,

        reviewer: str, reviewed_at: str, review_notes: str = "",

    ) -> None:

        """审核身份候选；verified仅表示候选证据通过审核，不自动晋升主档。"""

        self._validate_enum(

            review_status, {"pending", "verified", "rejected", "needs_more_evidence"},

            "review_status",

        )

        if not identity_candidate_id or not reviewer.strip() or not reviewed_at.strip():

            raise ValueError("候选ID、审核人和审核时间不能为空")

        with self.connect() as connection:

            cursor = connection.execute(

                """UPDATE neeq_issuer_identity_candidates SET review_status=?,reviewer=?,

                reviewed_at=?,review_notes=?,updated_at=CURRENT_TIMESTAMP

                WHERE identity_candidate_id=?""",

                (review_status, reviewer.strip(), reviewed_at.strip(), review_notes, identity_candidate_id),

            )

            if cursor.rowcount != 1:

                raise ValueError(f"NEEQ身份候选不存在: {identity_candidate_id}")



    def upsert_neeq_issuer_master(self, issuers: Iterable[dict]) -> int:

        """显式写入已核验的NEEQ发行人主档；不接受A股security_master外键或自动提升。"""

        rows = []

        for item in issuers:

            code = str(item.get("company_code") or "").strip()

            name = str(item.get("current_name") or "").strip()

            source_name = str(item.get("source_name") or "").strip()

            source_url = str(item.get("source_url") or "").strip()

            source_hash = str(item.get("source_sha256") or "").lower().strip()

            retrieved_at = str(item.get("source_retrieved_at") or "").strip()

            if len(code) != 6 or not code.isdigit() or not name:

                raise ValueError("NEEQ发行人主档必须提供六位company_code和current_name")

            if not source_name or not source_url.startswith("https://") or not retrieved_at:

                raise ValueError("NEEQ发行人主档必须提供官方来源名称、HTTPS URL和采集时间")

            if len(source_hash) != 64 or any(ch not in "0123456789abcdef" for ch in source_hash):

                raise ValueError("source_sha256 必须是64位十六进制SHA-256")

            self._validate_enum(item.get("market_layer", "unknown"), {"base", "innovation", "unknown"}, "market_layer")

            self._validate_enum(item.get("issuer_status", "unknown"), {"active", "delisting_arrangement", "terminated", "unknown"}, "issuer_status")

            rows.append((code, name, str(item.get("full_name") or ""),

                item.get("market_layer", "unknown"), item.get("issuer_status", "unknown"),

                source_name, source_url, source_hash, retrieved_at, str(item.get("notes") or "")))

        with self.connect() as connection:

            connection.executemany(

                """INSERT INTO neeq_issuer_master

                (company_code,current_name,full_name,market_layer,issuer_status,source_name,

                 source_url,source_sha256,source_retrieved_at,notes)

                VALUES(?,?,?,?,?,?,?,?,?,?)

                ON CONFLICT(company_code) DO UPDATE SET

                current_name=excluded.current_name,full_name=excluded.full_name,

                market_layer=excluded.market_layer,issuer_status=excluded.issuer_status,

                source_name=excluded.source_name,source_url=excluded.source_url,

                source_sha256=excluded.source_sha256,source_retrieved_at=excluded.source_retrieved_at,

                notes=excluded.notes,updated_at=CURRENT_TIMESTAMP""", rows)

        return len(rows)



    def save_neeq_issuer_aliases(self, aliases: Iterable[dict]) -> int:

        """保存NEEQ发行人名称别名；默认pending，只有人工核验后才可用于名称匹配。"""

        rows = []

        for item in aliases:

            alias_id = str(item.get("alias_id") or "").strip()

            code = str(item.get("company_code") or "").strip()

            name = str(item.get("alias_name") or "").strip()

            alias_type = item.get("alias_type", "historical_name")

            if not alias_id or len(code) != 6 or not code.isdigit() or not name:

                raise ValueError("别名必须提供alias_id、六位company_code和alias_name")

            self._validate_enum(alias_type, {"historical_name", "short_name", "full_name", "other"}, "alias_type")

            self._validate_enum(item.get("review_status", "pending"), {"pending", "verified", "rejected"}, "review_status")

            rows.append((alias_id, code, name, alias_type, str(item.get("valid_from") or ""),

                str(item.get("valid_to") or ""), item.get("review_status", "pending"),

                str(item.get("source_name") or ""), str(item.get("source_url") or ""),

                str(item.get("source_sha256") or ""), str(item.get("notes") or "")))

        with self.connect() as connection:

            connection.executemany(

                """INSERT INTO neeq_issuer_aliases

                (alias_id,company_code,alias_name,alias_type,valid_from,valid_to,review_status,

                 source_name,source_url,source_sha256,notes)

                VALUES(?,?,?,?,?,?,?,?,?,?,?)

                ON CONFLICT(alias_id) DO UPDATE SET

                alias_name=excluded.alias_name,alias_type=excluded.alias_type,

                valid_from=excluded.valid_from,valid_to=excluded.valid_to,

                review_status=excluded.review_status,source_name=excluded.source_name,

                source_url=excluded.source_url,source_sha256=excluded.source_sha256,

                notes=excluded.notes,updated_at=CURRENT_TIMESTAMP""", rows)

        return len(rows)



    def list_neeq_issuer_aliases(

        self, *, company_code: str | None = None, alias_name: str | None = None,

        review_status: str | None = None, limit: int = 1000,

    ) -> list[dict]:

        if not 1 <= limit <= 5000:

            raise ValueError("limit 必须在1到5000之间")

        clauses, params = [], []

        if company_code is not None:

            clauses.append("company_code=?")

            params.append(company_code)

        if alias_name is not None:

            clauses.append("alias_name=?")

            params.append(alias_name)

        if review_status is not None:

            self._validate_enum(review_status, {"pending", "verified", "rejected"}, "review_status")

            clauses.append("review_status=?")

            params.append(review_status)

        where = " WHERE " + " AND ".join(clauses) if clauses else ""

        with self.connect() as connection:

            rows = connection.execute(

                "SELECT * FROM neeq_issuer_aliases" + where +

                " ORDER BY valid_from DESC,alias_id LIMIT ?", (*params, limit)

            ).fetchall()

            return [dict(row) for row in rows]



    def get_neeq_issuer(self, company_code: str) -> dict | None:

        if len(company_code) != 6 or not company_code.isdigit():

            raise ValueError("company_code 必须是六位数字")

        with self.connect() as connection:

            row = connection.execute(

                "SELECT * FROM neeq_issuer_master WHERE company_code=?", (company_code,)

            ).fetchone()

            return dict(row) if row else None





    @staticmethod

    def _neeq_sha256(value: str) -> str:

        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()

        return digest



    @staticmethod

    def _neeq_json(value: object) -> str:

        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))



    def save_neeq_termination_cases(

        self, cases: Iterable[dict], *, connection: sqlite3.Connection | None = None,

    ) -> int:

        """幂等保存NEEQ终止挂牌调查案件；原始快照哈希不一致时拒绝覆盖。"""

        rows = []

        for item in cases:

            case_id = str(item.get("case_id") or "").strip()

            code = str(item.get("company_code") or "").strip()

            if not case_id or len(code) != 6 or not code.isdigit():

                raise ValueError("案件必须提供case_id和六位数字company_code")

            raw_record = item.get("raw_record")

            if not isinstance(raw_record, dict):

                raise ValueError("raw_record必须是JSON对象")

            raw_json = self._neeq_json(raw_record)

            raw_hash = self._neeq_sha256(raw_json)

            supplied_hash = str(item.get("raw_record_sha256") or "").strip().lower()

            if supplied_hash and supplied_hash != raw_hash:

                raise ValueError("raw_record_sha256与原始记录内容不一致")

            status = item.get("case_status", "pending_review")

            self._validate_enum(

                status,

                {"pending_review", "evidence_gathering", "ready_for_review",

                 "reviewed", "closed", "invalid"},

                "case_status",

            )

            rows.append((

                case_id, code, str(item.get("company_name_snapshot") or ""),

                str(item.get("source_record_id") or ""), str(item.get("source_api") or ""),

                str(item.get("interface_result_date") or ""),

                str(item.get("interface_create_at") or ""), raw_json, raw_hash, status,

            ))

        if not rows:

            return 0

        with self._connection_scope(connection) as connection:

            for row in rows:

                existing = connection.execute(

                    "SELECT raw_record_sha256 FROM neeq_termination_case WHERE case_id=?",

                    (row[0],),

                ).fetchone()

                if existing and existing["raw_record_sha256"] != row[8]:

                    raise ValueError(f"案件ID对应的原始快照发生变化，拒绝覆盖: {row[0]}")

            connection.executemany(

                """INSERT OR IGNORE INTO neeq_termination_case

                (case_id,company_code,company_name_snapshot,source_record_id,source_api,

                 interface_result_date,interface_create_at,raw_record_json,raw_record_sha256,case_status)

                VALUES(?,?,?,?,?,?,?,?,?,?)""",

                rows,

            )

            for row in rows:

                found = connection.execute(

                    "SELECT raw_record_sha256 FROM neeq_termination_case WHERE case_id=?",

                    (row[0],),

                ).fetchone()

                if not found or found["raw_record_sha256"] != row[8]:

                    raise RuntimeError(f"案件提交后回读校验失败: {row[0]}")

        return len(rows)



    def save_neeq_termination_evidence(

        self, evidence: Iterable[dict], *, connection: sqlite3.Connection | None = None,

    ) -> int:

        """幂等保存证据元数据；相同ID但内容哈希不同则拒绝覆盖。"""

        rows = []

        for item in evidence:

            evidence_id = str(item.get("evidence_id") or "").strip()

            source_url = str(item.get("source_url") or "").strip()

            retrieved_at = str(item.get("retrieved_at") or "").strip()

            if not evidence_id or not source_url.startswith("https://") or not retrieved_at:

                raise ValueError("证据必须提供ID、HTTPS来源URL和采集时间")

            self._validate_enum(item.get("evidence_kind"), {

                "batch_notice", "formal_decision", "review_application", "review_decision",

                "supplementary_decision", "final_termination_notice", "transfer_exit_record",

                "issuer_notice", "sponsor_notice", "third_party_lead", "other",

            }, "evidence_kind")

            self._validate_enum(item.get("source_authority", "unknown"), {

                "neeq_official", "issuer_official", "sponsor_official",

                "government_or_registry", "reliable_secondary", "third_party", "unknown",

            }, "source_authority")

            self._validate_enum(item.get("evidence_status", "located"), {

                "located", "downloaded", "extracted", "crosschecked", "unverified", "rejected",

            }, "evidence_status")

            content_hash = str(item.get("content_sha256") or "").lower().strip()

            if content_hash and (

                len(content_hash) != 64 or any(ch not in "0123456789abcdef" for ch in content_hash)

            ):

                raise ValueError("content_sha256必须是64位十六进制SHA-256")

            metadata = item.get("metadata", {})

            if not isinstance(metadata, dict):

                raise ValueError("metadata必须是JSON对象")

            rows.append((

                evidence_id, item["evidence_kind"], item.get("source_authority", "unknown"),

                str(item.get("notice_number") or ""), str(item.get("document_title") or ""),

                source_url, str(item.get("published_date") or ""), retrieved_at, content_hash,

                item.get("evidence_status", "located"), str(item.get("content_excerpt") or ""),

                self._neeq_json(metadata),

            ))

        if not rows:

            return 0

        with self._connection_scope(connection) as connection:

            for row in rows:

                existing = connection.execute(

                    "SELECT source_url,content_sha256 FROM neeq_termination_evidence WHERE evidence_id=?",

                    (row[0],),

                ).fetchone()

                if existing and (

                    existing["source_url"] != row[5] or existing["content_sha256"] != row[8]

                ):

                    raise ValueError(f"证据ID内容冲突，拒绝覆盖: {row[0]}")

            connection.executemany(

                """INSERT OR IGNORE INTO neeq_termination_evidence

                (evidence_id,evidence_kind,source_authority,notice_number,document_title,

                 source_url,published_date,retrieved_at,content_sha256,evidence_status,

                 content_excerpt,metadata_json)

                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",

                rows,

            )

            for row in rows:

                found = connection.execute(

                    "SELECT source_url,content_sha256 FROM neeq_termination_evidence WHERE evidence_id=?",

                    (row[0],),

                ).fetchone()

                if not found or found["source_url"] != row[5] or found["content_sha256"] != row[8]:

                    raise RuntimeError(f"证据提交后回读校验失败: {row[0]}")

        return len(rows)



    def save_neeq_termination_procedures(

        self, procedures: Iterable[dict], *, connection: sqlite3.Connection | None = None,

    ) -> int:

        """保存程序节点；日期语义与日期核验状态必须显式分开。"""

        rows = []

        for item in procedures:

            procedure_id = str(item.get("procedure_id") or "").strip()

            case_id = str(item.get("case_id") or "").strip()

            if not procedure_id or not case_id:

                raise ValueError("程序节点必须提供procedure_id和case_id")

            self._validate_enum(item.get("procedure_type"), {

                "decision_issued", "decision_received", "review_filed", "review_accepted",

                "review_rejected", "supplementary_decision", "conditional_termination",

                "final_termination", "transfer_market_entry", "transfer_exit", "other",

            }, "procedure_type")

            self._validate_enum(item.get("date_semantics", "unknown"), {

                "decision_issued", "decision_received", "announcement", "conditional_termination",

                "last_trading_day", "actual_termination", "transfer_start", "transfer_exit", "unknown",

            }, "date_semantics")

            self._validate_enum(item.get("date_status", "unknown"), {

                "confirmed", "approximate", "pending", "unknown",

            }, "date_status")

            rows.append((

                procedure_id, case_id, item["procedure_type"], str(item.get("event_date") or ""),

                item.get("date_semantics", "unknown"), item.get("date_status", "unknown"),

                str(item.get("notes") or ""),

            ))

        if not rows:

            return 0

        with self._connection_scope(connection) as connection:

            connection.executemany(

                """INSERT OR IGNORE INTO neeq_termination_procedure

                (procedure_id,case_id,procedure_type,event_date,date_semantics,date_status,notes)

                VALUES(?,?,?,?,?,?,?)""",

                rows,

            )

            for row in rows:

                found = connection.execute(

                    "SELECT case_id,procedure_type,event_date,date_semantics,date_status "

                    "FROM neeq_termination_procedure WHERE procedure_id=?",

                    (row[0],),

                ).fetchone()

                if not found or tuple(found) != tuple(row[1:6]):

                    raise ValueError(f"程序节点ID冲突或案件不存在: {row[0]}")

        return len(rows)



    def link_neeq_termination_evidence(

        self, links: Iterable[dict], *, connection: sqlite3.Connection | None = None,

    ) -> int:

        """关联案件、证据及可选程序节点，外键约束负责拒绝孤立引用。"""

        rows = []

        for item in links:

            link_id = str(item.get("link_id") or "").strip()

            case_id = str(item.get("case_id") or "").strip()

            evidence_id = str(item.get("evidence_id") or "").strip()

            relation = item.get("relation_type", "supports_case")

            if not link_id or not case_id or not evidence_id:

                raise ValueError("证据关联必须提供link_id、case_id和evidence_id")

            self._validate_enum(

                relation, {"supports_case", "supports_procedure", "contradicts", "context_only"},

                "relation_type",

            )

            procedure_id = str(item.get("procedure_id") or "").strip() or None

            if relation == "supports_procedure" and not procedure_id:

                raise ValueError("supports_procedure关联必须提供procedure_id")

            rows.append((link_id, case_id, evidence_id, procedure_id, relation, str(item.get("notes") or "")))

        if not rows:

            return 0

        with self._connection_scope(connection) as connection:

            connection.executemany(

                """INSERT OR IGNORE INTO neeq_termination_evidence_link

                (link_id,case_id,evidence_id,procedure_id,relation_type,notes)

                VALUES(?,?,?,?,?,?)""",

                rows,

            )

            for row in rows:

                found = connection.execute(

                    "SELECT case_id,evidence_id,procedure_id,relation_type "

                    "FROM neeq_termination_evidence_link WHERE link_id=?",

                    (row[0],),

                ).fetchone()

                if not found or tuple(found) != tuple(row[1:5]):

                    raise ValueError(f"证据关联ID冲突或引用不存在: {row[0]}")

        return len(rows)



    def record_neeq_termination_evidence_search(

        self, search: dict, *, connection: sqlite3.Connection | None = None,

    ) -> int:

        """追加一次证据检索状态；不覆盖历史检索，也不确认实际终止挂牌事实。"""

        search_id = str(search.get("search_id") or "").strip()

        case_id = str(search.get("case_id") or "").strip()

        evidence_kind = search.get("evidence_kind")

        search_status = search.get("search_status")

        searched_at = str(search.get("searched_at") or "").strip()

        if not search_id or not case_id or not searched_at:

            raise ValueError("检索记录必须提供search_id、case_id和searched_at")

        self._validate_enum(evidence_kind, {

            "batch_notice", "formal_decision", "review_application", "review_decision",

            "supplementary_decision", "final_termination_notice", "transfer_exit_record",

            "issuer_notice", "sponsor_notice", "third_party_lead", "other",

        }, "evidence_kind")

        self._validate_enum(search_status, {

            "not_searched", "searched_not_found", "found_not_registered",

            "registered", "manually_verified",

        }, "search_status")

        try:

            parsed = datetime.fromisoformat(searched_at.replace("Z", "+00:00"))

            if parsed.tzinfo is None:

                raise ValueError("missing timezone")

        except ValueError as exc:

            raise ValueError("searched_at必须是包含时区偏移的ISO 8601日期时间") from exc

        urls = search.get("source_urls", [])

        if not isinstance(urls, list) or any(

            not isinstance(url, str) or not url.startswith("https://") for url in urls

        ):

            raise ValueError("source_urls必须是HTTPS URL数组")

        row = (

            search_id, case_id, evidence_kind, search_status, searched_at,

            str(search.get("search_scope") or ""), str(search.get("search_notes") or ""),

            self._neeq_json(urls), str(search.get("reviewer") or ""),

        )

        with self._connection_scope(connection) as connection:

            if not connection.execute(

                "SELECT 1 FROM neeq_termination_case WHERE case_id=?", (case_id,),

            ).fetchone():

                raise ValueError(f"NEEQ案件不存在: {case_id}")

            connection.execute(

                """INSERT OR IGNORE INTO neeq_termination_evidence_search

                (search_id,case_id,evidence_kind,search_status,searched_at,search_scope,

                 search_notes,source_urls_json,reviewer)

                VALUES(?,?,?,?,?,?,?,?,?)""",

                row,

            )

            found = connection.execute(

                """SELECT case_id,evidence_kind,search_status,searched_at,search_scope,

                          search_notes,source_urls_json,reviewer

                FROM neeq_termination_evidence_search WHERE search_id=?""",

                (search_id,),

            ).fetchone()

            if not found or tuple(found) != tuple(row[1:]):

                raise ValueError(f"检索记录ID冲突或案件不存在: {search_id}")

        return 1



    def list_neeq_termination_evidence_searches(

        self, *, case_id: str | None = None, evidence_kind: str | None = None,

        limit: int = 500,

    ) -> list[dict]:

        """查询证据检索历史；结果按案件、证据类型和检索时间排序。"""

        if not 1 <= limit <= 5000:

            raise ValueError("limit必须在1到5000之间")

        clauses, params = [], []

        if case_id is not None:

            clauses.append("case_id=?")

            params.append(case_id)

        if evidence_kind is not None:

            self._validate_enum(evidence_kind, {

                "batch_notice", "formal_decision", "review_application", "review_decision",

                "supplementary_decision", "final_termination_notice", "transfer_exit_record",

                "issuer_notice", "sponsor_notice", "third_party_lead", "other",

            }, "evidence_kind")

            clauses.append("evidence_kind=?")

            params.append(evidence_kind)

        where = " WHERE " + " AND ".join(clauses) if clauses else ""

        with self.connect() as connection:

            rows = connection.execute(

                "SELECT * FROM neeq_termination_evidence_search" + where

                + " ORDER BY case_id,evidence_kind,searched_at,search_id LIMIT ?",

                (*params, limit),

            ).fetchall()

            result = []

            for row in rows:

                item = dict(row)

                item["source_urls"] = json.loads(item.pop("source_urls_json") or "[]")

                result.append(item)

            return result



    def record_neeq_termination_review(self, review: dict) -> int:

        """追加人工审核历史，不覆盖旧审核结论。"""

        case_id = str(review.get("case_id") or "").strip()

        if not case_id:

            raise ValueError("审核记录必须提供case_id")

        self._validate_enum(review.get("review_status", "pending"), {

            "pending", "verified", "rejected", "needs_more_evidence",

        }, "review_status")

        if not str(review.get("reviewer") or "").strip() or not str(review.get("reviewed_at") or "").strip():

            raise ValueError("审核记录必须提供审核人和审核时间")

        conclusion = str(review.get("conclusion_code") or "")

        if conclusion == "actual_termination_confirmed":

            raise ValueError("此台账接口不允许直接确认正式实际终止挂牌事实")

        with self.connect() as connection:

            cursor = connection.execute(

                """INSERT INTO neeq_termination_review

                (case_id,evidence_id,procedure_id,review_status,conclusion_code,

                 reviewer,reviewed_at,review_notes)

                VALUES(?,?,?,?,?,?,?,?)""",

                (case_id, review.get("evidence_id"), review.get("procedure_id"),

                 review.get("review_status", "pending"), conclusion,

                 review["reviewer"].strip(), review["reviewed_at"].strip(),

                 str(review.get("review_notes") or "")),

            )

            return int(cursor.lastrowid)



    def list_neeq_termination_cases(

        self, *, company_code: str | None = None, case_status: str | None = None,

        limit: int = 500,

    ) -> list[dict]:

        if not 1 <= limit <= 5000:

            raise ValueError("limit必须在1到5000之间")

        clauses, params = [], []

        if company_code is not None:

            if len(company_code) != 6 or not company_code.isdigit():

                raise ValueError("company_code必须是六位数字")

            clauses.append("company_code=?")

            params.append(company_code)

        if case_status is not None:

            self._validate_enum(case_status, {

                "pending_review", "evidence_gathering", "ready_for_review",

                "reviewed", "closed", "invalid",

            }, "case_status")

            clauses.append("case_status=?")

            params.append(case_status)

        where = " WHERE " + " AND ".join(clauses) if clauses else ""

        with self.connect() as connection:

            result = []

            for row in connection.execute(

                "SELECT * FROM neeq_termination_case" + where +

                " ORDER BY interface_result_date,company_code,case_id LIMIT ?",

                (*params, limit),

            ).fetchall():

                item = dict(row)

                item["raw_record"] = json.loads(item.pop("raw_record_json"))

                result.append(item)

            return result



    def save_radar_run(self, run_at: str, candidate_count: int, pushed_count: int,

                       source_status: str, notes: str = "") -> None:

        with self.connect() as connection:

            connection.execute(

                """INSERT INTO radar_runs

                (run_at,candidate_count,pushed_count,source_status,notes)

                VALUES(?,?,?,?,?)""",

                (run_at,candidate_count,pushed_count,source_status,notes),

            )

