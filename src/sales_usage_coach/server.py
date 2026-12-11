"""sales-usage-coach MCP server (stdio). Read-only view of how the sales team uses Salesforce."""
from __future__ import annotations

import logging

from mcp.server.fastmcp import FastMCP

from . import prompts
from .reports import save_report as _save_report
from .service import Coach
from .settings import load_config, load_env, seed_config_dir, setup_logging

log = logging.getLogger("sales_usage_coach")

mcp = FastMCP(
    "sales-usage-coach",
    instructions=(
        "Read-only review of how sales reps use Salesforce versus their role playbook. "
        "Tools return aggregated metrics only. 'user' accepts a Salesforce user id, username, "
        "or a masked label such as 'Rep 03'. Start with team_summary or list_sales_users; use the "
        "sales_usage_review prompt for the write-up format."
    ),
)
coach = Coach()



@mcp.tool()
def list_sales_users() -> dict:
    """Active users in the configured sales scope with Profile, Role, Manager, LastLoginDate and mapped playbook role."""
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
def get_lead_handling(user: str, days: int = 30) -> dict:
    """Leads created in the period: speed to lead, never contacted, conversion; plus open and stale leads now."""
    return coach.get_lead_handling(user, days)


@mcp.tool()
def get_pipeline_hygiene(user: str, days: int = 30) -> dict:
    """Open opportunities now: past close date, no activity in N days, missing required fields, no contact roles."""
    return coach.get_pipeline_hygiene(user, days)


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
def evaluate_rep(user: str, days: int = 30) -> dict:
    """One snapshot of every metric for a rep, plus their playbook and a scorecard marking each target meets/below/above."""
    return coach.evaluate_rep(user, days)


@mcp.tool()
def team_summary(days: int = 30) -> dict:
    """One compact row per rep (key metrics, gap count, gap metrics), sorted by most gaps, plus the most common team gaps."""
    return coach.team_summary(days)


@mcp.tool()
def compare_periods(user: str, days: int = 30) -> dict:
    """This period vs the previous period of equal length for each metric, marked improved/worsened/flat."""
    return coach.compare_periods(user, days)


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
