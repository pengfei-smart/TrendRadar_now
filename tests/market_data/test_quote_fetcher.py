# 本文件测试候选股票批量行情响应解析、请求分批、数值转换和主备行情源降级。
"""Tests for batch quote providers and failover."""

import unittest
from datetime import datetime, timezone
from unittest.mock import Mock

import requests

from trendradar.market_data.models import QuoteSnapshot, Security
from trendradar.market_data.quote_fetcher import (
    EastmoneyBatchQuoteProvider,
    QuoteFetcher,
    QuoteSourceError,
    eastmoney_secid,
    _provider_timestamp,
)


class QuoteFetcherTests(unittest.TestCase):

    def test_provider_timestamp_accepts_seconds_and_milliseconds(self):
        seconds = 1794205980
        milliseconds = seconds * 1000

        seconds_result = _provider_timestamp(seconds)
        milliseconds_result = _provider_timestamp(milliseconds)

        self.assertEqual(seconds_result, milliseconds_result)
        self.assertEqual(seconds_result[1], "provider")

    def test_provider_timestamp_rejects_far_future_values(self):
        future = int(datetime.now(timezone.utc).timestamp() + 180)

        timestamp, quality = _provider_timestamp(future)

        self.assertEqual(timestamp, "")
        self.assertEqual(quality, "invalid")

    def test_provider_timestamp_allows_small_clock_skew(self):
        slightly_future = int(datetime.now(timezone.utc).timestamp() + 90)

        timestamp, quality = _provider_timestamp(slightly_future)

        self.assertTrue(timestamp)
        self.assertEqual(quality, "provider")

    def test_provider_timestamp_keeps_old_but_valid_values(self):
        timestamp, quality = _provider_timestamp(1577836800)

        self.assertTrue(timestamp.startswith("2020-01-01T"))
        self.assertEqual(quality, "provider")

    def test_secid_mapping(self):
        self.assertEqual(eastmoney_secid(Security("600000", "浦发银行", "SH")), "1.600000")
        self.assertEqual(eastmoney_secid(Security("000001", "平安银行", "SZ")), "0.000001")
        self.assertEqual(eastmoney_secid(Security("830799", "北交所证券", "BJ")), "0.830799")

    def test_uses_provider_timestamp_when_present(self):
        session = Mock()
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"data": {"diff": [
            {"f12": "600000", "f2": 10.25, "f3": 1.5, "f6": 123456.0, "f10": 1.2, "f124": 1794205980}
        ]}}
        session.get.return_value = response
        provider = EastmoneyBatchQuoteProvider(session=session)
        quote = provider.fetch_quotes([Security("600000", "浦发银行", "SH")])[0]
        self.assertEqual(quote.timestamp, "2026-11-09T14:33:00+08:00")
        self.assertEqual(quote.source_timestamp, "2026-11-09T14:33:00+08:00")
        self.assertEqual(quote.timestamp_quality, "provider")
        self.assertTrue(quote.collected_at)

    def test_fetches_batches_and_filters_candidates(self):
        session = Mock()
        first = Mock()
        first.raise_for_status.return_value = None
        first.json.return_value = {"data": {"diff": [
            {"f12": "600000", "f2": 10.25, "f3": 1.5, "f6": 123456.0, "f10": 1.2},
            {"f12": "000001", "f2": 12.5, "f3": -0.5, "f6": 654321.0, "f10": 0.9},
        ]}}
        session.get.return_value = first
        provider = EastmoneyBatchQuoteProvider(session=session, batch_size=2)
        quotes = provider.fetch_quotes([
            Security("600000", "浦发银行", "SH"),
            Security("000001", "平安银行", "SZ"),
        ])
        self.assertEqual(len(quotes), 2)
        by_code = {quote.code: quote for quote in quotes}
        self.assertEqual(by_code["600000"].price, 10.25)
        self.assertEqual(by_code["600000"].change_pct, 1.5)
        self.assertEqual(by_code["600000"].turnover, 123456.0)
        self.assertEqual(by_code["600000"].volume_ratio, 1.2)
        self.assertTrue(by_code["600000"].delayed)
        self.assertEqual(by_code["600000"].source_timestamp, "")
        self.assertEqual(by_code["600000"].timestamp_quality, "missing")
        self.assertEqual(by_code["600000"].timestamp, by_code["600000"].collected_at)
        self.assertEqual(session.get.call_count, 1)

    def test_invalid_provider_timestamp_is_not_treated_as_collection_time(self):
        session = Mock()
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"data": {"diff": [
            {"f12": "600000", "f2": 10.25, "f3": 1.5, "f124": "not-a-timestamp"}
        ]}}
        session.get.return_value = response
        quote = EastmoneyBatchQuoteProvider(session=session).fetch_quotes(
            [Security("600000", "浦发银行", "SH")]
        )[0]
        self.assertEqual(quote.source_timestamp, "")
        self.assertEqual(quote.timestamp_quality, "invalid")
        self.assertEqual(quote.timestamp, quote.collected_at)

    def test_successful_batches_are_preserved_when_later_batch_times_out(self):
        session = Mock()
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"data": {"diff": [
            {"f12": "600000", "f2": 10.25, "f3": 1.5, "f6": 123456.0}
        ]}}
        session.get.side_effect = [
            response,
            requests.Timeout("second batch timeout"),
        ]

        provider = EastmoneyBatchQuoteProvider(session=session, batch_size=1)
        quotes = provider.fetch_quotes([
            Security("600000", "浦发银行", "SH"),
            Security("000001", "平安银行", "SZ"),
        ])

        self.assertEqual([quote.code for quote in quotes], ["600000"])
        self.assertEqual(session.get.call_count, 2)

    def test_later_batch_succeeds_when_first_batch_times_out(self):
        session = Mock()
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"data": {"diff": [
            {"f12": "000001", "f2": 12.5, "f3": 1.2, "f6": 234567.0}
        ]}}
        session.get.side_effect = [
            requests.Timeout("first batch timeout"),
            response,
        ]

        provider = EastmoneyBatchQuoteProvider(session=session, batch_size=1)
        quotes = provider.fetch_quotes([
            Security("600000", "浦发银行", "SH"),
            Security("000001", "平安银行", "SZ"),
        ])

        self.assertEqual([quote.code for quote in quotes], ["000001"])
        self.assertEqual(session.get.call_count, 2)

    def test_all_batches_timing_out_raises_quote_source_error(self):
        session = Mock()
        session.get.side_effect = [
            requests.Timeout("first batch timeout"),
            requests.Timeout("second batch timeout"),
        ]

        provider = EastmoneyBatchQuoteProvider(session=session, batch_size=1)
        with self.assertRaises(QuoteSourceError):
            provider.fetch_quotes([
                Security("600000", "浦发银行", "SH"),
                Security("000001", "平安银行", "SZ"),
            ])

    def test_chunks_candidates_by_configured_batch_size(self):
        session = Mock()
        responses = []
        for code in ("600000", "000001", "300001"):
            response = Mock()
            response.raise_for_status.return_value = None
            response.json.return_value = {"data": {"diff": [
                {"f12": code, "f2": 10, "f3": 1, "f6": 100, "f10": 1}
            ]}}
            responses.append(response)
        session.get.side_effect = responses
        provider = EastmoneyBatchQuoteProvider(session=session, batch_size=1)
        quotes = provider.fetch_quotes([
            Security("600000", "浦发银行", "SH"),
            Security("000001", "平安银行", "SZ"),
            Security("300001", "创业板", "SZ"),
        ])
        self.assertEqual(len(quotes), 3)
        self.assertEqual(session.get.call_count, 3)

    def test_parses_object_diff(self):
        session = Mock()
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"data": {"diff": {
            "0": {"f12": "600000", "f2": "10.25", "f3": "1.5", "f6": "123", "f10": "1.1"}
        }}}
        session.get.return_value = response
        provider = EastmoneyBatchQuoteProvider(session=session, batch_size=10)
        quotes = provider.fetch_quotes([Security("600000", "浦发银行", "SH")])
        self.assertEqual(quotes[0].price, 10.25)

    def test_quote_fetcher_falls_back_to_secondary(self):
        class Broken:
            source_name = "primary"

            def fetch_quotes(self, securities):
                raise QuoteSourceError("blocked")

        class Healthy:
            source_name = "secondary"

            def fetch_quotes(self, securities):
                return [QuoteSnapshot("600000", "2026-01-01T14:33:00+08:00",
                                      price=10, change_pct=1, source="secondary")]

        quotes, source = QuoteFetcher([Broken(), Healthy()]).fetch(
            [Security("600000", "浦发银行", "SH")]
        )
        self.assertEqual(source, "secondary")
        self.assertEqual(len(quotes), 1)

    def test_quote_fetcher_rejects_duplicate_codes_and_falls_back(self):
        class DuplicateProvider:
            source_name = "duplicate"
            def fetch_quotes(self, securities):
                quote = QuoteSnapshot("600000", "2026-01-01T14:33:00+08:00", price=10)
                return [quote, quote]
        class ValidProvider:
            source_name = "valid"
            def fetch_quotes(self, securities):
                return [QuoteSnapshot("600000.SH", "2026-01-01T14:33:00+08:00", price=10)]
        quotes, source = QuoteFetcher([DuplicateProvider(), ValidProvider()]).fetch([Security("600000", "浦发银行", "SH")])
        self.assertEqual(source, "valid")
        self.assertEqual(len(quotes), 1)
        self.assertEqual(quotes[0].code, "600000")

    def test_quote_fetcher_fills_missing_quotes_from_secondary(self):
        class PartialPrimary:
            source_name = "primary"
            def __init__(self):
                self.requested = []
            def fetch_quotes(self, securities):
                self.requested = [item.code for item in securities]
                return [QuoteSnapshot("600000", "2026-01-01T14:33:00+08:00",
                                      price=10, change_pct=1, turnover=100, source="primary")]

        class Secondary:
            source_name = "secondary"
            def __init__(self):
                self.requested = []
            def fetch_quotes(self, securities):
                self.requested = [item.code for item in securities]
                return [QuoteSnapshot("000001", "2026-01-01T14:33:00+08:00",
                                      price=12, change_pct=2, turnover=200, source="secondary")]

        primary = PartialPrimary()
        secondary = Secondary()
        quotes, source = QuoteFetcher([primary, secondary]).fetch([
            Security("600000", "浦发银行", "SH"),
            Security("000001", "平安银行", "SZ"),
        ])
        self.assertEqual({quote.code for quote in quotes}, {"600000", "000001"})
        self.assertEqual(primary.requested, ["000001", "600000"])  # 请求顺序按证券代码排序，保证批量调用稳定可复现。
        self.assertEqual(secondary.requested, ["000001"])
        self.assertEqual(source, "primary+secondary")

    def test_partial_primary_quotes_are_kept_if_secondary_fails(self):
        class PartialPrimary:
            source_name = "primary"
            def fetch_quotes(self, securities):
                return [QuoteSnapshot("600000", "2026-01-01T14:33:00+08:00",
                                      price=10, change_pct=1, turnover=100, source="primary")]

        class BrokenSecondary:
            source_name = "secondary"
            def fetch_quotes(self, securities):
                raise QuoteSourceError("fallback offline")

        quotes, source = QuoteFetcher([PartialPrimary(), BrokenSecondary()]).fetch([
            Security("600000", "浦发银行", "SH"),
            Security("000001", "平安银行", "SZ"),
        ])
        self.assertEqual([quote.code for quote in quotes], ["600000"])
        self.assertEqual(source, "primary:partial_1_of_2:fallback_errors")

    def test_quote_fetcher_fails_if_all_sources_unavailable(self):
        class Broken:
            source_name = "provider"

            def fetch_quotes(self, securities):
                raise QuoteSourceError("offline")

        with self.assertRaises(QuoteSourceError):
            QuoteFetcher([Broken()]).fetch([Security("600000", "浦发银行", "SH")])


    def test_invalid_provider_quotes_are_rejected_and_fallback_is_used(self):
        invalid_quotes = [
            QuoteSnapshot("600000", "2026-01-01T14:33:00+08:00", price=-1),
            QuoteSnapshot("600000", "2026-01-01T14:33:00+08:00", price=0),
            QuoteSnapshot("600000", "2026-01-01T14:33:00+08:00", price=float("nan")),
            QuoteSnapshot("600000", "2026-01-01T14:33:00+08:00", price=float("inf")),
            QuoteSnapshot("600000", "2026-01-01T14:33:00+08:00", price=10, turnover=-1),
            QuoteSnapshot("600000", "2026-01-01T14:33:00+08:00", price=10, turnover=float("nan")),
            QuoteSnapshot("600000", "2026-01-01T14:33:00+08:00", price=10, volume_ratio=-1),
            QuoteSnapshot("600000", "2026-01-01T14:33:00+08:00", price=10, volume_ratio=float("inf")),
            QuoteSnapshot("600000", "2026-01-01T14:33:00+08:00", price=10, change_pct=float("nan")),
        ]

        class InvalidProvider:
            source_name = "invalid"

            def __init__(self, quote):
                self.quote = quote

            def fetch_quotes(self, securities):
                return [self.quote]

        class HealthyProvider:
            source_name = "healthy"

            def fetch_quotes(self, securities):
                return [QuoteSnapshot(
                    "600000", "2026-01-01T14:33:00+08:00",
                    price=10.5, change_pct=1.2, source="healthy",
                )]

        for invalid in invalid_quotes:
            with self.subTest(quote=invalid):
                quotes, source = QuoteFetcher([
                    InvalidProvider(invalid), HealthyProvider()
                ]).fetch([Security("600000", "浦发银行", "SH")])

                self.assertEqual(source, "healthy")
                self.assertEqual(len(quotes), 1)
                self.assertEqual(quotes[0].price, 10.5)


    def test_malformed_numeric_security_code_is_skipped_without_losing_valid_quotes(self):
        session = Mock()
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"data": {"diff": [
            {"f12": "12345678", "f2": 10, "f3": 1, "f6": 100},
            {"f12": "600000", "f2": 10.25, "f3": 1.5, "f6": 123456},
        ]}}
        session.get.return_value = response

        provider = EastmoneyBatchQuoteProvider(session=session)
        quotes = provider.fetch_quotes([Security("600000", "浦发银行", "SH")])

        self.assertEqual([quote.code for quote in quotes], ["600000"])
        self.assertEqual(provider.last_batch_diagnostics["invalid_security_code_count"], 1)
        self.assertEqual(provider.last_batch_diagnostics["successful_batches"], 1)
        self.assertEqual(provider.last_batch_diagnostics["failed_batches"], 0)

    def test_partial_batch_failure_is_exposed_in_provider_diagnostics(self):
        session = Mock()
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"data": {"diff": [
            {"f12": "600000", "f2": 10.25, "f3": 1.5, "f6": 123456}
        ]}}
        session.get.side_effect = [response, requests.Timeout("second batch timeout")]

        provider = EastmoneyBatchQuoteProvider(session=session, batch_size=1)
        quotes = provider.fetch_quotes([
            Security("600000", "浦发银行", "SH"),
            Security("000001", "平安银行", "SZ"),
        ])

        self.assertEqual([quote.code for quote in quotes], ["600000"])
        diagnostics = provider.last_batch_diagnostics
        self.assertEqual(diagnostics["requested_batches"], 2)
        self.assertEqual(diagnostics["successful_batches"], 1)
        self.assertEqual(diagnostics["failed_batches"], 1)
        self.assertEqual(
            diagnostics["failed_batch_errors"],
            [{"batch": 2, "error_type": "Timeout"}],
        )




class QuoteDiagnosticsRegressionTests(unittest.TestCase):
    def test_empty_request_resets_diagnostics(self):
        fetcher = QuoteFetcher([Mock()])
        fetcher.last_diagnostics = {"status": "failed", "requested_count": 9}
        self.assertEqual(fetcher.fetch([]), ([], "empty_candidate_set"))
        self.assertEqual(fetcher.last_diagnostics["status"], "not_run")
        self.assertEqual(fetcher.last_diagnostics["requested_count"], 0)

    def test_all_provider_failures_preserve_error_type_without_message(self):
        provider = Mock()
        provider.source_name = "test"
        provider.fetch_quotes.side_effect = QuoteSourceError("private detail")
        fetcher = QuoteFetcher([provider])
        with self.assertRaises(QuoteSourceError):
            fetcher.fetch([Mock(code="600000")])
        self.assertEqual(fetcher.last_diagnostics["status"], "failed")
        self.assertEqual(fetcher.last_diagnostics["providers"][0]["error_type"], "QuoteSourceError")
        self.assertEqual(fetcher.last_diagnostics["failed_provider_count"], 1)
        self.assertNotIn("private detail", repr(fetcher.last_diagnostics))

class EastmoneyEmptyBatchDiagnosticsTests(unittest.TestCase):
    def test_empty_request_resets_previous_batch_diagnostics(self):
        provider = EastmoneyBatchQuoteProvider(session=Mock(), batch_size=1)
        provider.last_batch_diagnostics = {
            "requested_batches": 3,
            "successful_batches": 1,
            "failed_batches": 2,
            "failed_batch_errors": [{"batch": 2, "error_type": "Timeout"}],
            "invalid_security_code_count": 4,
        }

        self.assertEqual(provider.fetch_quotes([]), [])
        self.assertEqual(
            provider.last_batch_diagnostics,
            {
                "requested_batches": 0,
                "successful_batches": 0,
                "failed_batches": 0,
                "failed_batch_errors": [],
                "invalid_security_code_count": 0,
            },
        )


if __name__ == "__main__":
    unittest.main()
