"""End-to-end through the Coach with a fake Salesforce (no live calls)."""
from datetime import datetime, timedelta, timezone

import pytest
from conftest import MGR, U1, U2, FakeSF

from sales_usage_coach.periods import soql_dt
from sales_usage_coach.service import Coach
from sales_usage_coach.sf import SalesforceAccessError
from sales_usage_coach.users import UserNotFound

NOW = datetime.now(timezone.utc)


def ts(days_ago=0, hours=0):
    return soql_dt(NOW - timedelta(days=days_ago, hours=hours))


def d(days_ago):
    return (NOW - timedelta(days=days_ago)).date().isoformat()


def build_org() -> FakeSF:
    sf = FakeSF()
    sf.route("FROM User", [
        {"Id": U1, "Name": "Alice Able", "Username": "alice@x.com", "Profile": {"Name": "Sales User"},
         "UserRole": {"Name": "EMEA SDR"}, "ManagerId": MGR, "Manager": {"Name": "Mia Manager"}, "LastLoginDate": ts(1)},
        {"Id": U2, "Name": "Bob Baker", "Username": "bob@x.com", "Profile": {"Name": "Sales User"},
         "UserRole": {"Name": "Account Executive"}, "ManagerId": MGR, "Manager": {"Name": "Mia Manager"}, "LastLoginDate": ts(9)},
        {"Id": MGR, "Name": "Mia Manager", "Username": "mia@x.com", "Profile": {"Name": "Sales Manager"},
         "UserRole": {"Name": "Sales Manager"}, "ManagerId": None, "Manager": None, "LastLoginDate": ts(0)},
    ])
    logins = [{"UserId": U1, "LoginTime": ts(i), "Status": "Success", "LoginType": "Application", "Application": "Browser"}
              for i in range(0, 28)]
    logins += [{"UserId": U2, "LoginTime": ts(i), "Status": "Success", "LoginType": "Application", "Application": "Browser"}
               for i in (2, 9, 16)]
    logins += [{"UserId": MGR, "LoginTime": ts(i), "Status": "Success", "LoginType": "Application", "Application": "Browser"}
               for i in range(0, 28)]
    sf.route("FROM LoginHistory", lambda q: [r for r in logins if datetime.fromisoformat(r["LoginTime"].replace("Z", "+00:00"))
                                             >= NOW - timedelta(days=31) or "LoginTime >= " + ts(60)[:10] in q])
    sf.route("FROM EventLogFile", SalesforceAccessError("x", "INVALID_TYPE"))
    sf.route(r"FROM Task WHERE OwnerId IN .* GROUP BY", [{"OwnerId": U2, "c": 25}])
    sf.route("FROM Task WHERE OwnerId", [
        {"OwnerId": U1, "Type": "Call", "TaskSubtype": "Call", "IsClosed": True, "ActivityDate": d(1),
         "CreatedDate": ts(1), "WhatId": None, "WhoId": "00QA00000000001AAA", "AccountId": None}
        for _ in range(250)
    ])
    sf.route("FROM OpportunityStage", [
        {"ApiName": "Prospecting", "MasterLabel": "Prospecting", "SortOrder": 1, "IsClosed": False},
        {"ApiName": "Closed Won", "MasterLabel": "Closed Won", "SortOrder": 2, "IsClosed": True},
    ])
    sf.route(r"FROM Opportunity WHERE OwnerId IN .* AND IsClosed = false$", [
        {"Id": "006A00000000001AAA", "OwnerId": U2, "StageName": "Prospecting", "CloseDate": d(20), "CreatedDate": ts(90),
         "LastActivityDate": d(40), "Amount": None, "NextStep": None, "OpportunityContactRoles": None}
        for _ in range(6)
    ])
    return sf


@pytest.fixture
def coach(config_file):
    org = build_org()
    coach = Coach(client_factory=lambda cfg: org)
    coach.org = org
    return coach


def test_list_sales_users_maps_roles(coach):
    out = coach.list_sales_users()
    assert out["count"] == 3
    roles = {u["rep"]: u["playbook_role"] for u in out["users"]}
    assert roles == {"Alice Able": "sdr", "Bob Baker": "account_executive", "Mia Manager": "sales_manager"}


def test_evaluate_rep_scorecard_and_unavailable(coach):
    out = coach.evaluate_rep("bob@x.com", 28)
    assert out["playbook"]["role"] == "account_executive"
    card = out["scorecard"]
    assert card["login_days_per_week"]["status"] == "below"
    assert card["overdue_tasks"] == {"value": 25, "target": "<= 10", "status": "above", "basis": "playbook default"}
    assert card["opps_past_close_date"]["status"] == "above"
    assert card["stale_opps"]["value"] == 6
    assert card["win_rate_pct"]["status"] == "n/a"
    assert "overdue_tasks" in out["gaps"] and out["gap_count"] == len(out["gaps"])
    assert any(u.startswith("adoption.event_monitoring") for u in out["unavailable"])
    assert "_weeks" not in out["metrics"]
    assert "_touched_accounts" not in out["metrics"]["activity"]


def test_failed_section_does_not_break_evaluation(coach):
    coach.org.routes.insert(0, ("FROM Lead", SalesforceAccessError("Salesforce refused a query on Lead: INVALID_TYPE", "INVALID_TYPE")))
    out = coach.evaluate_rep("alice@x.com", 28)
    assert out["metrics"]["leads"]["available"] is False
    assert any("leads" in u and "INVALID_TYPE" in u for u in out["unavailable"])
    assert out["scorecard"]["calls_per_week"]["value"] == 62.5


def test_team_summary_sorted_and_masked(coach, monkeypatch):
    monkeypatch.setenv("MASK_NAMES", "true")
    out = coach.team_summary(28)
    assert out["names_masked"] is True
    names = [r[0] for r in out["rows"]]
    assert all(n.startswith("Rep ") for n in names)
    assert out["columns"][-2:] == ["target_gaps", "gap_metrics"]
    gaps = [r[-2] for r in out["rows"]]
    assert gaps == sorted(gaps, reverse=True)
    assert "Alice" not in str(out) and "Bob" not in str(out) and "alice@x.com" not in str(out)
    assert out["most_common_target_gaps"]
    assert out["standard"]["numeric_targets"] is True


def test_masked_identity_and_manager_team_coverage(coach, monkeypatch):
    monkeypatch.setenv("MASK_NAMES", "1")
    users = coach.list_sales_users()["users"]
    mgr_label = next(u["rep"] for u in users if u["user_id"] == MGR)
    out = coach.evaluate_rep(mgr_label, 28)
    assert out["rep"]["rep"] == mgr_label and "username" not in out["rep"]
    assert out["metrics"]["team"]["direct_reports"] == 2


def test_unknown_user_rejected(coach):
    with pytest.raises(UserNotFound):
        coach.get_outcomes("stranger@x.com")


def test_compare_periods(coach):
    out = coach.compare_periods("alice@x.com", 14)
    assert out["previous_period"]["days"] == 14
    assert "overdue_tasks" not in out["trends"]
    assert out["trends"]["login_days_per_week"]["in_playbook"] is True


def test_role_playbook_lookup(coach):
    assert coach.get_role_playbook("Account Executive")["role"] == "account_executive"
    with pytest.raises(ValueError, match="Available"):
        coach.get_role_playbook("Wizard")


def test_pipeline_note(coach):
    out = coach.get_pipeline_hygiene("bob@x.com")
    assert out["pipeline"]["open_opps"] == 6 and "snapshot" in out["note"]


def test_unexpected_section_error_degrades(coach):
    coach.org.routes.insert(0, ("FROM OpportunityHistory", RuntimeError("csv field too large")))
    out = coach.evaluate_rep("bob@x.com", 28)
    assert out["metrics"]["stages"]["available"] is False
    assert "RuntimeError" in out["metrics"]["stages"]["reason"]
    assert out["metrics"]["pipeline"]["open_opps"] == 6


def _use_repo_playbooks(config_file):
    """Switch the temp config to the shipped playbooks.yaml (role mapping only, no targets)."""
    import yaml
    from conftest import ROOT

    data = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    data["playbooks_file"] = str(ROOT / "playbooks.yaml")
    config_file.write_text(yaml.safe_dump(data), encoding="utf-8")


def test_without_document_playbook_defaults_apply_and_document_takes_over(coach, config_file, monkeypatch, tmp_path):
    _use_repo_playbooks(config_file)
    monkeypatch.delenv("SALES_COACH_PRACTICES_FILE", raising=False)
    out = coach.team_summary(28)
    assert "target_gaps" in out["columns"]                       # no document: playbook default targets
    std = out["standard"]
    assert std["practices_document"] is None and std["numeric_targets"] is True
    assert [s["source"] for s in std["sources"]] == ["playbook default targets"]
    assert "basis" in std["how_to_judge"]
    ev = coach.evaluate_rep("bob@x.com", 28)
    assert all(v["basis"] == "playbook default" for v in ev["scorecard"].values())

    # a document added later is used on the next call, without restarting or reinstalling
    doc = tmp_path / "Sales Practices.pdf"
    doc.write_bytes(b"%PDF-1.4")
    monkeypatch.setenv("SALES_COACH_PRACTICES_FILE", str(doc))
    ev = coach.evaluate_rep("bob@x.com", 28)
    assert "scorecard" not in ev and "gaps" not in ev
    assert ev["standard"]["practices_document"] == "Sales Practices.pdf"
    assert [s["source"] for s in ev["standard"]["sources"]] == ["sales practices document"]
    assert "Do not invent thresholds" in ev["standard"]["how_to_judge"]
    assert "practices document" in ev["playbook"]["intended_use"]

    # a configured but missing document falls back instead of failing
    monkeypatch.setenv("SALES_COACH_PRACTICES_FILE", str(tmp_path / "gone.pdf"))
    ev2 = coach.evaluate_rep("bob@x.com", 28)
    assert "scorecard" in ev2 and "not found" in ev2["standard"]["document_problem"]
    assert ev["metrics"]["pipeline"]["open_opps"] == 6
