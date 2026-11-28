"""Tests for GA4 filter/order parsing, request bodies, and MCP registration."""

from __future__ import annotations

import asyncio
import unittest
from unittest import mock

import ga4_tools


class TestGa4Parsers(unittest.TestCase):
    def test_dimension_filter_and_group(self) -> None:
        expr = ga4_tools._parse_filter("sessionMedium==cpc;pagePath!~/admin", kind="dimension")
        parts = expr["andGroup"]["expressions"]
        self.assertEqual(parts[0]["filter"]["stringFilter"]["matchType"], "EXACT")
        self.assertEqual(parts[0]["filter"]["stringFilter"]["value"], "cpc")
        self.assertEqual(
            parts[1]["notExpression"]["filter"]["stringFilter"]["matchType"], "CONTAINS"
        )

    def test_metric_filter(self) -> None:
        expr = ga4_tools._parse_filter("sessions>=10", kind="metric")
        numeric = expr["filter"]["numericFilter"]
        self.assertEqual(numeric["operation"], "GREATER_THAN_OR_EQUAL")
        self.assertEqual(numeric["value"], {"int64Value": "10"})

    def test_raw_json_filter_passthrough(self) -> None:
        raw = '{"filter": {"fieldName": "country", "inListFilter": {"values": ["India"]}}}'
        self.assertEqual(
            ga4_tools._parse_filter(raw, kind="dimension")["filter"]["fieldName"], "country"
        )

    def test_invalid_metric_filter(self) -> None:
        with self.assertRaises(ValueError):
            ga4_tools._parse_filter("sessions~10", kind="metric")

    def test_order_by(self) -> None:
        order = ga4_tools._parse_order_by("sessions,date:asc", ["sessions"])
        self.assertEqual(order[0], {"metric": {"metricName": "sessions"}, "desc": True})
        self.assertEqual(order[1], {"dimension": {"dimensionName": "date"}, "desc": False})


class TestGa4RequestBodies(unittest.TestCase):
    def test_report_with_comparison_and_filters(self) -> None:
        with mock.patch.object(ga4_tools, "_ga4_request", return_value=(200, {"rows": []})) as req:
            ga4_tools.execute_ga4_report(
                "123",
                metrics=["sessions"],
                compare_start_date="56daysAgo",
                compare_end_date="29daysAgo",
                metric_filter={"x": 1},
                order_bys=[{"metric": {"metricName": "sessions"}, "desc": True}],
                offset=100,
            )
        body = req.call_args.kwargs["body"]
        self.assertEqual(len(body["dateRanges"]), 2)
        self.assertEqual(body["metricFilter"], {"x": 1})
        self.assertEqual(body["offset"], 100)
        self.assertIn("orderBys", body)

    def test_realtime_body(self) -> None:
        with mock.patch.object(ga4_tools, "_ga4_request", return_value=(200, {"rows": []})) as req:
            ga4_tools.execute_ga4_realtime_report("properties/123", dimensions=["country"])
        path = req.call_args.args[2]
        self.assertEqual(path, "/properties/123:runRealtimeReport")
        self.assertEqual(req.call_args.kwargs["body"]["metrics"], [{"name": "activeUsers"}])

    def test_admin_list_follows_pagination(self) -> None:
        pages = [
            (200, {"keyEvents": [{"eventName": "a"}], "nextPageToken": "t"}),
            (200, {"keyEvents": [{"eventName": "b"}]}),
        ]
        with mock.patch.object(ga4_tools, "_ga4_request", side_effect=pages):
            result = ga4_tools.fetch_ga4_key_events("123")
        self.assertEqual([e["eventName"] for e in result["keyEvents"]], ["a", "b"])

    def test_metadata_search(self) -> None:
        payload = {
            "dimensions": [{"apiName": "country", "uiName": "Country"}],
            "metrics": [
                {"apiName": "totalRevenue", "uiName": "Total revenue", "type": "TYPE_CURRENCY"},
                {"apiName": "sessions", "uiName": "Sessions"},
            ],
        }
        with mock.patch.object(ga4_tools, "_ga4_request", return_value=(200, payload)):
            result = ga4_tools.fetch_ga4_metadata("123", search="revenue")
        self.assertEqual([m["apiName"] for m in result["metrics"]], ["totalRevenue"])
        self.assertEqual(result["dimensionCount"], 0)


class TestGa4McpRegistration(unittest.TestCase):
    def test_tools_registered(self) -> None:
        import main  # noqa: F401

        from google_ads_server import mcp

        names = {t.name for t in asyncio.run(mcp.list_tools())}
        for name in (
            "run_ga4_report",
            "run_ga4_realtime_report",
            "get_ga4_metadata",
            "get_ga4_property_details",
            "list_ga4_google_ads_links",
            "list_ga4_key_events",
            "list_ga4_custom_definitions",
            "get_ga4_page_performance",
            "get_ga4_event_counts",
            "get_ga4_daily_trend",
            "get_ga4_audience_breakdown",
            "get_ga4_google_ads_campaign_performance",
            "get_ga4_ecommerce_performance",
        ):
            self.assertIn(name, names)


if __name__ == "__main__":
    unittest.main()
