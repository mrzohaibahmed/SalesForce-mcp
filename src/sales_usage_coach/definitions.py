"""Measurement definitions that the sales practices document may set.

Claude reads the document and passes its definitions (e.g. "stale after 7 days", "contact leads
within 2 hours") as tool parameters, so metrics are counted the way the document defines them.
Anything not passed falls back to config.yaml.
"""
from __future__ import annotations

from .settings import ConfigError
from .sf import check_field

LIMITS = {
    "stale_opp_days": (1, 365),
    "stale_lead_days": (1, 365),
    "lead_sla_hours": (0.1, 720),
}


def _number(name: str, value, integer: bool):
    lo, hi = LIMITS[name]
    try:
        num = float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{name} must be a number") from None
    if not lo <= num <= hi:
        raise ConfigError(f"{name} must be between {lo} and {hi}")
    return int(round(num)) if integer else num


def apply_definitions(
    cfg: dict,
    stale_opp_days=None,
    stale_lead_days=None,
    lead_sla_hours=None,
    required_fields=None,
) -> dict:
    """Override cfg in place with the given definitions; return the definitions in effect."""
    source = {}
    if stale_opp_days not in (None, ""):
        cfg["stale_opp_days"] = _number("stale_opp_days", stale_opp_days, True)
        source["stale_opp_days"] = "document"
    if stale_lead_days not in (None, ""):
        cfg["stale_lead_days"] = _number("stale_lead_days", stale_lead_days, True)
        source["stale_lead_days"] = "document"
    if lead_sla_hours not in (None, ""):
        cfg["lead_sla_hours"] = _number("lead_sla_hours", lead_sla_hours, False)
        source["lead_sla_hours"] = "document"
    if required_fields not in (None, "", []):
        fields = required_fields.split(",") if isinstance(required_fields, str) else list(required_fields)
        fields = [check_field(f.strip()) for f in fields if str(f).strip()]
        if fields:
            cfg.setdefault("opportunity", {})["required_fields"] = fields
            source["required_fields"] = "document"
    used = {
        "stale_opp_days": cfg.get("stale_opp_days"),
        "stale_lead_days": cfg.get("stale_lead_days"),
        "lead_sla_hours": cfg.get("lead_sla_hours"),
        "required_fields": list((cfg.get("opportunity") or {}).get("required_fields") or []),
    }
    used["source"] = {k: source.get(k, "config default") for k in used}
    return used
