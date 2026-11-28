"""
MCP tools for Google Analytics 4 via the same service account as Google Ads / Sheets / GSC.

Uses analytics.readonly scope — do not call get_credentials() (adwords scope only).
Add the service account email as Viewer on each GA4 property (Admin → Property access).
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Annotated, Any, Dict, List, Optional

import requests
from google.oauth2 import service_account
from pydantic import Field

from google_ads_server import GOOGLE_ADS_CREDENTIALS_PATH, _load_credentials_dict_from_env, mcp

logger = logging.getLogger("google_ads_server")

GA4_READONLY_SCOPE = "https://www.googleapis.com/auth/analytics.readonly"
GA4_DATA_API = "https://analyticsdata.googleapis.com/v1beta"
GA4_ADMIN_API = "https://analyticsadmin.googleapis.com/v1beta"

_ga4_credentials_cache: Optional[Any] = None

GOOGLE_GA4_PROPERTY_ID = (os.environ.get("GOOGLE_GA4_PROPERTY_ID") or "").strip()


def reset_ga4_caches() -> None:
    global _ga4_credentials_cache
    _ga4_credentials_cache = None


def get_ga4_credentials():
    """Load service account credentials with GA4 read scope."""
    global _ga4_credentials_cache
    if _ga4_credentials_cache is not None:
        return _ga4_credentials_cache

    creds_dict = _load_credentials_dict_from_env()
    if creds_dict is not None:
        if creds_dict.get("type") != "service_account":
            raise ValueError(
                'GOOGLE_ADS_CREDENTIALS_JSON must be a service account key ({"type": "service_account", ...})'
            )
        credentials = service_account.Credentials.from_service_account_info(
            creds_dict,
            scopes=[GA4_READONLY_SCOPE],
        )
    elif GOOGLE_ADS_CREDENTIALS_PATH and os.path.exists(GOOGLE_ADS_CREDENTIALS_PATH):
        credentials = service_account.Credentials.from_service_account_file(
            GOOGLE_ADS_CREDENTIALS_PATH,
            scopes=[GA4_READONLY_SCOPE],
        )
    else:
        raise ValueError(
            "Set GOOGLE_ADS_CREDENTIALS_JSON or GOOGLE_ADS_CREDENTIALS_PATH for GA4 access"
        )

    _ga4_credentials_cache = credentials
    return credentials


def _ga4_access_token() -> str:
    creds = get_ga4_credentials()
    from google.auth.transport.requests import Request as GARequest

    creds.refresh(GARequest())
    return creds.token


def _json_response(data: Any) -> str:
    return json.dumps(data, indent=2, default=str)


def _normalize_property_id(property_id: str) -> str:
    raw = (property_id or "").strip()
    if not raw:
        raise ValueError("property_id is required")
    if raw.startswith("properties/"):
        return raw.split("/", 1)[1]
    return re.sub(r"\D", "", raw)


def _property_path(property_id: Optional[str]) -> str:
    pid = _normalize_property_id(property_id or GOOGLE_GA4_PROPERTY_ID)
    if not pid:
        raise ValueError("Provide property_id or set GOOGLE_GA4_PROPERTY_ID")
    return pid


def _ga4_request(
    method: str,
    base_url: str,
    path: str,
    *,
    body: Optional[Dict[str, Any]] = None,
    timeout: float = 60.0,
) -> tuple[int, Any]:
    token = _ga4_access_token()
    url = f"{base_url}{path}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    response = requests.request(
        method,
        url,
        headers=headers,
        json=body,
        timeout=timeout,
    )
    if not response.text:
        return response.status_code, {}
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, {"raw": response.text[:2000]}


def _parse_report_rows(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    dim_headers = [h.get("name") for h in payload.get("dimensionHeaders", [])]
    metric_headers = [h.get("name") for h in payload.get("metricHeaders", [])]
    rows_out: List[Dict[str, Any]] = []
    for row in payload.get("rows", []):
        item: Dict[str, Any] = {}
        dim_vals = row.get("dimensionValues") or []
        for i, name in enumerate(dim_headers):
            if name and i < len(dim_vals):
                item[name] = dim_vals[i].get("value")
        metrics: Dict[str, Any] = {}
        metric_vals = row.get("metricValues") or []
        for i, name in enumerate(metric_headers):
            if name and i < len(metric_vals):
                metrics[name] = metric_vals[i].get("value")
        item["metrics"] = metrics
        rows_out.append(item)
    return rows_out


_DIM_FILTER_RE = re.compile(r"^\s*([A-Za-z0-9_:]+)\s*(==|!=|=~|!~)\s*(.*?)\s*$")
_METRIC_FILTER_RE = re.compile(r"^\s*([A-Za-z0-9_:]+)\s*(>=|<=|==|>|<)\s*(-?[0-9.]+)\s*$")
_METRIC_OPS = {
    "==": "EQUAL",
    ">": "GREATER_THAN",
    ">=": "GREATER_THAN_OR_EQUAL",
    "<": "LESS_THAN",
    "<=": "LESS_THAN_OR_EQUAL",
}


def _and_group(expressions: List[Dict[str, Any]]) -> Dict[str, Any]:
    if len(expressions) == 1:
        return expressions[0]
    return {"andGroup": {"expressions": expressions}}


def _parse_filter(raw: Optional[str], *, kind: str) -> Optional[Dict[str, Any]]:
    """Turn 'a==b;c=~d' (dimension) or 'sessions>10' (metric) into a GA4 FilterExpression.

    A string starting with '{' is treated as a raw FilterExpression JSON object.
    """
    text = (raw or "").strip()
    if not text:
        return None
    if text.startswith("{"):
        return json.loads(text)

    expressions: List[Dict[str, Any]] = []
    for part in [p for p in text.split(";") if p.strip()]:
        if kind == "metric":
            match = _METRIC_FILTER_RE.match(part)
            if not match:
                raise ValueError(f"Invalid metric filter: {part!r} (use e.g. sessions>10)")
            field, op, value = match.groups()
            number: Dict[str, Any] = (
                {"doubleValue": float(value)} if "." in value else {"int64Value": value}
            )
            expressions.append(
                {
                    "filter": {
                        "fieldName": field,
                        "numericFilter": {"operation": _METRIC_OPS[op], "value": number},
                    }
                }
            )
            continue

        match = _DIM_FILTER_RE.match(part)
        if not match:
            raise ValueError(
                f"Invalid dimension filter: {part!r} (use field==value, field!=value, field=~text)"
            )
        field, op, value = match.groups()
        match_type = "EXACT" if op in ("==", "!=") else "CONTAINS"
        expr: Dict[str, Any] = {
            "filter": {
                "fieldName": field,
                "stringFilter": {"matchType": match_type, "value": value, "caseSensitive": False},
            }
        }
        if op.startswith("!"):
            expr = {"notExpression": expr}
        expressions.append(expr)
    return _and_group(expressions)


def _parse_order_by(raw: Optional[str], metric_names: List[str]) -> Optional[List[Dict[str, Any]]]:
    """Turn 'sessions:desc,date' into GA4 orderBys (desc defaults to True for metrics)."""
    order_bys: List[Dict[str, Any]] = []
    for part in [p.strip() for p in (raw or "").split(",") if p.strip()]:
        name, _, direction = part.partition(":")
        name = name.strip()
        is_metric = name in metric_names
        desc = direction.strip().lower() == "desc" if direction else is_metric
        key = {"metric": {"metricName": name}} if is_metric else {"dimension": {"dimensionName": name}}
        order_bys.append({**key, "desc": desc})
    return order_bys or None


def _top_by(metric: str) -> List[Dict[str, Any]]:
    return [{"metric": {"metricName": metric}, "desc": True}]


def _ga4_admin_list(path: str, items_key: str, *, page_size: int = 200) -> tuple[int, Any]:
    """GET an Admin API list endpoint, following nextPageToken."""
    items: List[Dict[str, Any]] = []
    page_token = ""
    while True:
        sep = "&" if "?" in path else "?"
        url_path = f"{path}{sep}pageSize={page_size}"
        if page_token:
            url_path += f"&pageToken={page_token}"
        status, payload = _ga4_request("GET", GA4_ADMIN_API, url_path)
        if status >= 400:
            return status, payload
        items.extend(payload.get(items_key, []) if isinstance(payload, dict) else [])
        page_token = payload.get("nextPageToken", "") if isinstance(payload, dict) else ""
        if not page_token:
            return status, items


def list_ga4_account_summaries() -> Dict[str, Any]:
    status, payload = _ga4_request("GET", GA4_ADMIN_API, "/accountSummaries")
    if status >= 400:
        return {"error": payload, "status": status}
    summaries = payload.get("accountSummaries", []) if isinstance(payload, dict) else []
    properties: List[Dict[str, str]] = []
    for account in summaries:
        for prop in account.get("propertySummaries", []):
            properties.append(
                {
                    "account": account.get("account", ""),
                    "accountDisplayName": account.get("displayName", ""),
                    "property": prop.get("property", ""),
                    "propertyDisplayName": prop.get("displayName", ""),
                    "propertyId": (prop.get("property") or "").replace("properties/", ""),
                }
            )
    return {"status": status, "count": len(properties), "properties": properties}


def execute_ga4_report(
    property_id: str,
    *,
    start_date: str = "28daysAgo",
    end_date: str = "today",
    dimensions: Optional[List[str]] = None,
    metrics: Optional[List[str]] = None,
    limit: int = 100,
    dimension_filter: Optional[Dict[str, Any]] = None,
    metric_filter: Optional[Dict[str, Any]] = None,
    order_bys: Optional[List[Dict[str, Any]]] = None,
    offset: int = 0,
    compare_start_date: Optional[str] = None,
    compare_end_date: Optional[str] = None,
    keep_empty_rows: bool = False,
) -> Dict[str, Any]:
    pid = _property_path(property_id)
    date_ranges = [{"startDate": start_date, "endDate": end_date, "name": "current"}]
    if compare_start_date and compare_end_date:
        date_ranges.append(
            {"startDate": compare_start_date, "endDate": compare_end_date, "name": "previous"}
        )
    body: Dict[str, Any] = {
        "dateRanges": date_ranges,
        "limit": max(1, min(int(limit), 100000)),
    }
    if offset:
        body["offset"] = max(0, int(offset))
    if dimensions:
        body["dimensions"] = [{"name": d.strip()} for d in dimensions if d.strip()]
    if metrics:
        body["metrics"] = [{"name": m.strip()} for m in metrics if m.strip()]
    if dimension_filter:
        body["dimensionFilter"] = dimension_filter
    if metric_filter:
        body["metricFilter"] = metric_filter
    if order_bys:
        body["orderBys"] = order_bys
    if keep_empty_rows:
        body["keepEmptyRows"] = True

    status, payload = _ga4_request(
        "POST",
        GA4_DATA_API,
        f"/properties/{pid}:runReport",
        body=body,
    )
    if status >= 400:
        return {"error": payload, "status": status, "propertyId": pid}
    rows = _parse_report_rows(payload if isinstance(payload, dict) else {})
    return {
        "status": status,
        "propertyId": pid,
        "startDate": start_date,
        "endDate": end_date,
        "dimensions": dimensions or [],
        "metrics": metrics or [],
        "compareStartDate": compare_start_date,
        "compareEndDate": compare_end_date,
        "rowCount": len(rows),
        "totalRowCount": payload.get("rowCount") if isinstance(payload, dict) else None,
        "rows": rows,
        "totals": payload.get("totals") if isinstance(payload, dict) else None,
        "metadata": payload.get("metadata") if isinstance(payload, dict) else None,
    }


def fetch_ga4_conversion_events(property_id: str) -> Dict[str, Any]:
    pid = _property_path(property_id)
    status, payload = _ga4_request(
        "GET",
        GA4_ADMIN_API,
        f"/properties/{pid}/conversionEvents",
    )
    if status >= 400:
        return {"error": payload, "status": status, "propertyId": pid}
    events = payload.get("conversionEvents", []) if isinstance(payload, dict) else []
    return {
        "status": status,
        "propertyId": pid,
        "count": len(events),
        "conversionEvents": [
            {
                "name": e.get("name"),
                "eventName": e.get("eventName"),
                "createTime": e.get("createTime"),
                "deletable": e.get("deletable"),
                "custom": e.get("custom"),
            }
            for e in events
        ],
    }


@mcp.tool()
async def list_ga4_properties() -> str:
    """
    List GA4 properties accessible to the service account.

    Use before running reports. Add the service account as Viewer on the property
    in GA4 Admin → Property access management.
    """
    try:
        return _json_response(list_ga4_account_summaries())
    except Exception as exc:
        logger.exception("list_ga4_properties failed")
        return _json_response({"error": f"{type(exc).__name__}: {exc}"})


@mcp.tool()
async def run_ga4_report(
    property_id: Annotated[
        Optional[str],
        Field(
            default=None,
            description="GA4 numeric property ID or properties/123456789 (defaults to GOOGLE_GA4_PROPERTY_ID env)",
        ),
    ] = None,
    start_date: Annotated[str, Field(description="YYYY-MM-DD or relative e.g. 28daysAgo")] = "28daysAgo",
    end_date: Annotated[str, Field(description="YYYY-MM-DD or today")] = "today",
    dimensions: Annotated[
        Optional[str],
        Field(default=None, description="Comma-separated dimension names, e.g. landingPage,sessionSource"),
    ] = None,
    metrics: Annotated[
        Optional[str],
        Field(
            default=None,
            description="Comma-separated metric names, e.g. sessions,conversions,engagementRate",
        ),
    ] = None,
    limit: Annotated[int, Field(description="Max rows", ge=1, le=100000)] = 100,
    offset: Annotated[int, Field(description="Row offset for pagination", ge=0)] = 0,
    order_by: Annotated[
        Optional[str],
        Field(
            default=None,
            description="Comma-separated sort keys, e.g. 'sessions:desc,date:asc'. "
            "Names in metrics are sorted as metrics, others as dimensions.",
        ),
    ] = None,
    dimension_filter: Annotated[
        Optional[str],
        Field(
            default=None,
            description="Simple 'field==value' / 'field=~substring' / 'field!=value' "
            "(join with ';' for AND), or a raw GA4 FilterExpression JSON object.",
        ),
    ] = None,
    metric_filter: Annotated[
        Optional[str],
        Field(
            default=None,
            description="Simple 'metric>number' / '>=' / '<' / '<=' / '==' (join with ';' for AND), "
            "or a raw GA4 FilterExpression JSON object.",
        ),
    ] = None,
    compare_start_date: Annotated[
        Optional[str], Field(default=None, description="Optional comparison period start")
    ] = None,
    compare_end_date: Annotated[
        Optional[str], Field(default=None, description="Optional comparison period end")
    ] = None,
) -> str:
    """
    Run a flexible GA4 Data API report.

    Common dimensions: date, sessionSource, sessionMedium, sessionCampaignName,
    sessionDefaultChannelGroup, landingPage, pagePath, eventName, deviceCategory, country, city.
    Common metrics: sessions, activeUsers, newUsers, keyEvents, conversions, eventCount,
    screenPageViews, engagementRate, averageSessionDuration, bounceRate, totalRevenue.
    Use get_ga4_metadata to see every dimension/metric (incl. custom) on a property.
    When a comparison period is given, rows include a dateRange dimension (current/previous).
    """
    try:
        dim_list = [d.strip() for d in (dimensions or "").split(",") if d.strip()] or None
        metric_list = [m.strip() for m in (metrics or "").split(",") if m.strip()] or None
        if not metric_list:
            metric_list = ["sessions", "activeUsers", "conversions"]
        result = execute_ga4_report(
            _property_path(property_id),
            start_date=start_date,
            end_date=end_date,
            dimensions=dim_list,
            metrics=metric_list,
            limit=limit,
            offset=offset,
            order_bys=_parse_order_by(order_by, metric_list),
            dimension_filter=_parse_filter(dimension_filter, kind="dimension"),
            metric_filter=_parse_filter(metric_filter, kind="metric"),
            compare_start_date=compare_start_date,
            compare_end_date=compare_end_date,
        )
        return _json_response(result)
    except Exception as exc:
        logger.exception("run_ga4_report tool failed")
        return _json_response({"error": f"{type(exc).__name__}: {exc}"})


@mcp.tool()
async def get_ga4_landing_page_performance(
    property_id: Annotated[
        Optional[str],
        Field(default=None, description="GA4 property ID (defaults to GOOGLE_GA4_PROPERTY_ID)"),
    ] = None,
    start_date: Annotated[str, Field(description="Start date")] = "28daysAgo",
    end_date: Annotated[str, Field(description="End date")] = "today",
    limit: Annotated[int, Field(description="Max landing pages", ge=1, le=500)] = 25,
) -> str:
    """Landing page sessions, users, conversions, and engagement for LP optimization."""
    try:
        result = execute_ga4_report(
            _property_path(property_id),
            start_date=start_date,
            end_date=end_date,
            dimensions=["landingPage"],
            metrics=["sessions", "activeUsers", "conversions", "engagementRate", "averageSessionDuration"],
            limit=limit,
        )
        return _json_response(result)
    except Exception as exc:
        logger.exception("get_ga4_landing_page_performance failed")
        return _json_response({"error": f"{type(exc).__name__}: {exc}"})


@mcp.tool()
async def get_ga4_traffic_acquisition(
    property_id: Annotated[
        Optional[str],
        Field(default=None, description="GA4 property ID (defaults to GOOGLE_GA4_PROPERTY_ID)"),
    ] = None,
    start_date: Annotated[str, Field(description="Start date")] = "28daysAgo",
    end_date: Annotated[str, Field(description="End date")] = "today",
    limit: Annotated[int, Field(description="Max rows", ge=1, le=500)] = 50,
) -> str:
    """Sessions and conversions by source / medium / campaign."""
    try:
        result = execute_ga4_report(
            _property_path(property_id),
            start_date=start_date,
            end_date=end_date,
            dimensions=["sessionSource", "sessionMedium", "sessionCampaignName"],
            metrics=["sessions", "activeUsers", "conversions", "engagementRate"],
            limit=limit,
        )
        return _json_response(result)
    except Exception as exc:
        logger.exception("get_ga4_traffic_acquisition failed")
        return _json_response({"error": f"{type(exc).__name__}: {exc}"})


@mcp.tool()
async def get_ga4_organic_vs_paid(
    property_id: Annotated[
        Optional[str],
        Field(default=None, description="GA4 property ID (defaults to GOOGLE_GA4_PROPERTY_ID)"),
    ] = None,
    start_date: Annotated[str, Field(description="Start date")] = "28daysAgo",
    end_date: Annotated[str, Field(description="End date")] = "today",
) -> str:
    """Compare organic vs paid (cpc) session and conversion totals."""
    try:
        result = execute_ga4_report(
            _property_path(property_id),
            start_date=start_date,
            end_date=end_date,
            dimensions=["sessionDefaultChannelGroup"],
            metrics=["sessions", "activeUsers", "conversions", "engagementRate"],
            limit=20,
        )
        return _json_response(result)
    except Exception as exc:
        logger.exception("get_ga4_organic_vs_paid failed")
        return _json_response({"error": f"{type(exc).__name__}: {exc}"})


@mcp.tool()
async def list_ga4_conversion_events(
    property_id: Annotated[
        Optional[str],
        Field(default=None, description="GA4 property ID (defaults to GOOGLE_GA4_PROPERTY_ID)"),
    ] = None,
) -> str:
    """List conversion events configured on a GA4 property."""
    try:
        return _json_response(fetch_ga4_conversion_events(_property_path(property_id)))
    except Exception as exc:
        logger.exception("list_ga4_conversion_events failed")
        return _json_response({"error": f"{type(exc).__name__}: {exc}"})


# ---------------------------------------------------------------------------
# Data API helpers: realtime + metadata
# ---------------------------------------------------------------------------


def execute_ga4_realtime_report(
    property_id: str,
    *,
    dimensions: Optional[List[str]] = None,
    metrics: Optional[List[str]] = None,
    limit: int = 100,
    minutes_ago: int = 29,
    dimension_filter: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    pid = _property_path(property_id)
    body: Dict[str, Any] = {
        "limit": max(1, min(int(limit), 100000)),
        "minuteRanges": [
            {"startMinutesAgo": max(0, min(int(minutes_ago), 59)), "endMinutesAgo": 0}
        ],
    }
    if dimensions:
        body["dimensions"] = [{"name": d} for d in dimensions]
    body["metrics"] = [{"name": m} for m in (metrics or ["activeUsers"])]
    if dimension_filter:
        body["dimensionFilter"] = dimension_filter

    status, payload = _ga4_request(
        "POST",
        GA4_DATA_API,
        f"/properties/{pid}:runRealtimeReport",
        body=body,
    )
    if status >= 400:
        return {"error": payload, "status": status, "propertyId": pid}
    rows = _parse_report_rows(payload if isinstance(payload, dict) else {})
    return {
        "status": status,
        "propertyId": pid,
        "minutesAgo": body["minuteRanges"][0]["startMinutesAgo"],
        "rowCount": len(rows),
        "rows": rows,
        "totals": payload.get("totals") if isinstance(payload, dict) else None,
    }


def fetch_ga4_metadata(property_id: str, *, search: str = "", custom_only: bool = False) -> Dict[str, Any]:
    pid = _property_path(property_id)
    status, payload = _ga4_request("GET", GA4_DATA_API, f"/properties/{pid}/metadata")
    if status >= 400:
        return {"error": payload, "status": status, "propertyId": pid}
    needle = (search or "").strip().lower()

    def _keep(item: Dict[str, Any]) -> bool:
        if custom_only and not item.get("customDefinition"):
            return False
        if not needle:
            return True
        haystack = " ".join(
            str(item.get(k, "")) for k in ("apiName", "uiName", "category", "description")
        ).lower()
        return needle in haystack

    def _slim(item: Dict[str, Any], *, metric: bool) -> Dict[str, Any]:
        out = {
            "apiName": item.get("apiName"),
            "uiName": item.get("uiName"),
            "category": item.get("category"),
            "custom": bool(item.get("customDefinition")),
        }
        if metric:
            out["type"] = item.get("type")
        return out

    dims = [_slim(d, metric=False) for d in payload.get("dimensions", []) if _keep(d)]
    mets = [_slim(m, metric=True) for m in payload.get("metrics", []) if _keep(m)]
    return {
        "status": status,
        "propertyId": pid,
        "dimensionCount": len(dims),
        "metricCount": len(mets),
        "dimensions": dims,
        "metrics": mets,
    }


# ---------------------------------------------------------------------------
# Admin API helpers: property config
# ---------------------------------------------------------------------------


def fetch_ga4_property_details(property_id: str) -> Dict[str, Any]:
    pid = _property_path(property_id)
    status, prop = _ga4_request("GET", GA4_ADMIN_API, f"/properties/{pid}")
    if status >= 400:
        return {"error": prop, "status": status, "propertyId": pid}
    stream_status, streams = _ga4_admin_list(f"/properties/{pid}/dataStreams", "dataStreams")
    return {
        "status": status,
        "propertyId": pid,
        "property": prop,
        "dataStreams": streams if stream_status < 400 else {"error": streams, "status": stream_status},
    }


def fetch_ga4_google_ads_links(property_id: str) -> Dict[str, Any]:
    pid = _property_path(property_id)
    status, links = _ga4_admin_list(f"/properties/{pid}/googleAdsLinks", "googleAdsLinks")
    if status >= 400:
        return {"error": links, "status": status, "propertyId": pid}
    return {
        "status": status,
        "propertyId": pid,
        "count": len(links),
        "googleAdsLinks": [
            {
                "name": link.get("name"),
                "customerId": link.get("customerId"),
                "canManageClients": link.get("canManageClients"),
                "adsPersonalizationEnabled": link.get("adsPersonalizationEnabled"),
                "createTime": link.get("createTime"),
            }
            for link in links
        ],
    }


def fetch_ga4_key_events(property_id: str) -> Dict[str, Any]:
    pid = _property_path(property_id)
    status, events = _ga4_admin_list(f"/properties/{pid}/keyEvents", "keyEvents")
    if status >= 400:
        return {"error": events, "status": status, "propertyId": pid}
    return {
        "status": status,
        "propertyId": pid,
        "count": len(events),
        "keyEvents": [
            {
                "eventName": e.get("eventName"),
                "countingMethod": e.get("countingMethod"),
                "custom": e.get("custom"),
                "createTime": e.get("createTime"),
                "defaultValue": e.get("defaultValue"),
            }
            for e in events
        ],
    }


def fetch_ga4_custom_definitions(property_id: str) -> Dict[str, Any]:
    pid = _property_path(property_id)
    dim_status, dims = _ga4_admin_list(f"/properties/{pid}/customDimensions", "customDimensions")
    met_status, mets = _ga4_admin_list(f"/properties/{pid}/customMetrics", "customMetrics")
    return {
        "propertyId": pid,
        "customDimensions": dims if dim_status < 400 else {"error": dims, "status": dim_status},
        "customMetrics": mets if met_status < 400 else {"error": mets, "status": met_status},
    }


def _run_tool(name: str, fn) -> str:
    try:
        return _json_response(fn())
    except Exception as exc:
        logger.exception("%s failed", name)
        return _json_response({"error": f"{type(exc).__name__}: {exc}"})


_PropertyIdArg = Annotated[
    Optional[str],
    Field(default=None, description="GA4 property ID (defaults to GOOGLE_GA4_PROPERTY_ID)"),
]
_StartDateArg = Annotated[str, Field(description="YYYY-MM-DD or relative e.g. 28daysAgo")]
_EndDateArg = Annotated[str, Field(description="YYYY-MM-DD or today")]


# ---------------------------------------------------------------------------
# MCP tools: discovery / configuration
# ---------------------------------------------------------------------------


@mcp.tool()
async def get_ga4_metadata(
    property_id: _PropertyIdArg = None,
    search: Annotated[
        str, Field(description="Optional substring filter on name/category, e.g. 'revenue'")
    ] = "",
    custom_only: Annotated[bool, Field(description="Only custom dimensions/metrics")] = False,
) -> str:
    """
    List the dimensions and metrics available on a GA4 property (standard + custom).

    Call this before run_ga4_report when unsure of an API name.
    """
    return _run_tool(
        "get_ga4_metadata",
        lambda: fetch_ga4_metadata(_property_path(property_id), search=search, custom_only=custom_only),
    )


@mcp.tool()
async def get_ga4_property_details(property_id: _PropertyIdArg = None) -> str:
    """GA4 property settings (time zone, currency, industry) plus its web/app data streams."""
    return _run_tool("get_ga4_property_details", lambda: fetch_ga4_property_details(_property_path(property_id)))


@mcp.tool()
async def list_ga4_google_ads_links(property_id: _PropertyIdArg = None) -> str:
    """Google Ads accounts linked to a GA4 property (needed for cost/ROAS in GA4 reports)."""
    return _run_tool("list_ga4_google_ads_links", lambda: fetch_ga4_google_ads_links(_property_path(property_id)))


@mcp.tool()
async def list_ga4_key_events(property_id: _PropertyIdArg = None) -> str:
    """List key events (GA4's current name for conversions) configured on a property."""
    return _run_tool("list_ga4_key_events", lambda: fetch_ga4_key_events(_property_path(property_id)))


@mcp.tool()
async def list_ga4_custom_definitions(property_id: _PropertyIdArg = None) -> str:
    """List custom dimensions and custom metrics registered on a GA4 property."""
    return _run_tool(
        "list_ga4_custom_definitions", lambda: fetch_ga4_custom_definitions(_property_path(property_id))
    )


# ---------------------------------------------------------------------------
# MCP tools: reports
# ---------------------------------------------------------------------------


@mcp.tool()
async def run_ga4_realtime_report(
    property_id: _PropertyIdArg = None,
    dimensions: Annotated[
        Optional[str],
        Field(
            default=None,
            description="Comma-separated realtime dimensions, e.g. unifiedScreenName,country,deviceCategory,eventName",
        ),
    ] = None,
    metrics: Annotated[
        Optional[str],
        Field(default=None, description="Comma-separated realtime metrics: activeUsers, eventCount, keyEvents, screenPageViews"),
    ] = None,
    minutes_ago: Annotated[int, Field(description="Look-back window in minutes (max 29 standard, 59 GA4 360)", ge=1, le=59)] = 29,
    dimension_filter: Annotated[
        Optional[str], Field(default=None, description="Same syntax as run_ga4_report dimension_filter")
    ] = None,
    limit: Annotated[int, Field(description="Max rows", ge=1, le=10000)] = 50,
) -> str:
    """Realtime GA4 data (last ~30 minutes): who is on the site now, which pages, which events."""

    def _go() -> Dict[str, Any]:
        return execute_ga4_realtime_report(
            _property_path(property_id),
            dimensions=[d.strip() for d in (dimensions or "").split(",") if d.strip()] or None,
            metrics=[m.strip() for m in (metrics or "").split(",") if m.strip()] or None,
            limit=limit,
            minutes_ago=minutes_ago,
            dimension_filter=_parse_filter(dimension_filter, kind="dimension"),
        )

    return _run_tool("run_ga4_realtime_report", _go)


@mcp.tool()
async def get_ga4_page_performance(
    property_id: _PropertyIdArg = None,
    start_date: _StartDateArg = "28daysAgo",
    end_date: _EndDateArg = "today",
    path_contains: Annotated[str, Field(description="Optional pagePath substring filter, e.g. /blog/")] = "",
    limit: Annotated[int, Field(description="Max pages", ge=1, le=1000)] = 50,
) -> str:
    """Views, users, engagement time and key events per page (pagePath + pageTitle)."""
    return _run_tool(
        "get_ga4_page_performance",
        lambda: execute_ga4_report(
            _property_path(property_id),
            start_date=start_date,
            end_date=end_date,
            dimensions=["pagePath", "pageTitle"],
            metrics=["screenPageViews", "activeUsers", "userEngagementDuration", "engagementRate", "keyEvents"],
            dimension_filter=_parse_filter(f"pagePath=~{path_contains}", kind="dimension") if path_contains else None,
            order_bys=_top_by("screenPageViews"),
            limit=limit,
        ),
    )


@mcp.tool()
async def get_ga4_event_counts(
    property_id: _PropertyIdArg = None,
    start_date: _StartDateArg = "28daysAgo",
    end_date: _EndDateArg = "today",
    event_name: Annotated[str, Field(description="Optional exact eventName to isolate, e.g. generate_lead")] = "",
    by_page: Annotated[bool, Field(description="Also break down by pagePath")] = False,
    limit: Annotated[int, Field(description="Max rows", ge=1, le=1000)] = 100,
) -> str:
    """Event counts and users per eventName (optionally per page) — verify tracking and lead events."""
    dims = ["eventName"] + (["pagePath"] if by_page else [])
    return _run_tool(
        "get_ga4_event_counts",
        lambda: execute_ga4_report(
            _property_path(property_id),
            start_date=start_date,
            end_date=end_date,
            dimensions=dims,
            metrics=["eventCount", "totalUsers", "keyEvents", "eventValue"],
            dimension_filter=_parse_filter(f"eventName=={event_name}", kind="dimension") if event_name else None,
            order_bys=_top_by("eventCount"),
            limit=limit,
        ),
    )


@mcp.tool()
async def get_ga4_daily_trend(
    property_id: _PropertyIdArg = None,
    start_date: _StartDateArg = "28daysAgo",
    end_date: _EndDateArg = "today",
    metrics: Annotated[
        str, Field(description="Comma-separated metrics")
    ] = "sessions,activeUsers,newUsers,keyEvents,engagementRate",
    channel_group: Annotated[
        str, Field(description="Optional sessionDefaultChannelGroup filter, e.g. 'Paid Search' or 'Organic Search'")
    ] = "",
) -> str:
    """Day-by-day trend of core metrics, optionally for a single channel group."""
    metric_list = [m.strip() for m in metrics.split(",") if m.strip()]
    return _run_tool(
        "get_ga4_daily_trend",
        lambda: execute_ga4_report(
            _property_path(property_id),
            start_date=start_date,
            end_date=end_date,
            dimensions=["date"],
            metrics=metric_list,
            dimension_filter=(
                _parse_filter(f"sessionDefaultChannelGroup=={channel_group}", kind="dimension")
                if channel_group
                else None
            ),
            order_bys=[{"dimension": {"dimensionName": "date"}, "desc": False}],
            limit=400,
        ),
    )


@mcp.tool()
async def get_ga4_audience_breakdown(
    property_id: _PropertyIdArg = None,
    start_date: _StartDateArg = "28daysAgo",
    end_date: _EndDateArg = "today",
    breakdown: Annotated[
        str,
        Field(
            description="Comma-separated dimensions, e.g. deviceCategory | country,city | "
            "newVsReturning | userAgeBracket,userGender | browser | operatingSystem | language"
        ),
    ] = "deviceCategory",
    limit: Annotated[int, Field(description="Max rows", ge=1, le=1000)] = 50,
) -> str:
    """Sessions, users, engagement and key events split by device, geo, demographics or tech."""
    return _run_tool(
        "get_ga4_audience_breakdown",
        lambda: execute_ga4_report(
            _property_path(property_id),
            start_date=start_date,
            end_date=end_date,
            dimensions=[d.strip() for d in breakdown.split(",") if d.strip()],
            metrics=["sessions", "activeUsers", "newUsers", "engagementRate", "keyEvents"],
            order_bys=_top_by("sessions"),
            limit=limit,
        ),
    )


@mcp.tool()
async def get_ga4_google_ads_campaign_performance(
    property_id: _PropertyIdArg = None,
    start_date: _StartDateArg = "28daysAgo",
    end_date: _EndDateArg = "today",
    include_ad_group: Annotated[bool, Field(description="Break down by ad group too")] = False,
    include_keyword: Annotated[bool, Field(description="Break down by keyword text too")] = False,
    limit: Annotated[int, Field(description="Max rows", ge=1, le=1000)] = 100,
) -> str:
    """
    Google Ads traffic as GA4 sees it: cost, clicks, sessions, engagement, key events and ROAS
    per campaign. Requires a Google Ads link on the property (see list_ga4_google_ads_links).
    """
    dims = ["sessionGoogleAdsCampaignName"]
    if include_ad_group:
        dims.append("sessionGoogleAdsAdGroupName")
    if include_keyword:
        dims.append("sessionGoogleAdsKeyword")
    return _run_tool(
        "get_ga4_google_ads_campaign_performance",
        lambda: execute_ga4_report(
            _property_path(property_id),
            start_date=start_date,
            end_date=end_date,
            dimensions=dims,
            metrics=[
                "advertiserAdCost",
                "advertiserAdClicks",
                "sessions",
                "engagementRate",
                "keyEvents",
                "totalRevenue",
                "returnOnAdSpend",
            ],
            order_bys=_top_by("advertiserAdCost"),
            limit=limit,
        ),
    )


@mcp.tool()
async def get_ga4_ecommerce_performance(
    property_id: _PropertyIdArg = None,
    start_date: _StartDateArg = "28daysAgo",
    end_date: _EndDateArg = "today",
    by: Annotated[
        str, Field(description="itemName | itemCategory | sessionSource,sessionMedium | date")
    ] = "itemName",
    limit: Annotated[int, Field(description="Max rows", ge=1, le=1000)] = 50,
) -> str:
    """Purchases and revenue. Item dimensions return item metrics; others return session-level ecommerce."""
    dims = [d.strip() for d in by.split(",") if d.strip()]
    item_scoped = any(d.startswith("item") for d in dims)
    metrics = (
        ["itemsViewed", "itemsAddedToCart", "itemsPurchased", "itemRevenue"]
        if item_scoped
        else ["sessions", "ecommercePurchases", "purchaseRevenue", "averagePurchaseRevenue", "purchaserRate"]
    )
    return _run_tool(
        "get_ga4_ecommerce_performance",
        lambda: execute_ga4_report(
            _property_path(property_id),
            start_date=start_date,
            end_date=end_date,
            dimensions=dims,
            metrics=metrics,
            order_bys=_top_by("itemRevenue" if item_scoped else "purchaseRevenue"),
            limit=limit,
        ),
    )
