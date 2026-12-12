# 本脚本用于手动抽样验证东方财富公开批量行情接口，不参与日常新闻采集或自动推送。
"""Manually smoke-test the Eastmoney quote endpoint with a small A-share sample."""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
import pytz

from trendradar.market_data.models import Security
from trendradar.market_data.quote_fetcher import EastmoneyBatchQuoteProvider, QuoteFetcher, QuoteSourceError


MAX_CODES = 10
TIMEOUT = (5.0, 20.0)
TRANSIENT_ERRORS = {"Timeout", "ConnectTimeout", "ReadTimeout", "ConnectionError"}


def parse_codes(raw: str) -> list[str]:
    codes = list(dict.fromkeys(item.strip() for item in raw.split(",") if item.strip()))
    invalid = [code for code in codes if len(code) != 6 or not code.isascii() or not code.isdigit()]
    if invalid:
        raise ValueError("证券代码必须是六位 ASCII 数字")
    if not codes:
        raise ValueError("至少提供一个证券代码")
    if len(codes) > MAX_CODES:
        raise ValueError(f"抽样最多允许 {MAX_CODES} 个不同的代码")
    return codes


def _quote_age_seconds(timestamp: str, collected_at: datetime) -> int | None:
    """Return quote age in seconds; malformed or timezone-naive timestamps are invalid."""
    try:
        parsed = datetime.fromisoformat(timestamp)
        if parsed.tzinfo is None:
            return None
        age = (collected_at - parsed.astimezone(timezone.utc)).total_seconds()
        if age < -60:
            return None
        return max(0, int(age))
    except (TypeError, ValueError, OverflowError):
        return None


def _freshness_status(age_seconds: int | None, max_age_seconds: int) -> str:
    if age_seconds is None:
        return "invalid"
    return "fresh" if age_seconds <= max_age_seconds else "stale"


def inspect_quote(quote, received_at: datetime, max_age: int) -> dict:
    # quote.timestamp can be a local fallback. It is not proof of data freshness.
    source_time = quote.source_timestamp if quote.timestamp_quality == "provider" else ""
    age = _quote_age_seconds(source_time, received_at) if source_time else None
    missing = [field for field in ("price", "change_pct", "turnover")
               if getattr(quote, field) is None]
    if age is None:
        missing.append("provider_timestamp")
    return {
        "code": quote.code,
        "price": quote.price,
        "change_pct": quote.change_pct,
        "turnover": quote.turnover,
        "volume_ratio": quote.volume_ratio,
        "provider_timestamp": source_time or None,
        "timestamp_quality": quote.timestamp_quality,
        "delayed_or_unverified": quote.delayed,
        "quote_age_seconds": age,
        "freshness": _freshness_status(age, max_age),
        "missing_or_invalid": missing,
    }


def probe(codes: list[str], max_age: int) -> dict:
    """Use the normal parser and validator. Retry one transient transport failure only."""
    securities = [
        Security(code, code, "SH" if code.startswith("6") else
                 "BJ" if code.startswith(("4", "8", "9")) else "SZ")
        for code in codes
    ]
    provider = EastmoneyBatchQuoteProvider(timeout=TIMEOUT)
    fetcher = QuoteFetcher([provider])
    attempts = []
    quotes = []
    started = time.monotonic()
    try:
        for attempt in (1, 2):
            begin = time.monotonic()
            try:
                quotes, _ = fetcher.fetch(securities)
            except QuoteSourceError:
                # Provider messages may include transport details. Only emit types.
                pass
            diag = fetcher.last_diagnostics
            details = diag["providers"][0]
            errors = details.get("batch_error_types", [])
            attempts.append({
                "attempt": attempt, "elapsed_seconds": round(time.monotonic() - begin, 3),
                "status": diag["status"], "returned_count": diag["returned_count"],
                "error_type": details["error_type"], "batch_error_types": errors,
                "invalid_security_code_count": details["invalid_security_code_count"],
            })
            if quotes or attempt == 2 or not errors or not set(errors) <= TRANSIENT_ERRORS:
                break
            time.sleep(1.0)
    finally:
        fetcher.close()

    received_at = datetime.now(timezone.utc)
    by_code = {quote.code: quote for quote in quotes}
    missing = [code for code in codes if code not in by_code]
    rows = [inspect_quote(by_code[code], received_at, max_age) for code in codes if code in by_code]
    counts = {state: sum(row["freshness"] == state for row in rows)
              for state in ("fresh", "stale", "invalid")}
    freshness = ("invalid" if counts["invalid"] else "stale" if counts["stale"]
                 else "fresh" if rows else "not_available")
    complete = (not missing and not any(row["missing_or_invalid"] for row in rows)
                and attempts[-1]["invalid_security_code_count"] == 0)
    status = ("failed" if not rows else "partial" if not complete
              else "stale" if counts["stale"] else "passed")
    return {
        "status": status,
        "connectivity_status": "passed" if rows else "unconfirmed",
        "data_quality_status": "passed" if complete else "failed",
        "freshness_status": freshness,
        "freshness_threshold_seconds": max_age,
        "freshness_counts": counts,
        "source": provider.source_name,
        "requested_codes": codes, "requested_count": len(codes),
        "returned_count": len(rows), "coverage": round(len(rows) / len(codes), 4),
        "missing_codes": missing,
        "collected_at": received_at.astimezone(pytz.timezone("Asia/Shanghai")).isoformat(timespec="seconds"),
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "timeout_seconds": {"connect": TIMEOUT[0], "read": TIMEOUT[1]},
        "attempts": attempts,
        "quotes": rows,
        "note": "只验证公开接口样本，不代表交易所实时行情。新鲜度单独列出。",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="东方财富批量行情真实接口抽样检查")
    parser.add_argument(
        "--max-age-seconds", type=int, default=180,
        help="行情时间戳最大允许滞后秒数，默认180秒",
    )
    parser.add_argument(
        "--codes",
        default="600000,000001,600519,000858,300750",
        help="逗号分隔的六位A股证券代码，默认覆盖沪深主板及创业板",
    )
    args = parser.parse_args()

    try:
        codes = parse_codes(args.codes)
    except ValueError as exc:
        parser.error(str(exc))

    if args.max_age_seconds < 0:
        parser.error("--max-age-seconds不能小于0")

    result = probe(codes, args.max_age_seconds)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    # A snapshot can be complete but old outside market hours. Do not mark it fresh.
    if result["freshness_counts"]["stale"]:
        print("::warning::Stale provider timestamps. Real-time freshness not verified.", file=sys.stderr)
    return 0 if result["data_quality_status"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
