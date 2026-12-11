"""Metric registry: named metrics extracted from a snapshot, scored against playbook targets."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from .periods import rnd


def _get(snap: dict, *path):
    cur = snap
    for p in path:
        if not isinstance(cur, dict) or cur.get("available") is False:
            return None
        cur = cur.get(p)
    return cur


def _per_open_opp_per_week(snap: dict):
    linked = _get(snap, "activity", "linked", "opportunity")
    open_opps = _get(snap, "pipeline", "open_opps")
    weeks = snap.get("_weeks")
    if linked is None or not open_opps or not weeks:
        return None
    return round(linked / open_opps / weeks, 2)


@dataclass(frozen=True)
class Metric:
    name: str
    extract: Callable[[dict], object]
    better: str            # "higher" or "lower"
    snapshot: bool = False  # point-in-time: not comparable across periods
    description: str = ""


METRICS: dict[str, Metric] = {
    m.name: m
    for m in [
        Metric("login_days_per_week", lambda s: _get(s, "adoption", "logins", "login_days_per_week"), "higher",
               description="Distinct days with a successful login, per week"),
        Metric("failed_logins", lambda s: _get(s, "adoption", "logins", "failed_logins"), "lower"),
        Metric("mobile_login_pct", lambda s: _get(s, "adoption", "logins", "mobile_pct"), "higher"),
        Metric("report_views_per_week", lambda s: _get(s, "adoption", "event_monitoring", "reports_viewed_per_week"), "higher",
               description="Needs Event Monitoring"),
        Metric("dashboard_views_per_week", lambda s: _get(s, "adoption", "event_monitoring", "dashboards_viewed_per_week"), "higher",
               description="Needs Event Monitoring"),
        Metric("report_exports", lambda s: _get(s, "adoption", "event_monitoring", "report_exports"), "lower",
               description="Needs Event Monitoring"),
        Metric("calls_per_week", lambda s: _get(s, "activity", "per_week", "calls"), "higher"),
        Metric("emails_per_week", lambda s: _get(s, "activity", "per_week", "emails"), "higher"),
        Metric("meetings_per_week", lambda s: _get(s, "activity", "per_week", "meetings"), "higher"),
        Metric("activities_per_week", lambda s: _get(s, "activity", "per_week", "all"), "higher"),
        Metric("activity_linked_pct", lambda s: _get(s, "activity", "linked_pct"), "higher",
               description="% of activities linked to an Opportunity, Account or Lead"),
        Metric("overdue_tasks", lambda s: _get(s, "activity", "overdue_tasks_now"), "lower", snapshot=True),
        Metric("activities_per_open_opp_per_week", _per_open_opp_per_week, "higher"),
        Metric("account_coverage_pct", lambda s: _get(s, "activity", "account_coverage", "coverage_pct"), "higher",
               description="% of owned accounts with the rep's activity in the period"),
        Metric("speed_to_lead_median_hours", lambda s: _get(s, "leads", "speed_to_lead_median_hours"), "lower"),
        Metric("leads_within_sla_pct", lambda s: _get(s, "leads", "within_sla_pct"), "higher"),
        Metric("leads_never_contacted_pct", lambda s: _get(s, "leads", "never_contacted_pct"), "lower"),
        Metric("stale_open_leads", lambda s: _get(s, "leads", "stale_open_leads_now"), "lower", snapshot=True),
        Metric("lead_conversion_pct", lambda s: _get(s, "leads", "conversion_pct"), "higher"),
        Metric("opps_past_close_date", lambda s: _get(s, "pipeline", "past_close_date"), "lower", snapshot=True),
        Metric("stale_opps", lambda s: _get(s, "pipeline", "stale_opps"), "lower", snapshot=True),
        Metric("opps_missing_fields_pct", lambda s: _get(s, "pipeline", "missing_required_pct"), "lower", snapshot=True),
        Metric("opps_without_contact_roles_pct", lambda s: _get(s, "pipeline", "without_contact_roles_pct"), "lower", snapshot=True),
        Metric("skipped_stages", lambda s: _get(s, "stages", "skipped_stage_transitions"), "lower"),
        Metric("close_date_pushes_per_opp", lambda s: _get(s, "stages", "close_date_pushes_per_opp"), "lower"),
        Metric("win_rate_pct", lambda s: _get(s, "outcomes", "win_rate_pct"), "higher"),
        Metric("forecast_accuracy_pct", lambda s: _get(s, "outcomes", "forecast_accuracy_pct"), "higher",
               description="% of opps in Commit at period start (closing in period) that were won"),
        Metric("avg_sales_cycle_days", lambda s: _get(s, "outcomes", "avg_sales_cycle_days"), "lower"),
        Metric("avg_deal_size", lambda s: _get(s, "outcomes", "avg_deal_size"), "higher"),
        Metric("renewal_upsell_open", lambda s: _get(s, "outcomes", "renewal_upsell_open"), "higher", snapshot=True),
        Metric("team_coverage_pct", lambda s: _get(s, "team", "team_coverage_pct"), "higher", snapshot=True,
               description="% of direct reports' open opps with activity in the last stale_opp_days"),
    ]
}


def target_text(target: dict) -> str:
    parts = []
    if "min" in target:
        parts.append(f">= {target['min']}")
    if "max" in target:
        parts.append(f"<= {target['max']}")
    return " and ".join(parts)


def score(value, target: dict, above_margin_pct: float = 20) -> tuple[str, bool]:
    """Return (status, gap). status: meets | below | above | n/a.

    - value < min           -> below (gap)
    - value > max           -> above (gap)
    - min-only and value >= min * (1 + margin) -> above (no gap: beating target)
    """
    if value is None:
        return "n/a", False
    lo, hi = target.get("min"), target.get("max")
    if lo is not None and value < lo:
        return "below", True
    if hi is not None and value > hi:
        return "above", True
    if lo is not None and hi is None and value >= lo * (1 + above_margin_pct / 100) and value > lo:
        return "above", False
    return "meets", False


def scorecard(snap: dict, playbook: dict, above_margin_pct: float = 20) -> tuple[dict, list[str], list[str]]:
    """Returns (scorecard, gap metric names, unknown metric names in playbook)."""
    card, gaps, unknown = {}, [], []
    for name, target in (playbook.get("metrics") or {}).items():
        metric = METRICS.get(name)
        if metric is None:
            unknown.append(name)
            continue
        value = metric.extract(snap)
        status, gap = score(value, target or {}, above_margin_pct)
        card[name] = {"value": value, "target": target_text(target or {}), "status": status}
        if gap:
            gaps.append(name)
    return card, gaps, unknown


def trend(name: str, current, previous) -> dict:
    metric = METRICS[name]
    if current is None or previous is None:
        return {"current": current, "previous": previous, "change": None, "trend": "n/a"}
    change = rnd(current - previous, 2)
    if change == 0:
        direction = "flat"
    elif (change > 0) == (metric.better == "higher"):
        direction = "improved"
    else:
        direction = "worsened"
    return {"current": current, "previous": previous, "change": change, "trend": direction}
