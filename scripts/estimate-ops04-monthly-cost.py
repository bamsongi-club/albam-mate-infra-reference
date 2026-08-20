#!/usr/bin/env python3
"""P2 CloudWatch observability monthly cost and deployment gate estimator."""

from __future__ import annotations

import argparse
import json
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any


MONEY_SCALE = Decimal("0.01")
GB_SCALE = Decimal("0.000001")


def no_observation(snapshot_id: str, reason: str) -> dict[str, Any]:
    return {
        "schemaVersion": 2,
        "status": "NO_OBSERVATION",
        "reasons": [reason],
        "snapshotId": snapshot_id,
        "deploymentAllowed": False,
        "estimatedMonthlyCostUsd": None,
    }


def decimal(value: Any) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError("a decimal value is required")
    return Decimal(str(value))


def integer(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("a non-negative JSON integer is required")
    return value


def money(amount: Decimal) -> str:
    return format(amount.quantize(MONEY_SCALE, rounding=ROUND_HALF_UP), "f")


def estimate(value: dict[str, Any]) -> dict[str, Any]:
    snapshot_id = str(value.get("snapshotId", "unknown"))
    if value.get("schemaVersion") != 2:
        return no_observation(snapshot_id, "ASSUMPTIONS_MISSING")

    pricing = value.get("pricing")
    gate = value.get("deploymentGate")
    p2 = value.get("p2NewObservability")
    host = value.get("existingHostObservability")
    if not all(isinstance(section, dict) for section in (pricing, gate, p2, host)):
        return no_observation(snapshot_id, "ASSUMPTIONS_MISSING")

    metric_inventory = p2.get("metricInventory")
    log_inventory = p2.get("centralLogInventory")
    if not isinstance(metric_inventory, list) or not metric_inventory:
        return no_observation(snapshot_id, "METRIC_INVENTORY_MISSING")
    if not isinstance(log_inventory, list) or not log_inventory:
        return no_observation(snapshot_id, "LOG_INVENTORY_MISSING")

    try:
        days = integer(p2["daysPerMonth"])
        interval = integer(p2["exportIntervalSeconds"])
        bytes_per_data_point = integer(p2["bytesPerDataPoint"])
        decimal_bytes_per_gb = integer(pricing["decimalBytesPerGb"])
        series_limit = integer(gate["maximumP2ApplicationMetricSeries"])
        alarm_metrics = integer(p2["standardAlarmMetricCount"])
        total_dashboards = integer(p2["totalDashboardCount"])
        free_dashboards = integer(p2["freeDashboardCount"])
        host_alarm_metrics = integer(host["standardAlarmMetricCount"])
        host_dashboards = integer(host["totalDashboardCount"])
        samples_value = p2["metricApiSamples"]
        metric_api_samples = None if samples_value is None else integer(samples_value)
        otel_rate = decimal(pricing["otelIngestionUsdPerGb"])
        log_rate = decimal(pricing["logIngestionUsdPerGb"])
        dashboard_rate = decimal(pricing["dashboardUsdPerMonth"])
        alarm_rate = decimal(pricing["standardAlarmUsdPerMetricMonth"])
        api_rate = decimal(pricing["metricApiUsdPerMillionSamples"])
        budget = decimal(p2["monthlyBudgetUsd"])
        if interval == 0 or decimal_bytes_per_gb == 0:
            raise ValueError("divisor must be positive")
        if min(otel_rate, log_rate, dashboard_rate, alarm_rate, api_rate, budget) < 0:
            raise ValueError("pricing values must be non-negative")
    except (KeyError, InvalidOperation, TypeError, ValueError):
        return no_observation(snapshot_id, "ASSUMPTIONS_INVALID")

    unknown_metrics: list[str] = []
    known_series = 0
    weighted_series = 0
    try:
        for metric in metric_inventory:
            if not isinstance(metric, dict) or not isinstance(metric.get("meter"), str):
                raise ValueError("invalid metric inventory")
            series = metric.get("seriesPerRelease")
            data_points = integer(metric["dataPointsPerSeriesPerExport"])
            if series is None:
                unknown_metrics.append(metric["meter"])
                continue
            series = integer(series)
            known_series += series
            weighted_series += series * data_points
    except (KeyError, TypeError, ValueError):
        return no_observation(snapshot_id, "METRIC_INVENTORY_INVALID")

    unknown_logs: list[str] = []
    observed_log_gb = Decimal(0)
    try:
        for log_group in log_inventory:
            if not isinstance(log_group, dict) or not isinstance(log_group.get("name"), str):
                raise ValueError("invalid log inventory")
            count = integer(log_group["groupCount"])
            if integer(log_group["retentionDays"]) != 14:
                raise ValueError("P2 central logs must retain for 14 days")
            ingestion = log_group.get("ingestionGbPerGroupMonth")
            if ingestion is None:
                unknown_logs.append(log_group["name"])
                continue
            ingestion_decimal = decimal(ingestion)
            if ingestion_decimal < 0:
                raise ValueError("log ingestion must be non-negative")
            observed_log_gb += ingestion_decimal * count
    except (KeyError, InvalidOperation, TypeError, ValueError):
        return no_observation(snapshot_id, "LOG_INVENTORY_INVALID")

    exports = Decimal(days * 86400) / Decimal(interval)
    ingestion_gb_lower_bound = (
        exports * Decimal(weighted_series) * Decimal(bytes_per_data_point)
        / Decimal(decimal_bytes_per_gb)
    )
    otel_lower_bound = ingestion_gb_lower_bound * otel_rate
    paid_dashboards = max(total_dashboards - free_dashboards, 0)
    dashboards = Decimal(paid_dashboards) * dashboard_rate
    alarms = Decimal(alarm_metrics) * alarm_rate
    logs = None if unknown_logs else observed_log_gb * log_rate
    api_queries = (
        None
        if metric_api_samples is None
        else Decimal(metric_api_samples) / Decimal(1000000) * api_rate
    )
    known_monthly_lower_bound = otel_lower_bound + dashboards + alarms

    reasons: list[str] = []
    if gate.get("priceEligibilitySignal") != "AVAILABLE":
        reasons.append("PRICE_ELIGIBILITY_SIGNAL_MISSING")
    if unknown_metrics:
        reasons.append("METRIC_SERIES_NOT_BOUNDED")
    if known_series > series_limit:
        reasons.append("METRIC_SERIES_LIMIT_EXCEEDED")
    if unknown_logs:
        reasons.append("LOG_INGESTION_NOT_MEASURED")
    if api_queries is None:
        reasons.append("ALARM_QUERY_SAMPLES_NOT_MEASURED")
    if known_monthly_lower_bound > budget:
        reasons.append("KNOWN_MONTHLY_COST_LOWER_BOUND_EXCEEDED")

    complete_total = None
    if logs is not None and api_queries is not None and not unknown_metrics:
        complete_total = otel_lower_bound + dashboards + alarms + logs + api_queries
        if complete_total > budget:
            reasons.append("MONTHLY_BUDGET_EXCEEDED")

    blocked = any(reason in reasons for reason in (
        "METRIC_SERIES_LIMIT_EXCEEDED",
        "KNOWN_MONTHLY_COST_LOWER_BOUND_EXCEEDED",
        "MONTHLY_BUDGET_EXCEEDED",
    ))
    status = "BLOCKED_REAPPROVAL" if blocked else "NO_OBSERVATION" if reasons else "PASS"

    return {
        "schemaVersion": 2,
        "status": status,
        "reasons": reasons,
        "snapshotId": snapshot_id,
        "currency": value.get("currency", "USD"),
        "deploymentAllowed": status == "PASS",
        "p2NewObservability": {
            "knownApplicationMetricSeries": known_series,
            "maximumApplicationMetricSeries": series_limit,
            "unboundedMetricNames": unknown_metrics,
            "estimatedMetricIngestionGbLowerBound": format(
                ingestion_gb_lower_bound.quantize(GB_SCALE), "f"
            ),
            "unmeasuredCentralLogGroups": unknown_logs,
            "centralLogIngestionGb": None if unknown_logs else format(observed_log_gb, "f"),
            "standardAlarmMetricCount": alarm_metrics,
            "totalDashboardCount": total_dashboards,
            "paidDashboardCount": paid_dashboards,
            "componentsUsd": {
                "otelMetricIngestionLowerBound": money(otel_lower_bound),
                "centralLogs": None if logs is None else money(logs),
                "dashboard": money(dashboards),
                "alarm": money(alarms),
                "metricApiQueries": None if api_queries is None else money(api_queries),
            },
            "knownMonthlyCostLowerBoundUsd": money(known_monthly_lower_bound),
        },
        "existingHostObservability": {
            "includedInP2Budget": False,
            "metricCostStatus": host.get("metricCostStatus", "NO_OBSERVATION"),
            "standardAlarmMetricCount": host_alarm_metrics,
            "totalDashboardCount": host_dashboards,
        },
        "estimatedMonthlyCostUsd": None if complete_total is None else money(complete_total),
        "monthlyBudgetUsd": money(budget),
        "actualInvoiceAmount": False,
    }


def read_json(path: Path) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        raise ValueError(f"regular JSON file is required: {path}")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("JSON object is required")
    return value


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--assumptions", required=True, type=Path)
    args = parser.parse_args()
    result = estimate(read_json(args.assumptions))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "PASS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
