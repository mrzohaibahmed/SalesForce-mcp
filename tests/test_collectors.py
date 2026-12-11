from datetime import timedelta

from conftest import NOW, U1, U2

from sales_usage_coach import collectors as c
from sales_usage_coach.periods import Window, soql_dt
from sales_usage_coach.sf import SalesforceAccessError

W = Window.last_days(28, NOW)  # 4 weeks


def ts(days_ago=0, hours=0):
    return soql_dt(NOW - timedelta(days=days_ago, hours=hours)).replace("Z", ".000+0000")


def d(days_ago):
    return (NOW - timedelta(days=days_ago)).date().isoformat()


# ------------------------------------------------------------------ adoption

def test_logins_counts_days_failures_and_channels(fake_sf):
    fake_sf.route("FROM LoginHistory", [
        {"UserId": U1, "LoginTime": ts(1), "Status": "Success", "LoginType": "Application", "Application": "Browser", "Platform": "Windows"},
        {"UserId": U1, "LoginTime": ts(1, 2), "Status": "Success", "LoginType": "Remote Access 2.0", "Application": "Salesforce for iOS", "Platform": "iOS"},
        {"UserId": U1, "LoginTime": ts(3), "Status": "Success", "LoginType": "Application", "Application": "Browser", "Platform": "Mac"},
        {"UserId": U1, "LoginTime": ts(3), "Status": "Invalid Password", "LoginType": "Application", "Application": "Browser"},
    ])
    out = c.collect_logins(fake_sf, [U1, U2], W)
    assert out[U1]["login_days"] == 2
    assert out[U1]["login_days_per_week"] == 0.5
    assert out[U1]["failed_logins"] == 1
    assert out[U1]["web_logins"] == 2 and out[U1]["mobile_logins"] == 1
    assert out[U2]["login_days"] == 0 and out[U2]["mobile_pct"] is None


def test_event_monitoring_not_available_when_object_missing(fake_sf, cfg):
    fake_sf.route("FROM EventLogFile", SalesforceAccessError("nope", "INVALID_TYPE"))
    out = c.collect_event_monitoring(fake_sf, [U1], W, cfg, {})
    assert out[U1]["available"] is False
    assert "not available" in out[U1]["reason"]


def test_event_monitoring_not_available_when_no_files(fake_sf, cfg):
    out = c.collect_event_monitoring(fake_sf, [U1], W, cfg, {})
    assert out[U1]["available"] is False


def test_event_monitoring_counts_rows_per_user(fake_sf, cfg):
    fake_sf.route("FROM EventLogFile", [
        {"Id": "0AT000000000001AAA", "EventType": "Report", "LogDate": ts(1)},
        {"Id": "0AT000000000002AAA", "EventType": "Dashboard", "LogDate": ts(1)},
    ])
    fake_sf.logs = {
        "0AT000000000001AAA": f'"EVENT_TYPE","USER_ID"\n"Report","{U1[:15]}"\n"Report","{U1[:15]}"\n"Report","{U2[:15]}"\n',
        "0AT000000000002AAA": f'"EVENT_TYPE","USER_ID_DERIVED"\n"Dashboard","{U1}"\n',
    }
    cache = {}
    out = c.collect_event_monitoring(fake_sf, [U1, U2], W, cfg, cache)
    assert out[U1]["reports_viewed"] == 2 and out[U1]["dashboards_viewed"] == 1
    assert out[U2]["reports_viewed"] == 1 and out[U2]["report_exports"] == 0
    assert len(cache) == 2


# ------------------------------------------------------------------ activity

def test_activity_types_status_links(fake_sf):
    fake_sf.route("FROM Task WHERE OwnerId IN .* GROUP BY", [{"OwnerId": U1, "c": 3}])
    fake_sf.route("FROM Task WHERE OwnerId", [
        {"OwnerId": U1, "Type": "Call", "TaskSubtype": "Call", "IsClosed": True, "ActivityDate": d(2), "CreatedDate": ts(2), "WhatId": "006A00000000001AAA", "WhoId": None, "AccountId": "001A00000000001AAA"},
        {"OwnerId": U1, "Type": None, "TaskSubtype": "Email", "IsClosed": True, "ActivityDate": d(2), "CreatedDate": ts(2), "WhatId": None, "WhoId": "00QA00000000001AAA", "AccountId": None},
        {"OwnerId": U1, "Type": "Other", "TaskSubtype": "Task", "IsClosed": False, "ActivityDate": d(1), "CreatedDate": ts(5), "WhatId": None, "WhoId": None, "AccountId": None},
        {"OwnerId": U1, "Type": "Other", "TaskSubtype": "Task", "IsClosed": False, "ActivityDate": d(-3), "CreatedDate": ts(5), "WhatId": None, "WhoId": None, "AccountId": None},
    ])
    fake_sf.route("FROM Event", [
        {"OwnerId": U1, "Type": "Meeting", "StartDateTime": ts(4), "WhatId": "006A00000000001AAA", "WhoId": None, "AccountId": "001A00000000001AAA"},
    ])
    out = c.collect_activity(fake_sf, [U1], W)[U1]
    assert out["totals"] == {"calls": 1, "emails": 1, "meetings": 1, "other": 2, "all": 5}
    assert out["tasks_created_in_period"] == {"completed": 2, "open": 1, "overdue": 1}
    assert out["overdue_tasks_now"] == 3
    assert out["linked"] == {"opportunity": 2, "account": 2, "lead": 1}
    assert out["linked_pct"] == 60.0
    assert sum(wk["calls"] for wk in out["weekly"]) == 1
    assert out["_touched_accounts"] == {"001A00000000001AAA"}


def test_account_coverage_counts_only_owned_accounts(fake_sf):
    activity = {U1: {"_touched_accounts": {"001A00000000001AAA", "001A00000000002AAA"}}}
    fake_sf.route(r"FROM Account WHERE OwnerId IN .* GROUP BY", [{"OwnerId": U1, "c": 4}])
    fake_sf.route(r"FROM Account WHERE Id IN", [
        {"Id": "001A00000000001AAA", "OwnerId": U1},
        {"Id": "001A00000000002AAA", "OwnerId": U2},
    ])
    out = c.collect_account_coverage(fake_sf, [U1], activity)[U1]
    assert out == {"owned_accounts": 4, "owned_accounts_with_activity": 1, "coverage_pct": 25.0}


# ------------------------------------------------------------------ leads

def test_lead_speed_never_contacted_and_conversion(fake_sf, cfg):
    l1, l2, l3, l4 = (f"00QA0000000000{i}AAA" for i in range(1, 5))
    contact = "003A00000000001AAA"
    fake_sf.route(r"FROM Lead WHERE OwnerId IN .* AND CreatedDate >=", [
        {"Id": l1, "OwnerId": U1, "CreatedDate": ts(10), "IsConverted": False, "ConvertedContactId": None},
        {"Id": l2, "OwnerId": U1, "CreatedDate": ts(10), "IsConverted": True, "ConvertedContactId": contact},
        {"Id": l3, "OwnerId": U1, "CreatedDate": ts(10), "IsConverted": False, "ConvertedContactId": None},
        {"Id": l4, "OwnerId": U1, "CreatedDate": ts(0, 1), "IsConverted": False, "ConvertedContactId": None},
    ])
    fake_sf.route(r"FROM Task WHERE WhoId", [
        {"WhoId": l1, "CreatedDate": ts(10, -2), "CompletedDateTime": ts(10, -2)},       # 2h after
        {"WhoId": contact, "CreatedDate": ts(9), "CompletedDateTime": ts(10, -30)},     # 30h after (moved to contact)
        {"WhoId": l1, "CreatedDate": ts(12), "CompletedDateTime": ts(12)},             # before lead existed: ignored
    ])
    fake_sf.route(r"IsConverted = true AND ConvertedDate", [{"OwnerId": U1, "c": 2}])
    fake_sf.route(r"IsConverted = false.*CreatedDate <", [{"OwnerId": U1, "c": 5}])
    fake_sf.route(r"IsConverted = false", [{"OwnerId": U1, "c": 9}])
    out = c.collect_leads(fake_sf, [U1], W, cfg)[U1]
    assert out["leads_created"] == 4
    assert out["contacted"] == 2
    assert out["never_contacted"] == 1          # l3
    assert out["pending_within_sla"] == 1       # l4 is 1h old
    assert out["never_contacted_pct"] == 33.3
    assert out["speed_to_lead_median_hours"] == 16.0
    assert out["within_sla_pct"] == 33.3        # only l1 within 24h of the 3 judged
    assert out["conversion_pct"] == 25.0
    assert out["converted_in_period"] == 2
    assert out["open_leads_now"] == 9 and out["stale_open_leads_now"] == 5
    assert any("Status NOT IN ('Closed - Not Converted')" in q for q in fake_sf.calls)


def test_lead_source_filter_applied(fake_sf, cfg):
    cfg["leads"]["lead_sources"] = ["Web", "Partner's"]
    c.collect_leads(fake_sf, [U1], W, cfg)
    assert all("LeadSource IN ('Web','Partner\\'s')" in q for q in fake_sf.calls if "FROM Lead" in q)


# ------------------------------------------------------------------ pipeline

def test_pipeline_hygiene(fake_sf, cfg):
    cfg["opportunity"]["required_fields"] = ["Amount", "NextStep", "Bogus__c"]
    fake_sf.route("FROM Opportunity", [
        {"Id": "006A00000000001AAA", "OwnerId": U1, "StageName": "Proposal", "CloseDate": d(5), "CreatedDate": ts(60),
         "LastActivityDate": d(20), "Amount": 1000, "NextStep": None, "OpportunityContactRoles": None},
        {"Id": "006A00000000002AAA", "OwnerId": U1, "StageName": "Discovery", "CloseDate": d(-30), "CreatedDate": ts(3),
         "LastActivityDate": None, "Amount": None, "NextStep": "Demo",
         "OpportunityContactRoles": {"totalSize": 1, "records": [{"Id": "x"}]}},
    ])
    out = c.collect_pipeline(fake_sf, [U1], W, cfg)[U1]
    assert out["open_opps"] == 2
    assert out["past_close_date"] == 1
    assert out["stale_opps"] == 1                     # new opp without activity is not stale yet
    assert out["missing_required"] == {"Amount": 1, "NextStep": 1}
    assert out["missing_required_pct"] == 100.0
    assert out["without_contact_roles"] == 1
    assert "Bogus__c" in out["config_warnings"][0]
    assert "Bogus__c" not in fake_sf.calls[0]


def test_team_coverage(fake_sf, cfg):
    fake_sf.route(r"LastActivityDate >=", [{"OwnerId": U1, "c": 3}])
    fake_sf.route(r"FROM Opportunity", [{"OwnerId": U1, "c": 4}, {"OwnerId": U2, "c": 6}])
    out = c.collect_team_coverage(fake_sf, {"005A00000000003AAA": [U1, U2]}, W, cfg)
    assert out["005A00000000003AAA"]["team_coverage_pct"] == 30.0


# ------------------------------------------------------------------ stages

STAGES = [
    {"ApiName": "Prospecting", "MasterLabel": "Prospecting", "SortOrder": 1, "IsClosed": False},
    {"ApiName": "Discovery", "MasterLabel": "Discovery", "SortOrder": 2, "IsClosed": False},
    {"ApiName": "Proposal", "MasterLabel": "Proposal", "SortOrder": 3, "IsClosed": False},
    {"ApiName": "Negotiation", "MasterLabel": "Negotiation", "SortOrder": 4, "IsClosed": False},
    {"ApiName": "Closed Won", "MasterLabel": "Closed Won", "SortOrder": 5, "IsClosed": True},
]


def hist(opp, stage, days_ago, close, amount=1000, fc="Pipeline"):
    return {"OpportunityId": opp, "StageName": stage, "CreatedDate": ts(days_ago), "CloseDate": close,
            "Amount": amount, "ForecastCategory": fc, "Opportunity": {"OwnerId": U1}}


def test_stage_order_from_org_and_fallback(fake_sf, cfg):
    fake_sf.route("ApiName", SalesforceAccessError("x", "INVALID_FIELD"))
    fake_sf.route("FROM OpportunityStage", [{k: v for k, v in s.items() if k != "ApiName"} for s in STAGES])
    info = c.load_stage_info(fake_sf, cfg)
    assert info.open_stages == ["Prospecting", "Discovery", "Proposal", "Negotiation"]
    cfg["opportunity"]["stage_order"] = ["A", "B"]
    assert c.load_stage_info(fake_sf, cfg).source == "config.yaml"


def test_stage_discipline_from_history(fake_sf, cfg):
    fake_sf.route("FROM OpportunityStage", STAGES)
    o = "006A00000000001AAA"
    fake_sf.route("FROM OpportunityHistory", [
        hist(o, "Prospecting", 40, d(-10)),
        hist(o, "Prospecting", 20, d(-20)),             # close date push, before window? 20 < 28 -> in window
        hist(o, "Proposal", 10, d(-20)),                # skipped Discovery
        hist(o, "Discovery", 5, d(-20), amount=800),    # backward + amount decrease
    ])
    info = c.load_stage_info(fake_sf, cfg)
    out = c.collect_stages(fake_sf, [U1], W, cfg, info, {})[U1]
    assert out["skipped_stage_transitions"] == 1 and out["stages_skipped"] == 1
    assert out["backward_moves"] == 1
    assert out["avg_days_in_stage"]["Prospecting"] == {"avg_days": 30.0, "exits": 1}
    assert out["close_date_pushes"] == 1 and out["avg_push_days"] == 10
    assert out["amount_changes"] == 1 and out["amount_decreases"] == 1
    assert out["change_source"] == "OpportunityHistory"
    assert out["close_date_pushes_per_opp"] == 1.0


def test_stage_discipline_prefers_field_history(fake_sf, cfg):
    fake_sf.route("FROM OpportunityStage", STAGES)
    fake_sf.route("FROM OpportunityFieldHistory", [
        {"OpportunityId": "006A00000000001AAA", "Field": "CloseDate", "OldValue": d(0), "NewValue": d(-14),
         "CreatedDate": ts(3), "Opportunity": {"OwnerId": U1}},
        {"OpportunityId": "006A00000000001AAA", "Field": "CloseDate", "OldValue": d(-14), "NewValue": d(-7),
         "CreatedDate": ts(2), "Opportunity": {"OwnerId": U1}},
    ])
    info = c.load_stage_info(fake_sf, cfg)
    out = c.collect_stages(fake_sf, [U1], W, cfg, info, {})[U1]
    assert out["close_date_pushes"] == 1
    assert out["change_source"] == "OpportunityFieldHistory"


# ------------------------------------------------------------------ outcomes

def test_outcomes_win_rate_categories_forecast(fake_sf, cfg):
    won1, won2, lost1 = "006A00000000001AAA", "006A00000000002AAA", "006A00000000003AAA"
    fake_sf.route(r"IsClosed = true AND CloseDate", [
        {"Id": won1, "OwnerId": U1, "IsWon": True, "Amount": 10000, "CreatedDate": ts(50), "CloseDate": d(10), "Type": "New Customer"},
        {"Id": won2, "OwnerId": U1, "IsWon": True, "Amount": 2000, "CreatedDate": ts(30), "CloseDate": d(10), "Type": "Renewal"},
        {"Id": lost1, "OwnerId": U1, "IsWon": False, "Amount": 5000, "CreatedDate": ts(40), "CloseDate": d(5), "Type": "Upsell"},
    ])
    fake_sf.route(r"IsClosed = false GROUP BY", [
        {"OwnerId": U1, "Type": "Renewal", "c": 2}, {"OwnerId": U1, "Type": "Upsell", "c": 1}, {"OwnerId": U1, "Type": None, "c": 4},
    ])
    fake_sf.route(r"GROUP BY OwnerId, Type", [{"OwnerId": U1, "Type": "Upsell", "c": 1}])
    fake_sf.route("FROM OpportunityHistory", [
        hist(won1, "Negotiation", 35, d(10), fc="Forecast"),
        hist(lost1, "Negotiation", 35, d(5), fc="Forecast"),
        hist(won2, "Proposal", 35, d(10), fc="Pipeline"),
    ])
    out = c.collect_outcomes(fake_sf, [U1], W, cfg, {})[U1]
    assert out["won"] == 2 and out["lost"] == 1
    assert out["win_rate_pct"] == 66.7
    assert out["avg_deal_size"] == 6000.0
    assert out["avg_sales_cycle_days"] == 30.0
    assert out["by_category"]["renewal"]["won"] == 1
    assert out["by_category"]["upsell"]["lost"] == 1 and out["by_category"]["upsell"]["created_in_period"] == 1
    assert out["renewal_upsell_open"] == 3
    assert out["committed_at_period_start"] == 2 and out["forecast_accuracy_pct"] == 50.0
    assert out["config_warnings"] == []


def test_type_warnings_for_unknown_values(fake_sf, cfg):
    cfg["opportunity"]["renewal_types"] = ["Existing Customer - Renewal"]
    assert "Existing Customer - Renewal" in c.type_warnings(fake_sf, cfg)[0]
