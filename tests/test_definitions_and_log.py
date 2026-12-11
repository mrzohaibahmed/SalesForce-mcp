"""Document-driven definitions and the per-user activity log."""
from datetime import timedelta

import pytest
from conftest import NOW, U1, FakeSF

from sales_usage_coach.activity_log import build_activity_log
from sales_usage_coach.definitions import apply_definitions
from sales_usage_coach.periods import Window, soql_dt
from sales_usage_coach.settings import ConfigError
from sales_usage_coach.sf import SalesforceAccessError


# ------------------------------------------------------------------ definitions

def test_definitions_override_and_report_source(cfg):
    used = apply_definitions(cfg, stale_opp_days=7, lead_sla_hours="2", required_fields="Amount, NextStep")
    assert cfg["stale_opp_days"] == 7 and cfg["lead_sla_hours"] == 2.0
    assert cfg["opportunity"]["required_fields"] == ["Amount", "NextStep"]
    assert used["source"] == {
        "stale_opp_days": "document", "stale_lead_days": "config default",
        "lead_sla_hours": "document", "required_fields": "document",
    }


@pytest.mark.parametrize("kwargs", [{"stale_opp_days": 0}, {"lead_sla_hours": "soon"}, {"required_fields": "Amount; DROP"}])
def test_definitions_validated(cfg, kwargs):
    with pytest.raises(ConfigError):
        apply_definitions(cfg, **kwargs)


def test_evaluate_rep_counts_with_document_definitions(config_file):
    from test_service import build_org

    from sales_usage_coach.service import Coach

    org = build_org()
    coach = Coach(client_factory=lambda cfg: org)
    default = coach.evaluate_rep("bob@x.com", 28)
    assert default["metrics"]["pipeline"]["stale_after_days"] == 14
    assert default["definitions"]["source"]["stale_opp_days"] == "config default"
    doc = coach.evaluate_rep("bob@x.com", 28, dict(stale_opp_days=60, required_fields="Amount"))
    assert doc["metrics"]["pipeline"]["stale_after_days"] == 60
    assert doc["metrics"]["pipeline"]["stale_opps"] == 0               # last activity 40 days ago < 60
    assert doc["metrics"]["pipeline"]["missing_required"] == {"Amount": 6}
    assert doc["definitions"]["source"]["stale_opp_days"] == "document"
    assert coach.team_summary(28, dict(lead_sla_hours=2))["definitions"]["lead_sla_hours"] == 2.0


# ------------------------------------------------------------------ activity log

def ts(days_ago=0, hours=0):
    return soql_dt(NOW - timedelta(days=days_ago, hours=hours))


def test_activity_log_timeline_and_patterns():
    sf = FakeSF()
    sf.route("FROM LoginHistory", [
        {"LoginTime": ts(1, 3), "Status": "Success", "LoginType": "Application", "Application": "Browser", "Platform": "Windows"},
        {"LoginTime": ts(2, 3), "Status": "Success", "LoginType": "Remote Access 2.0", "Application": "Salesforce for iOS", "Platform": "iOS"},
        {"LoginTime": ts(2, 4), "Status": "Invalid Password", "LoginType": "Application", "Application": "Browser"},
    ])
    sf.route("FROM Task", [{"Id": "00TA00000000001AAA", "CreatedDate": ts(1, 2), "Type": "Call", "TaskSubtype": "Call",
                            "IsClosed": True, "ActivityDate": None, "WhatId": "006A00000000001AAA", "WhoId": None}])
    sf.route("FROM Event", [{"Id": "00UA00000000001AAA", "StartDateTime": ts(1, 1), "Type": "Meeting", "WhatId": None, "WhoId": "00QA00000000001AAA"}])
    sf.route(r"FROM Opportunity WHERE CreatedById", [{"Id": "006A00000000001AAA", "CreatedDate": ts(2, 2)}])
    sf.route(r"FROM Opportunity WHERE LastModifiedById", [{"Id": "006A00000000001AAA", "LastModifiedDate": ts(1)},
                                                         {"Id": "006A00000000002AAA", "LastModifiedDate": ts(1)}])
    sf.route(r"FROM Contact", SalesforceAccessError("Salesforce refused a query on Contact: INVALID_TYPE", "INVALID_TYPE"))
    sf.route("FROM OpportunityFieldHistory", [
        {"OpportunityId": "006A00000000002AAA", "Field": "StageName", "OldValue": "Discovery", "NewValue": "Proposal", "CreatedDate": ts(1)},
        {"OpportunityId": "006A00000000002AAA", "Field": "Description", "OldValue": "secret text", "NewValue": "more", "CreatedDate": ts(1)},
    ])
    w = Window.last_days(7, NOW)
    out = build_activity_log(sf, U1, "America/New_York", w, limit=50)

    whats = [e["what"] for e in out["timeline"]]
    assert "login" in whats and "failed login" in whats and "call logged" in whats and "meeting" in whats
    assert "created Opportunity" in whats and "edited Opportunity (latest edit)" in whats
    assert whats.count("edited Opportunity (latest edit)") == 1            # created record not double-listed
    stage = next(e for e in out["timeline"] if e["what"] == "changed Opportunity.StageName")
    assert stage["from"] == "Discovery" and stage["to"] == "Proposal"
    desc = next(e for e in out["timeline"] if e["what"] == "changed Opportunity.Description")
    assert "from" not in desc and "secret text" not in str(out)            # values only for pipeline fields
    assert out["time_zone"] == "America/New_York"
    assert out["timeline"][0]["time"] >= out["timeline"][-1]["time"]       # newest first
    assert any(u.startswith("Contact records") for u in out["unavailable"])
    p = out["patterns"]
    assert p["login_channels"] == {"web": 1, "mobile": 1}
    assert p["objects_worked_in"]["Opportunity"] >= 3
    assert p["active_days"] == 2 and p["typical_first_activity"]


def test_activity_log_limit_and_unknown_timezone():
    sf = FakeSF()
    sf.route("FROM LoginHistory", [{"LoginTime": ts(0, h), "Status": "Success", "Application": "Browser"} for h in range(10)])
    out = build_activity_log(sf, U1, "Not/AZone", Window.last_days(7, NOW), limit=3)
    assert len(out["timeline"]) == 3 and out["timeline_total"] == 10 and out["timeline_truncated"]
    assert out["time_zone"] == "UTC"
