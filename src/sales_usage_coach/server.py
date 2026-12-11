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
        "document if one is configured (read it with get_sales_practices first), otherwise against the "
        "playbook default targets; enabled custom rules apply either way. State the basis of every verdict. Custom rules (rules.yaml) check record-level "
        "practices such as 'every Order has a dispatch plan': see list_rules and check_custom_rules. "
        "discover_business_process and suggest_rules propose rules; approve_rules writes only the rules the "
        "user explicitly approves. Use the sales_usage_review prompt for the write-up format."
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
    """Text of the team's optional sales practices document (PDF, Word .docx, .txt or .md chosen in the
    extension settings): how a sales user is expected to use Salesforce. Use next_offset to read further.
    Returns configured=false ("No practices document configured") if none is set: then judge against the
    playbook default targets and custom rules."""
    return get_practices(load_config(), offset, max_chars)


@mcp.tool()
def evaluate_rep(user: str, days: int = 30, stale_opp_days: int | None = None, stale_lead_days: int | None = None, lead_sla_hours: float | None = None, required_fields: str | None = None) -> dict:
    """Every metric for one rep (including enabled custom rules) plus their role and `standard`: the sources verdicts are based on (practices document, or playbook default targets as a meets/below/above scorecard when no document is set, plus custom rules).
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
def check_custom_rules(user: str = "", days: int = 30, rule_id: str = "") -> dict:
    """Run the enabled custom rules from rules.yaml (or one rule by rule_id) for one rep (user) or the
    whole team (user empty). Per rule: records in the period, passed, failed, pending (timing not yet due),
    % compliance, target_pct and verdict (met / not met / no records), plus up to 20 failed record IDs.
    Team results add a by_user breakdown. Use it for questions like 'did X add a dispatch plan when
    booking orders this month?' once a matching rule exists (see list_rules)."""
    return coach.check_custom_rules(user, days, rule_id)


@mcp.tool()
def list_rules() -> dict:
    """Every custom rule in rules.yaml with id, name, enabled, source (manual / discovered / pdf), object,
    check, target and whether it validates against the org (with the reason if not)."""
    return coach.list_rules()


@mcp.tool()
def discover_business_process(objects: list[str] | None = None) -> dict:
    """Read-only scan of how the org is set up (no record data): sales objects (default Lead, Opportunity,
    Account, Order) and their custom child objects, lookup/master-detail relationships, required fields,
    Status/Stage picklist values, active Flows (trigger object and condition, objects/fields they create or
    update) and active validation rules (error message, formula summary). Pass objects=[API names] to focus."""
    return coach.discover_business_process(objects)


@mcp.tool()
def suggest_rules(objects: list[str] | None = None) -> dict:
    """Turn discover_business_process findings into proposed custom rules (e.g. 'Flow Book Order creates
    Dispatch_Plan__c, so every Order should have one within 1 day'), each with an explanation and the
    flow/validation rule it came from. Nothing is enabled or saved: show them to the user and ask which to approve."""
    return coach.suggest_rules(objects)


@mcp.tool()
def approve_rules(rule_ids: list[str], overrides: dict | None = None) -> dict:
    """Write rules the user has EXPLICITLY approved in this conversation to the local rules.yaml and enable
    them. Never call this on your own initiative or for ids the user did not name. rule_ids: ids from
    suggest_rules, or of disabled rules already in rules.yaml (enables them). overrides: optional
    {rule_id: {field: value}} to change name, description, target_pct, owner_field, date_field, filter,
    within_days / within_hours, enabled; an id with a full rule (object + check, source: pdf) adds a new rule
    the user approved from the sales practices document. Every rule is validated against the org first.
    Writes only the local rules.yaml in the 'Custom rules folder' (default Documents\\Sales Usage Coach); never writes to Salesforce."""
    return coach.approve_rules(rule_ids, overrides)


@mcp.tool()
def daily_digest(day: str = "yesterday", user: str = "") -> dict:
    """One day at a glance (UTC day: 'yesterday', 'today' or YYYY-MM-DD within 90 days): per rep whether they
    logged in, calls/emails/meetings, new and contacted leads, overdue tasks and pipeline flags now, and
    custom-rule failures with record IDs. user empty = whole team."""
    return coach.daily_digest(day, user)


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
