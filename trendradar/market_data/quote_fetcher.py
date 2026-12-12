# 本文件负责候选A股批量行情获取、接口返回规范化、来源时间标记及主备行情源降级。
"""Batch A-share quote providers and a failover facade.

Eastmoney public endpoints are unofficial and do not provide a contractual SLA.
"""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import datetime, timezone
from typing import Iterable, Mapping, Protocol, Sequence

import requests
import pytz

from trendradar.market_data.models import QuoteSnapshot, Security
from trendradar.market_data.security_master import normalize_security_code


EASTMONEY_ULIST_URL = "https://push2.eastmoney.com/api/qt/ulist.np/get"
EASTMONEY_FIELDS = "f2,f3,f4,f5,f6,f8,f10,f12,f13,f14,f15,f16,f17,f18,f124"


class QuoteSourceError(RuntimeError):
    """Raised when a quote source cannot return a valid candidate snapshot."""


class QuoteProvider(Protocol):
    source_name: str

    def fetch_quotes(self, securities: Sequence[Security]) -> Sequence[QuoteSnapshot]: ...


def eastmoney_secid(security: Security) -> str:
    """Build Eastmoney secid for batch ulist requests."""
    code = normalize_security_code(security.code)
    if security.exchange == "SH" or code.startswith("6"):
        return f"1.{code}"
    # Eastmoney uses market id 0 for Shenzhen and BJ instruments in its quote list.
    return f"0.{code}"


def _parse_number(value: object, *, allow_zero: bool = True) -> float | None:
    if value is None or value == "" or value == "-" or value == "—":
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed != parsed or parsed in (float("inf"), float("-inf")):
        return None
    if not allow_zero and parsed == 0:
        return None
    return parsed


def _is_finite_number(value: object) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def _provider_timestamp(value: object) -> tuple[str, str]:
    """Return a trustworthy provider timestamp and its quality classification."""
    if value is None or value == "" or value == "-" or value == "—":
        return "", "missing"
    parsed = _parse_number(value, allow_zero=False)
    if parsed is None:
        return "", "invalid"
    try:
        if parsed > 10_000_000_000:
            parsed /= 1000

        # Allow minor clock skew, but reject provider timestamps
        # that are more than 120 seconds ahead of local UTC time.
        if parsed > datetime.now(timezone.utc).timestamp() + 120:
            return "", "invalid"

        timestamp = datetime.fromtimestamp(
            parsed, timezone.utc
        ).astimezone(pytz.timezone("Asia/Shanghai")).isoformat(timespec="seconds")
        return timestamp, "provider"
    except (OverflowError, OSError, ValueError):
        return "", "invalid"


def _diff_records(diff: object) -> list[Mapping[str, object]]:
    if isinstance(diff, list):
        values = diff
    elif isinstance(diff, dict):
        values = list(diff.values())
    else:
        raise QuoteSourceError("行情响应data.diff类型不合法")
    if not all(isinstance(item, dict) for item in values):
        raise QuoteSourceError("行情响应diff包含非对象记录")
    return values


class EastmoneyBatchQuoteProvider:
    """Fetch quotes for only the supplied candidate securities in bounded batches.

    This avoids whole-market pagination drift and makes request volume proportional
    to the event-driven candidate pool, not to all listed A-share securities.
    """

    source_name = "eastmoney_ulist"

    def __init__(
        self,
        session: requests.Session | None = None,
        batch_size: int = 100,
        timeout: tuple[float, float] = (5.0, 20.0),
    ):
        if batch_size < 1 or batch_size > 500:
            raise ValueError("batch_size必须在1到500之间")
        self._owns_session = session is None
        self.session = session if session is not None else requests.Session()
        self._closed = False
        self.batch_size = batch_size
        self.timeout = timeout

    def close(self) -> None:
        """关闭由当前 Provider 自己创建的 HTTP Session。"""
        if self._closed:
            return

        self._closed = True
        if self._owns_session:
            self.session.close()

    def _fetch_batch(self, secids: Sequence[str]) -> list[Mapping[str, object]]:
        params = {
            "fltt": "2",
            "secids": ",".join(secids),
            "fields": EASTMONEY_FIELDS,
        }
        try:
            response = self.session.get(
                EASTMONEY_ULIST_URL, params=params, timeout=self.timeout,
                headers={"User-Agent": "TrendRadar-market-data/1.0"},
            )
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise QuoteSourceError(f"东方财富批量行情请求失败: {exc}") from exc

        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict) or "diff" not in data:
            raise QuoteSourceError("东方财富批量行情响应结构异常")
        return _diff_records(data.get("diff"))

    def fetch_quotes(self, securities: Sequence[Security]) -> Sequence[QuoteSnapshot]:
        by_code: dict[str, Security] = {}
        for security in securities:
            code = normalize_security_code(security.code)
            if code in by_code:
                # Duplicate input should not inflate result counts or requests.
                continue
            by_code[code] = security
        if not by_code:
            self.last_batch_diagnostics = {
                "requested_batches": 0,
                "successful_batches": 0,
                "failed_batches": 0,
                "failed_batch_errors": [],
                "invalid_security_code_count": 0,
            }
            return []

        secid_to_code = {eastmoney_secid(item): code for code, item in by_code.items()}
        secids = list(secid_to_code)
        collected_at = datetime.now(timezone.utc).astimezone(pytz.timezone("Asia/Shanghai")).isoformat(timespec="seconds")
        output: list[QuoteSnapshot] = []
        seen: set[str] = set()

        batch_errors: list[QuoteSourceError] = []
        # Bounded diagnostics retain the existing fetch_quotes() return contract.
        self.last_batch_diagnostics = {
            "requested_batches": (len(secids) + self.batch_size - 1) // self.batch_size,
            "successful_batches": 0,
            "failed_batches": 0,
            "failed_batch_errors": [],
            "invalid_security_code_count": 0,
        }
        for batch_number, start in enumerate(
            range(0, len(secids), self.batch_size), start=1
        ):
            batch = secids[start:start + self.batch_size]
            try:
                records = self._fetch_batch(batch)
            except QuoteSourceError as exc:
                batch_errors.append(exc)
                self.last_batch_diagnostics["failed_batches"] += 1
                self.last_batch_diagnostics["failed_batch_errors"].append({
                    "batch": batch_number,
                    # _fetch_batch wraps transport exceptions in QuoteSourceError;
                    # expose the underlying cause type when available.
                    "error_type": (
                        type(exc.__cause__).__name__
                        if exc.__cause__ is not None
                        else type(exc).__name__
                    ),
                })
                continue
            self.last_batch_diagnostics["successful_batches"] += 1
            for record in records:
                code_raw = str(record.get("f12", "")).strip()
                # Provider f12 values must be ASCII numeric codes, at most 6 digits.
                if (
                    not code_raw
                    or not code_raw.isascii()
                    or not code_raw.isdigit()
                    or len(code_raw) > 6
                ):
                    self.last_batch_diagnostics["invalid_security_code_count"] += 1
                    continue
                code = normalize_security_code(code_raw)
                if code not in by_code:
                    continue
                if code in seen:
                    raise QuoteSourceError(f"行情响应重复证券代码: {code}")
                seen.add(code)
                price = _parse_number(record.get("f2"), allow_zero=False)
                change_pct = _parse_number(record.get("f3"))
                turnover = _parse_number(record.get("f6"))
                # f10 is volume ratio in the clist endpoint; ulist payloads can
                # omit it, so leave it unset unless supplied by the provider.
                volume_ratio = _parse_number(record.get("f10"))
                if price is None:
                    # zero/missing latest price may indicate suspension or a
                    # provider anomaly. It is omitted; callers can flag missing.
                    continue
                source_timestamp, timestamp_quality = _provider_timestamp(record.get("f124"))
                output.append(QuoteSnapshot(
                    code=code,
                    timestamp=source_timestamp or collected_at,
                    source_timestamp=source_timestamp,
                    collected_at=collected_at,
                    timestamp_quality=timestamp_quality,
                    price=price,
                    change_pct=change_pct,
                    turnover=turnover,
                    volume_ratio=volume_ratio,
                    source=self.source_name,
                    delayed=True,
                ))

        if not output:
            if batch_errors:
                raise QuoteSourceError("行情批次全部请求失败") from batch_errors[0]
            raise QuoteSourceError("东方财富批量行情未返回可用候选报价")
        return output


class QuoteFetcher:
    """Primary/fallback orchestration; a source failure does not crash news collection."""

    def __init__(self, providers: Iterable[QuoteProvider]):
        self.providers = tuple(providers)
        if not self.providers:
            raise ValueError("至少需要配置一个行情provider")
        self._closed = False
        self.reset_diagnostics()

    def reset_diagnostics(self) -> None:
        """Start a new attempt, including attempts with no eligible codes."""
        self.last_diagnostics = {
            "status": "not_run",
            "requested_count": 0,
            "returned_count": 0,
            "provider_count": len(self.providers),
            "failed_provider_count": 0,
            "providers": [],
        }

    def close(self) -> None:
        """关闭当前 QuoteFetcher 持有的 Provider。"""
        if self._closed:
            return

        self._closed = True
        errors = []

        for provider in self.providers:
            close = getattr(provider, "close", None)
            if not callable(close):
                continue
            try:
                close()
            except Exception as exc:
                errors.append(exc)

        if errors:
            raise RuntimeError(
                f"{len(errors)} 个行情 Provider 关闭失败"
            ) from errors[0]

    def fetch(self, securities: Sequence[Security]) -> tuple[list[QuoteSnapshot], str]:
        self.reset_diagnostics()
        if not securities:
            self.last_diagnostics["status"] = "not_run"
            return [], "empty_candidate_set"

        requested_by_code: dict[str, Security] = {}
        for security in securities:
            code = normalize_security_code(security.code)
            requested_by_code.setdefault(code, security)

        collected: dict[str, QuoteSnapshot] = {}
        successful_sources: list[str] = []
        errors: list[str] = []
        provider_diagnostics: list[dict] = []
        self.last_diagnostics.update({
            "status": "failed",
            "requested_count": len(requested_by_code),
        })

        try:
            for provider in self.providers:
                missing_codes = set(requested_by_code) - set(collected)
                if not missing_codes:
                    break
                missing_securities = [requested_by_code[code] for code in sorted(missing_codes)]
                provider_record = {
                    "source": str(getattr(provider, "source_name", "unknown"))[:80],
                    "requested_count": len(missing_securities),
                    "returned_count": 0,
                    "status": "failed",
                    "error_type": None,
                    "requested_batches": 0,
                    "successful_batches": 0,
                    "failed_batches": 0,
                    "invalid_security_code_count": 0,
                }
                try:
                    quotes = list(provider.fetch_quotes(missing_securities))
                    if not quotes:
                        raise QuoteSourceError("行情源返回零条候选报价")

                    source_quotes: dict[str, QuoteSnapshot] = {}
                    for quote in quotes:
                        if not isinstance(quote, QuoteSnapshot):
                            raise QuoteSourceError("行情源返回了非QuoteSnapshot记录")
                        try:
                            code = normalize_security_code(quote.code)
                        except ValueError as exc:
                            raise QuoteSourceError("行情源返回非法证券代码") from exc
                        if code not in missing_codes:
                            raise QuoteSourceError("行情源返回非本次请求候选证券")
                        if code in source_quotes:
                            raise QuoteSourceError("行情源返回重复证券代码")
                        if not _is_finite_number(quote.price) or float(quote.price) <= 0:
                            raise QuoteSourceError("行情价格缺失或无效")
                        if quote.change_pct is not None and not _is_finite_number(quote.change_pct):
                            raise QuoteSourceError("行情涨跌幅无效")
                        for field in ("turnover", "volume_ratio"):
                            value = getattr(quote, field)
                            if value is not None and (
                                not _is_finite_number(value) or float(value) < 0
                            ):
                                raise QuoteSourceError(f"行情{field}无效")
                        source_quotes[code] = quote if quote.code == code else replace(quote, code=code)

                    collected.update(source_quotes)
                    provider_record["returned_count"] = len(source_quotes)
                    provider_record["status"] = "success"
                    successful_sources.append(provider_record["source"])
                except (QuoteSourceError, requests.RequestException) as exc:
                    errors.append(provider_record["source"])
                    provider_record["error_type"] = type(exc).__name__
                finally:
                    raw_diag = getattr(provider, "last_batch_diagnostics", None)
                    if isinstance(raw_diag, dict):
                        for key in (
                            "requested_batches", "successful_batches",
                            "failed_batches", "invalid_security_code_count",
                        ):
                            value = raw_diag.get(key)
                            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                                provider_record[key] = min(value, 1000000)
                        failed = raw_diag.get("failed_batch_errors")
                        if isinstance(failed, list):
                            provider_record["batch_error_types"] = [
                                str(item.get("error_type", "Unknown"))[:80]
                                for item in failed[:20]
                                if isinstance(item, dict)
                            ]
                    provider_diagnostics.append(provider_record)
                    self.last_diagnostics["providers"] = provider_diagnostics[:20]

            if not collected:
                self.last_diagnostics.update({
                    "status": "failed",
                    "returned_count": 0,
                })
                raise QuoteSourceError("所有行情源均失败")

            source_label = "+".join(successful_sources) or "unknown_source"
            if len(collected) < len(requested_by_code):
                source_label += f":partial_{len(collected)}_of_{len(requested_by_code)}"
                if errors:
                    source_label += ":fallback_errors"

            self.last_diagnostics.update({
                "status": "partial" if (
                    len(collected) < len(requested_by_code)
                    or any(p["failed_batches"] for p in provider_diagnostics)
                    or errors
                ) else "success",
                "returned_count": len(collected),
                "providers": provider_diagnostics[:20],
                "failed_provider_count": sum(1 for p in provider_diagnostics if p["status"] == "failed"),
            })
            return list(collected.values()), source_label
        except Exception:
            if self.last_diagnostics.get("status") != "failed":
                self.last_diagnostics["status"] = "failed"
            self.last_diagnostics["returned_count"] = len(collected)
            self.last_diagnostics["providers"] = provider_diagnostics[:20]
            self.last_diagnostics["failed_provider_count"] = sum(
                1 for item in provider_diagnostics if item["status"] == "failed"
            )
            raise

