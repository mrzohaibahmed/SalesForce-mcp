"""sales-usage-coach MCP server (stdio). Read-only view of how the sales team uses Salesforce."""
from __future__ import annotations

import logging

from mcp.server.fastmcp import FastMCP

from . import prompts
from .practices import get_practices
from .reports import save_report as _save_report
from .service import Coach
from .settings import load_config, load_env, seed_config_dir, setup_logging

log = logging.getLogger("sales_usage_coach")

mcp = FastMCP(
    "sales-usage-coach",
    instructions=(
        "Read-only review of how sales reps use Salesforce versus their role playbook. "
        "Tools return aggregated metrics only. 'user' accepts a Salesforce user id, username, "
        "or a masked label such as 'Rep 03'. Reps are judged against the team's sales practices "
        "document: read it with get_sales_practices first. Use the sales_usage_review prompt for "
        "the write-up format."
    ),
)
coach = Coach()



@mcp.tool()
def list_sales_users() -> dict:
    """All active users that are reviewed (every active full-license user except the integration user, unless a scope is configured), with Profile, Role, Manager, LastLoginDate and detected role (sdr, account_executive, account_manager, sales_manager or other_user)."""
    return coach.list_sales_users()


@mcp.tool()
def get_adoption(user: str, days: int = 30) -> dict:
    """Login days, failed logins, web vs mobile (LoginHistory); report/dashboard views and report
    exports if Event Monitoring is available, otherwise 'not available'."""
    return coach.get_adoption(user, days)


@mcp.tool()
def get_activity_summary(user: str, days: int = 30) -> dict:
    """Tasks and Events by type (calls, emails, meetings) per week, completed/open/overdue, % linked
    to an Opportunity, Account or Lead, and owned-account coverage."""
    return coach.get_activity_summary(user, days)


@mcp.tool()
def get_lead_handling(user: str, days: int = 30, stale_lead_days: int | None = None, lead_sla_hours: float | None = None) -> dict:
    """Leads created in the period: speed to lead, never contacted, conversion; plus open and stale leads now.
    Pass stale_lead_days / lead_sla_hours when the sales practices document defines them."""
    return coach.get_lead_handling(user, days, dict(stale_lead_days=stale_lead_days, lead_sla_hours=lead_sla_hours))


@mcp.tool()
def get_pipeline_hygiene(user: str, days: int = 30, stale_opp_days: int | None = None, required_fields: str | None = None) -> dict:
    """Open opportunities now: past close date, no activity in N days, missing required fields, no contact roles.
    Pass stale_opp_days / required_fields (comma-separated API names) when the sales practices document defines them."""
    return coach.get_pipeline_hygiene(user, days, dict(stale_opp_days=stale_opp_days, required_fields=required_fields))


@mcp.tool()
def get_stage_discipline(user: str, days: int = 30) -> dict:
    """From opportunity history: average days per stage, skipped stages, backward moves, close-date pushes, amount changes."""
    return coach.get_stage_discipline(user, days)


@mcp.tool()
def get_outcomes(user: str, days: int = 30) -> dict:
    """Won/lost, win rate, average deal size, sales cycle, new/renewal/upsell split and forecast accuracy for the period."""
    return coach.get_outcomes(user, days)


@mcp.tool()
def get_role_playbook(role: str) -> dict:
    """Intended use and metric targets for a playbook role (key or display name, e.g. 'sdr' or 'Account Executive')."""
    return coach.get_role_playbook(role)


@mcp.tool()
def get_sales_practices(offset: int = 0, max_chars: int = 15000) -> dict:
    """Text of the team's sales practices document (PDF/TXT chosen in the extension settings):
    how a sales user is expected to use Salesforce. Use next_offset to read further. Returns
    configured=false if no document is set."""
    return get_practices(load_config(), offset, max_chars)


@mcp.tool()
def evaluate_rep(user: str, days: int = 30, stale_opp_days: int | None = None, stale_lead_days: int | None = None, lead_sla_hours: float | None = None, required_fields: str | None = None) -> dict:
    """Every metric for one rep plus their role and `standard` (how to judge: the sales practices document; a meets/below/above scorecard only if numeric targets are set).
    Pass the sales practices document's own definitions when it states them: stale_opp_days (no activity for N days = stale), stale_lead_days, lead_sla_hours (contact new leads within N hours), required_fields (comma-separated Opportunity API names). Omitted = config defaults; the output's `definitions` shows what was used."""
    return coach.evaluate_rep(user, days, dict(stale_opp_days=stale_opp_days, stale_lead_days=stale_lead_days, lead_sla_hours=lead_sla_hours, required_fields=required_fields))


@mcp.tool()
def team_summary(days: int = 30, stale_opp_days: int | None = None, stale_lead_days: int | None = None, lead_sla_hours: float | None = None, required_fields: str | None = None) -> dict:
    """One compact row per rep with key metrics, plus `standard` (what to judge against). Gap columns appear only if numeric targets are set.
    Pass the sales practices document's own definitions when it states them: stale_opp_days (no activity for N days = stale), stale_lead_days, lead_sla_hours (contact new leads within N hours), required_fields (comma-separated Opportunity API names). Omitted = config defaults; the output's `definitions` shows what was used."""
    return coach.team_summary(days, dict(stale_opp_days=stale_opp_days, stale_lead_days=stale_lead_days, lead_sla_hours=lead_sla_hours, required_fields=required_fields))


@mcp.tool()
def compare_periods(user: str, days: int = 30, stale_opp_days: int | None = None, stale_lead_days: int | None = None, lead_sla_hours: float | None = None, required_fields: str | None = None) -> dict:
    """This period vs the previous period of equal length for each metric, marked improved/worsened/flat.
    Pass the sales practices document's own definitions when it states them: stale_opp_days (no activity for N days = stale), stale_lead_days, lead_sla_hours (contact new leads within N hours), required_fields (comma-separated Opportunity API names). Omitted = config defaults; the output's `definitions` shows what was used."""
    return coach.compare_periods(user, days, dict(stale_opp_days=stale_opp_days, stale_lead_days=stale_lead_days, lead_sla_hours=lead_sla_hours, required_fields=required_fields))


@mcp.tool()
def get_user_activity_log(user: str, days: int = 7, limit: int = 200) -> dict:
    """What one user did in Salesforce and how: a timeline (newest first, in the user's time zone) of
    logins (web/mobile/API), calls/emails/meetings logged, records created or edited, and field changes
    they made (stage, amount, close date, lead status), plus patterns: active days, typical start/end time,
    busiest hours, weekdays, actions, objects worked in. Use it for questions like 'what did X do this week'
    or 'how does X use Salesforce'. days max 90, limit max 1000 timeline entries."""
    return coach.get_user_activity_log(user, days, limit)


@mcp.tool()
def save_report(filename: str, content: str, overwrite: bool = False) -> dict:
    """Save a markdown report to the configured reports folder. Only call when the user explicitly asks to save."""
    return _save_report(load_config(), filename, content, overwrite)


@mcp.prompt()
def sales_usage_review(days: int = 30, rep: str = "", team: str = "") -> str:
    """How to write the per-rep verdicts, coaching actions and team overview."""
    return prompts.render(days=days, rep=rep, team=team)


def main() -> None:
    load_env()
    setup_logging()
    log.info("sales-usage-coach starting (read-only)")
    for path in seed_config_dir():
        log.info("Created default %s (edit it to change scope and targets)", path)
    mcp.run()


if __name__ == "__main__":
    main()
