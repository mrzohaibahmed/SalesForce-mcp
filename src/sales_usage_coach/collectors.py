"""Batch metric collectors. Each takes a list of user ids and returns {user_id: metrics}.

Only aggregate numbers leave this module: no subjects, descriptions, names, emails or phone
numbers are queried. All SOQL is SELECT-only and goes through ReadOnlySalesforce.
"""
from __future__ import annotations

import csv
import io
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import timedelta

from .periods import Window, iso_week, parse_date, parse_dt, pct, rnd, soql_dt
from .settings import ConfigError
from .sf import ReadOnlySalesforce, SalesforceAccessError, check_field, chunks, id_list, soql_list

OPP, ACCOUNT, LEAD = "006", "001", "00Q"


def _agg(sf: ReadOnlySalesforce, soql: str, key: str = "OwnerId") -> dict[str, int]:
    return {r[key]: int(r.get("c") or 0) for r in sf.query(soql)}


def _group(rows, key="OwnerId"):
    out = defaultdict(list)
    for r in rows:
        out[r.get(key)].append(r)
    return out


def _owner(row) -> str | None:
    return (row.get("Opportunity") or {}).get("OwnerId")


def _median(values):
    return rnd(statistics.median(values)) if values else None


def _mean(values):
    return rnd(statistics.fmean(values)) if values else None


# ======================================================================= adoption

MOBILE_HINTS = ("ios", "android", "mobile", "iphone", "ipad")


def _channel(row) -> str:
    app = (row.get("Application") or "").lower()
    platform = (row.get("Platform") or "").lower()
    login_type = (row.get("LoginType") or "").lower()
    if any(h in app or h in platform for h in MOBILE_HINTS):
        return "mobile"
    if app == "browser" or login_type == "application":
        return "web"
    return "other"


def collect_logins(sf: ReadOnlySalesforce, ids: list[str], w: Window) -> dict[str, dict]:
    rows = sf.query(
        "SELECT UserId, LoginTime, Status, LoginType, Application, Platform FROM LoginHistory "
        f"WHERE UserId IN {id_list(ids)} AND LoginTime >= {w.s} AND LoginTime < {w.e}"
    )
    by_user = _group(rows, "UserId")
    out = {}
    for uid in ids:
        days, channels, types, failed = set(), Counter(), Counter(), 0
        for r in by_user.get(uid, []):
            if (r.get("Status") or "") != "Success":
                failed += 1
                continue
            days.add(parse_dt(r["LoginTime"]).date())
            channels[_channel(r)] += 1
            types[r.get("LoginType") or "Unknown"] += 1
        ok = sum(channels.values())
        out[uid] = {
            "login_days": len(days),
            "login_days_per_week": rnd(len(days) / w.weeks),
            "successful_logins": ok,
            "failed_logins": failed,
            "web_logins": channels["web"],
            "mobile_logins": channels["mobile"],
            "api_or_other_logins": channels["other"],
            "mobile_pct": pct(channels["mobile"], ok),
            "login_types": dict(types.most_common(4)),
        }
    return out


EM_TYPES = {"Report": "reports_viewed", "ReportExport": "report_exports", "Dashboard": "dashboards_viewed"}


def collect_event_monitoring(sf, ids, w: Window, cfg: dict, cache: dict) -> dict[str, dict]:
    em = cfg.get("event_monitoring") or {}

    def unavailable(reason):
        return {uid: {"available": False, "reason": reason} for uid in ids}

    if not em.get("enabled", True):
        return unavailable("Event Monitoring disabled in config.yaml")
    base = (
        "SELECT Id, EventType, LogDate FROM EventLogFile WHERE EventType IN ('Report','ReportExport','Dashboard') "
        f"AND LogDate >= {w.s} AND LogDate < {w.e}"
    )
    try:
        try:
            files = sf.query(base + " AND Interval = 'Daily' ORDER BY LogDate DESC")
        except SalesforceAccessError as exc:
            if exc.code != "INVALID_FIELD":
                raise
            files = sf.query(base + " ORDER BY LogDate DESC")
    except SalesforceAccessError as exc:
        return unavailable(f"not available: EventLogFile cannot be queried ({exc.code or 'error'}).")
    if not files:
        return unavailable(
            "not available: no Report/Dashboard event log files for this period "
            "(these event types need an Event Monitoring licence; free orgs only keep 1 day of Login events)."
        )
    max_files = int(em.get("max_files", 120))
    partial = len(files) > max_files
    files = files[:max_files]
    id15 = {uid[:15]: uid for uid in ids}
    counts = {uid: Counter() for uid in ids}
    try:
        for f in files:
            metric = EM_TYPES.get(f["EventType"])
            if f["Id"] not in cache:
                cache[f["Id"]] = sf.download_event_log(f["Id"])
            for row in csv.DictReader(io.StringIO(cache[f["Id"]])):
                uid = id15.get((row.get("USER_ID_DERIVED") or row.get("USER_ID") or "")[:15])
                if uid and metric:
                    counts[uid][metric] += 1
    except SalesforceAccessError as exc:
        return unavailable(f"not available: {exc}")
    out = {}
    for uid in ids:
        c = counts[uid]
        out[uid] = {
            "available": True,
            "reports_viewed": c["reports_viewed"],
            "report_exports": c["report_exports"],
            "dashboards_viewed": c["dashboards_viewed"],
            "reports_viewed_per_week": rnd(c["reports_viewed"] / w.weeks),
            "dashboards_viewed_per_week": rnd(c["dashboards_viewed"] / w.weeks),
            "partial": partial,
        }
    return out


# ======================================================================= activity

def classify_task(t: dict) -> str:
    sub = (t.get("TaskSubtype") or "").lower()
    typ = (t.get("Type") or "").lower()
    if sub == "call" or "call" in typ:
        return "calls"
    if sub in ("email", "listemail") or "email" in typ:
        return "emails"
    if "meeting" in typ:
        return "meetings"
    return "other"


def classify_event(e: dict) -> str:
    typ = (e.get("Type") or "").lower()
    if "call" in typ:
        return "calls"
    if "email" in typ:
        return "emails"
    return "meetings"


def _links(row) -> set[str]:
    what = str(row.get("WhatId") or "")
    who = str(row.get("WhoId") or "")
    links = set()
    if what.startswith(OPP):
        links.add("opportunity")
    if what.startswith(ACCOUNT) or row.get("AccountId"):
        links.add("account")
    if who.startswith(LEAD):
        links.add("lead")
    return links


def _week_keys(w: Window) -> list[str]:
    keys, d = [], w.start
    while d < w.end:
        k = iso_week(d)
        if k not in keys:
            keys.append(k)
        d += timedelta(days=1)
    return keys


def collect_activity(sf, ids, w: Window) -> dict[str, dict]:
    ids_soql = id_list(ids)
    tasks = sf.query(
        "SELECT OwnerId, Type, TaskSubtype, IsClosed, ActivityDate, CreatedDate, WhatId, WhoId, AccountId "
        f"FROM Task WHERE OwnerId IN {ids_soql} AND CreatedDate >= {w.s} AND CreatedDate < {w.e}"
    )
    events = sf.query(
        "SELECT OwnerId, Type, StartDateTime, WhatId, WhoId, AccountId "
        f"FROM Event WHERE OwnerId IN {ids_soql} AND StartDateTime >= {w.s} AND StartDateTime < {w.e}"
    )
    overdue_now = _agg(
        sf,
        f"SELECT OwnerId, COUNT(Id) c FROM Task WHERE OwnerId IN {ids_soql} AND IsClosed = false "
        f"AND ActivityDate < {w.today.isoformat()} GROUP BY OwnerId",
    )
    tasks_by, events_by = _group(tasks), _group(events)
    weeks = _week_keys(w)
    out = {}
    for uid in ids:
        totals = Counter()
        weekly = {k: Counter() for k in weeks}
        linked = Counter()
        touched_accounts = set()
        t_completed = t_open = t_overdue = 0
        items = [(t, classify_task(t), parse_dt(t["CreatedDate"])) for t in tasks_by.get(uid, [])]
        items += [(e, classify_event(e), parse_dt(e["StartDateTime"])) for e in events_by.get(uid, [])]
        for row, kind, when in items:
            totals[kind] += 1
            wk = iso_week(when)
            if wk in weekly:
                weekly[wk][kind] += 1
            links = _links(row)
            for link in links:
                linked[link] += 1
            if links:
                linked["any"] += 1
            acct = row.get("AccountId") or (row.get("WhatId") if str(row.get("WhatId") or "").startswith(ACCOUNT) else None)
            if acct:
                touched_accounts.add(acct)
        for t in tasks_by.get(uid, []):
            due = parse_date(t.get("ActivityDate"))
            if t.get("IsClosed"):
                t_completed += 1
            elif due and due < w.today:
                t_overdue += 1
            else:
                t_open += 1
        total = sum(totals.values())
        out[uid] = {
            "totals": {k: totals[k] for k in ("calls", "emails", "meetings", "other")} | {"all": total},
            "per_week": {k: rnd(totals[k] / w.weeks) for k in ("calls", "emails", "meetings")}
            | {"all": rnd(total / w.weeks)},
            "weekly": [{"week": k, **{m: weekly[k][m] for m in ("calls", "emails", "meetings")}} for k in weeks],
            "tasks_created_in_period": {"completed": t_completed, "open": t_open, "overdue": t_overdue},
            "overdue_tasks_now": overdue_now.get(uid, 0),
            "linked": {k: linked[k] for k in ("opportunity", "account", "lead")},
            "linked_pct": pct(linked["any"], total),
            "_touched_accounts": touched_accounts,
        }
    return out


def collect_account_coverage(sf, ids, activity: dict[str, dict]) -> dict[str, dict]:
    owned = _agg(sf, f"SELECT OwnerId, COUNT(Id) c FROM Account WHERE OwnerId IN {id_list(ids)} GROUP BY OwnerId")
    touched_all = set().union(*(activity[u]["_touched_accounts"] for u in ids)) if ids else set()
    owner_of = {}
    for chunk in chunks(sorted(touched_all), 200):
        for r in sf.query(f"SELECT Id, OwnerId FROM Account WHERE Id IN {id_list(chunk)}"):
            owner_of[r["Id"]] = r["OwnerId"]
    out = {}
    for uid in ids:
        covered = sum(1 for a in activity[uid]["_touched_accounts"] if owner_of.get(a) == uid)
        out[uid] = {
            "owned_accounts": owned.get(uid, 0),
            "owned_accounts_with_activity": covered,
            "coverage_pct": pct(covered, owned.get(uid, 0)),
        }
    return out


# ======================================================================= leads

def collect_leads(sf, ids, w: Window, cfg: dict) -> dict[str, dict]:
    lcfg = cfg.get("leads") or {}
    sources = [s for s in lcfg.get("lead_sources") or [] if s]
    closed = [s for s in lcfg.get("closed_statuses") or [] if s]
    sla_hours = float(cfg.get("lead_sla_hours", 24))
    stale_days = int(cfg.get("stale_lead_days", 30))
    src = f" AND LeadSource IN {soql_list(sources)}" if sources else ""
    ids_soql = id_list(ids)

    cohort = sf.query(
        "SELECT Id, OwnerId, CreatedDate, IsConverted, ConvertedContactId FROM Lead "
        f"WHERE OwnerId IN {ids_soql} AND CreatedDate >= {w.s} AND CreatedDate < {w.e}{src}"
    )
    who_to_lead, created = {}, {}
    for lead in cohort:
        created[lead["Id"]] = parse_dt(lead["CreatedDate"])
        who_to_lead[lead["Id"]] = lead["Id"]
        if lead.get("ConvertedContactId"):  # activities move to the contact on conversion
            who_to_lead[lead["ConvertedContactId"]] = lead["Id"]

    first_touch: dict[str, object] = {}

    def touch(who, when):
        lead_id = who_to_lead.get(who)
        if lead_id and when and when >= created[lead_id]:
            if lead_id not in first_touch or when < first_touch[lead_id]:
                first_touch[lead_id] = when

    for chunk in chunks(sorted(who_to_lead), 200):
        for t in sf.query(
            f"SELECT WhoId, CreatedDate, CompletedDateTime FROM Task WHERE WhoId IN {id_list(chunk)} AND IsClosed = true"
        ):
            touch(t["WhoId"], parse_dt(t.get("CompletedDateTime") or t.get("CreatedDate")))
        for e in sf.query(
            f"SELECT WhoId, StartDateTime FROM Event WHERE WhoId IN {id_list(chunk)} "
            f"AND StartDateTime <= {soql_dt(w.now)}"
        ):
            touch(e["WhoId"], parse_dt(e["StartDateTime"]))

    status_clause = f" AND Status NOT IN {soql_list(closed)}" if closed else ""
    open_base = f"SELECT OwnerId, COUNT(Id) c FROM Lead WHERE OwnerId IN {ids_soql} AND IsConverted = false{status_clause}{src}"
    open_now = _agg(sf, open_base + " GROUP BY OwnerId")
    stale_now = _agg(sf, open_base + f" AND CreatedDate < {soql_dt(w.now - timedelta(days=stale_days))} GROUP BY OwnerId")
    converted_period = _agg(
        sf,
        f"SELECT OwnerId, COUNT(Id) c FROM Lead WHERE OwnerId IN {ids_soql} AND IsConverted = true "
        f"AND ConvertedDate >= {w.sd} AND ConvertedDate < {w.ed}{src} GROUP BY OwnerId",
    )

    by_owner = _group(cohort)
    out = {}
    for uid in ids:
        leads = by_owner.get(uid, [])
        hours, never, pending, within_sla = [], 0, 0, 0
        for lead in leads:
            lid = lead["Id"]
            if lid in first_touch:
                h = (first_touch[lid] - created[lid]).total_seconds() / 3600
                hours.append(h)
                within_sla += h <= sla_hours
            elif (w.now - created[lid]).total_seconds() / 3600 < sla_hours:
                pending += 1  # too new to count as "never contacted"
            else:
                never += 1
        n = len(leads)
        judged = n - pending
        converted = sum(1 for lead in leads if lead.get("IsConverted"))
        out[uid] = {
            "leads_created": n,
            "contacted": len(hours),
            "never_contacted": never,
            "never_contacted_pct": pct(never, judged),
            "pending_within_sla": pending,
            "speed_to_lead_median_hours": _median(hours),
            "speed_to_lead_avg_hours": _mean(hours),
            "within_sla_pct": pct(within_sla, judged),
            "sla_hours": sla_hours,
            "converted_from_cohort": converted,
            "conversion_pct": pct(converted, n),
            "converted_in_period": converted_period.get(uid, 0),
            "open_leads_now": open_now.get(uid, 0),
            "stale_open_leads_now": stale_now.get(uid, 0),
            "stale_after_days": stale_days,
        }
    return out


# ======================================================================= pipeline

def required_fields(sf, cfg: dict) -> tuple[list[str], list[str]]:
    wanted = [check_field(f) for f in (cfg.get("opportunity") or {}).get("required_fields") or []]
    available = sf.field_names("Opportunity")
    ok = [f for f in wanted if f in available]
    warnings = [
        f"Opportunity.{f} in config.yaml required_fields does not exist or is not visible; skipped."
        for f in wanted
        if f not in available
    ]
    return ok, warnings


def collect_pipeline(sf, ids, w: Window, cfg: dict) -> dict[str, dict]:
    stale_days = int(cfg.get("stale_opp_days", 14))
    req, warnings = required_fields(sf, cfg)
    fields = sorted({"Id", "OwnerId", "StageName", "CloseDate", "CreatedDate", "LastActivityDate", "Amount"} | set(req))
    rows = sf.query(
        f"SELECT {', '.join(fields)}, (SELECT Id FROM OpportunityContactRoles LIMIT 1) "
        f"FROM Opportunity WHERE OwnerId IN {id_list(ids)} AND IsClosed = false"
    )
    stale_before = w.today - timedelta(days=stale_days)
    by_owner = _group(rows)
    out = {}
    for uid in ids:
        opps = by_owner.get(uid, [])
        missing = Counter()
        missing_any = past_close = stale = no_roles = 0
        amount = 0.0
        for o in opps:
            gaps = [f for f in req if o.get(f) in (None, "")]
            for f in gaps:
                missing[f] += 1
            missing_any += bool(gaps)
            close = parse_date(o.get("CloseDate"))
            past_close += bool(close and close < w.today)
            last = parse_date(o.get("LastActivityDate"))
            if last is None:
                stale += parse_date(o.get("CreatedDate")) < stale_before
            else:
                stale += last < stale_before
            roles = o.get("OpportunityContactRoles") or {}
            no_roles += not (roles.get("totalSize") or roles.get("records"))
            amount += float(o.get("Amount") or 0)
        n = len(opps)
        out[uid] = {
            "open_opps": n,
            "open_pipeline_amount": round(amount, 2),
            "past_close_date": past_close,
            "stale_opps": stale,
            "stale_after_days": stale_days,
            "missing_required": {f: missing[f] for f in req},
            "opps_missing_any_required": missing_any,
            "missing_required_pct": pct(missing_any, n),
            "without_contact_roles": no_roles,
            "without_contact_roles_pct": pct(no_roles, n),
            "config_warnings": warnings,
        }
    return out


def collect_team_coverage(sf, managers: dict[str, list[str]], w: Window, cfg: dict) -> dict[str, dict]:
    """For each manager: share of direct reports' open opps with activity in the last stale_opp_days."""
    reports = sorted({r for rs in managers.values() for r in rs})
    if not reports:
        return {m: {"direct_reports": 0, "team_coverage_pct": None} for m in managers}
    stale_days = int(cfg.get("stale_opp_days", 14))
    base = f"SELECT OwnerId, COUNT(Id) c FROM Opportunity WHERE OwnerId IN {id_list(reports)} AND IsClosed = false"
    open_ = _agg(sf, base + " GROUP BY OwnerId")
    active = _agg(sf, base + f" AND LastActivityDate >= {(w.today - timedelta(days=stale_days)).isoformat()} GROUP BY OwnerId")
    out = {}
    for mgr, rs in managers.items():
        total = sum(open_.get(r, 0) for r in rs)
        worked = sum(active.get(r, 0) for r in rs)
        out[mgr] = {
            "direct_reports": len(rs),
            "team_open_opps": total,
            "team_opps_with_recent_activity": worked,
            "team_coverage_pct": pct(worked, total),
            "recent_means_days": stale_days,
        }
    return out


# ======================================================================= stages

@dataclass
class StageInfo:
    open_stages: list[str]
    index: dict[str, int] = field(default_factory=dict)  # name/label -> position among open stages
    source: str = "org"


def load_stage_info(sf, cfg: dict) -> StageInfo:
    override = (cfg.get("opportunity") or {}).get("stage_order") or []
    if override:
        return StageInfo(list(override), {s: i for i, s in enumerate(override)}, "config.yaml")
    try:
        rows = sf.query(
            "SELECT ApiName, MasterLabel, SortOrder, IsClosed FROM OpportunityStage WHERE IsActive = true ORDER BY SortOrder"
        )
    except SalesforceAccessError as exc:
        if exc.code != "INVALID_FIELD":
            raise
        rows = sf.query("SELECT MasterLabel, SortOrder, IsClosed FROM OpportunityStage WHERE IsActive = true ORDER BY SortOrder")
    open_rows = [r for r in rows if not r.get("IsClosed")]
    info = StageInfo([r.get("ApiName") or r["MasterLabel"] for r in open_rows])
    for i, r in enumerate(open_rows):
        for key in (r.get("ApiName"), r.get("MasterLabel")):
            if key:
                info.index[key] = i
    return info


def fetch_opp_history(sf, ids, w: Window, cache: dict) -> list[dict]:
    """OpportunityHistory rows for opps owned by ids that were open at some point in/after the window."""
    key = ("opp_history", tuple(ids), w.start, w.end)
    if key not in cache:
        cache[key] = sf.query(
            "SELECT OpportunityId, StageName, Amount, CloseDate, ForecastCategory, CreatedDate, Opportunity.OwnerId "
            f"FROM OpportunityHistory WHERE Opportunity.OwnerId IN {id_list(ids)} "
            f"AND (Opportunity.IsClosed = false OR Opportunity.CloseDate >= {w.sd}) "
            f"AND CreatedDate < {w.e} ORDER BY OpportunityId, CreatedDate"
        )
    return cache[key]


def _field_history_changes(sf, ids, w: Window) -> dict[str, list[dict]] | None:
    """CloseDate/Amount changes from OpportunityFieldHistory, or None if not tracked/visible."""
    try:
        rows = sf.query(
            "SELECT OpportunityId, Field, OldValue, NewValue, CreatedDate, Opportunity.OwnerId FROM OpportunityFieldHistory "
            f"WHERE Opportunity.OwnerId IN {id_list(ids)} AND Field IN ('CloseDate','Amount') "
            f"AND CreatedDate >= {w.s} AND CreatedDate < {w.e}"
        )
    except SalesforceAccessError:
        return None
    if not rows:
        return None
    out = defaultdict(list)
    for r in rows:
        out[_owner(r)].append(r)
    return out


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def collect_stages(sf, ids, w: Window, cfg: dict, stages: StageInfo, cache: dict) -> dict[str, dict]:
    history = fetch_opp_history(sf, ids, w, cache)
    per_owner_opp = defaultdict(lambda: defaultdict(list))
    for r in history:
        per_owner_opp[_owner(r)][r["OpportunityId"]].append(r)
    field_hist = _field_history_changes(sf, ids, w)
    out = {}
    for uid in ids:
        durations = defaultdict(list)
        transitions = skipped_transitions = stages_skipped = backward = 0
        pushes = push_days = amount_changes = amount_decreases = 0
        opps_pushed = set()
        opps = per_owner_opp.get(uid, {})
        for opp_id, rows in opps.items():
            rows.sort(key=lambda r: r["CreatedDate"])
            cur, entered = rows[0]["StageName"], parse_dt(rows[0]["CreatedDate"])
            prev = rows[0]
            for r in rows[1:]:
                t = parse_dt(r["CreatedDate"])
                if r["StageName"] != cur:
                    if w.contains(t):
                        durations[cur].append((t - entered).total_seconds() / 86400)
                        transitions += 1
                        a, b = stages.index.get(cur), stages.index.get(r["StageName"])
                        if a is not None and b is not None:
                            if b - a > 1:
                                skipped_transitions += 1
                                stages_skipped += b - a - 1
                            elif b < a:
                                backward += 1
                    cur, entered = r["StageName"], t
                if field_hist is None and w.contains(t):
                    old_c, new_c = parse_date(prev.get("CloseDate")), parse_date(r.get("CloseDate"))
                    if old_c and new_c and new_c > old_c:
                        pushes += 1
                        push_days += (new_c - old_c).days
                        opps_pushed.add(opp_id)
                    old_a, new_a = _num(prev.get("Amount")), _num(r.get("Amount"))
                    if old_a != new_a:
                        amount_changes += 1
                        amount_decreases += bool(old_a is not None and new_a is not None and new_a < old_a)
                prev = r
        if field_hist is not None:
            for r in field_hist.get(uid, []):
                if r["Field"] == "CloseDate":
                    old_c, new_c = parse_date(r.get("OldValue")), parse_date(r.get("NewValue"))
                    if old_c and new_c and new_c > old_c:
                        pushes += 1
                        push_days += (new_c - old_c).days
                        opps_pushed.add(r["OpportunityId"])
                elif r["Field"] == "Amount":
                    old_a, new_a = _num(r.get("OldValue")), _num(r.get("NewValue"))
                    amount_changes += 1
                    amount_decreases += bool(old_a is not None and new_a is not None and new_a < old_a)
        n = len(opps)
        ordered = [s for s in stages.open_stages if s in durations] + sorted(s for s in durations if s not in stages.index)
        out[uid] = {
            "opps_considered": n,
            "avg_days_in_stage": {s: {"avg_days": _mean(durations[s]), "exits": len(durations[s])} for s in ordered},
            "stage_changes": transitions,
            "skipped_stage_transitions": skipped_transitions,
            "stages_skipped": stages_skipped,
            "backward_moves": backward,
            "close_date_pushes": pushes,
            "opps_with_pushed_close_date": len(opps_pushed),
            "avg_push_days": rnd(push_days / pushes) if pushes else None,
            "close_date_pushes_per_opp": rnd(pushes / n, 2) if n else None,
            "amount_changes": amount_changes,
            "amount_decreases": amount_decreases,
            "change_source": "OpportunityFieldHistory" if field_hist is not None else "OpportunityHistory",
            "stage_order_source": stages.source,
        }
    return out


# ======================================================================= outcomes

def _category(opp_type, cfg) -> str:
    ocfg = cfg.get("opportunity") or {}
    if opp_type and opp_type in (ocfg.get("renewal_types") or []):
        return "renewal"
    if opp_type and opp_type in (ocfg.get("upsell_types") or []):
        return "upsell"
    return "new_business"


def type_warnings(sf, cfg) -> list[str]:
    ocfg = cfg.get("opportunity") or {}
    configured = list(ocfg.get("renewal_types") or []) + list(ocfg.get("upsell_types") or [])
    if not configured:
        return ["No renewal_types/upsell_types configured; all opportunities count as new business."]
    try:
        values = set(sf.picklist_values("Opportunity", "Type"))
    except SalesforceAccessError:
        return []
    return [f"Opportunity.Type value '{v}' in config.yaml is not in your org's picklist." for v in configured if v not in values]


def collect_outcomes(sf, ids, w: Window, cfg: dict, cache: dict) -> dict[str, dict]:
    ids_soql = id_list(ids)
    closed = sf.query(
        "SELECT Id, OwnerId, IsWon, Amount, CreatedDate, CloseDate, Type FROM Opportunity "
        f"WHERE OwnerId IN {ids_soql} AND IsClosed = true AND CloseDate >= {w.sd} AND CloseDate < {w.ed}"
    )
    open_by_type = sf.query(
        f"SELECT OwnerId, Type, COUNT(Id) c FROM Opportunity WHERE OwnerId IN {ids_soql} AND IsClosed = false GROUP BY OwnerId, Type"
    )
    created_by_type = sf.query(
        f"SELECT OwnerId, Type, COUNT(Id) c FROM Opportunity WHERE OwnerId IN {ids_soql} "
        f"AND CreatedDate >= {w.s} AND CreatedDate < {w.e} GROUP BY OwnerId, Type"
    )
    # Forecast accuracy: opps in Commit at period start with close date inside the period.
    latest_before_start: dict[str, dict] = {}
    for r in fetch_opp_history(sf, ids, w, cache):
        if parse_dt(r["CreatedDate"]) < w.start:
            latest_before_start[r["OpportunityId"]] = r  # rows are ordered by CreatedDate
    committed = defaultdict(set)
    for opp_id, r in latest_before_start.items():
        close = parse_date(r.get("CloseDate"))
        if (r.get("ForecastCategory") in ("Forecast", "Commit")) and close and w.start.date() <= close < w.end.date():
            committed[_owner(r)].add(opp_id)
    warnings = type_warnings(sf, cfg)

    def by_cat(rows):
        res = defaultdict(lambda: Counter())
        for r in rows:
            res[r["OwnerId"]][_category(r.get("Type"), cfg)] += int(r.get("c") or 0)
        return res

    open_cat, created_cat = by_cat(open_by_type), by_cat(created_by_type)
    by_owner = _group(closed)
    out = {}
    for uid in ids:
        rows = by_owner.get(uid, [])
        won = [r for r in rows if r.get("IsWon")]
        lost = [r for r in rows if not r.get("IsWon")]
        won_amounts = [float(r["Amount"]) for r in won if r.get("Amount") is not None]
        cycles = [
            (parse_date(r["CloseDate"]) - parse_date(r["CreatedDate"])).days for r in won if r.get("CloseDate")
        ]
        cats = {}
        for cat in ("new_business", "renewal", "upsell"):
            cw = [r for r in won if _category(r.get("Type"), cfg) == cat]
            cl = [r for r in lost if _category(r.get("Type"), cfg) == cat]
            cats[cat] = {
                "won": len(cw),
                "lost": len(cl),
                "won_amount": round(sum(float(r.get("Amount") or 0) for r in cw), 2),
                "open_now": open_cat[uid][cat],
                "created_in_period": created_cat[uid][cat],
            }
        won_ids = {r["Id"] for r in won}
        commits = committed.get(uid, set())
        commit_won = len(commits & won_ids)
        out[uid] = {
            "won": len(won),
            "lost": len(lost),
            "win_rate_pct": pct(len(won), len(rows)),
            "won_amount": round(sum(won_amounts), 2),
            "win_rate_by_amount_pct": pct(
                sum(won_amounts), sum(float(r.get("Amount") or 0) for r in rows)
            ),
            "avg_deal_size": rnd(statistics.fmean(won_amounts), 2) if won_amounts else None,
            "avg_sales_cycle_days": _mean(cycles),
            "by_category": cats,
            "renewal_upsell_open": cats["renewal"]["open_now"] + cats["upsell"]["open_now"],
            "committed_at_period_start": len(commits),
            "committed_won": commit_won,
            "forecast_accuracy_pct": pct(commit_won, len(commits)),
            "config_warnings": warnings,
        }
    return out
