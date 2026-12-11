import pytest
from conftest import MGR, U1, U2

from sales_usage_coach.evaluation import METRICS, score, scorecard, trend
from sales_usage_coach.users import Rep, Scope, UserNotFound, apply_labels, load_scope, map_playbook


# ------------------------------------------------------------------ scoring

@pytest.mark.parametrize(
    "value,target,expected",
    [
        (3, {"min": 4}, ("below", True)),
        (4, {"min": 4}, ("meets", False)),
        (5, {"min": 4}, ("above", False)),      # >= 20% over a minimum
        (12, {"max": 10}, ("above", True)),
        (0, {"max": 0}, ("meets", False)),
        (None, {"min": 1}, ("n/a", False)),
        (15, {"min": 10, "max": 20}, ("meets", False)),
        (25, {"min": 10, "max": 20}, ("above", True)),
    ],
)
def test_score(value, target, expected):
    assert score(value, target) == expected


def test_scorecard_unavailable_sections_are_na(playbooks):
    snap = {"adoption": {"logins": {"login_days_per_week": 2.0}, "event_monitoring": {"available": False}},
            "team": {"team_coverage_pct": 90.0}, "_weeks": 4}
    card, gaps, unknown = scorecard(snap, playbooks["roles"]["sales_manager"])
    assert card["login_days_per_week"]["status"] == "below"
    assert card["dashboard_views_per_week"]["status"] == "n/a"
    assert card["team_coverage_pct"]["status"] == "meets"
    assert gaps == ["login_days_per_week"] and unknown == []


def test_all_playbook_metrics_exist(playbooks):
    for role in playbooks["roles"].values():
        for metric in role["metrics"]:
            assert metric in METRICS, metric


def test_trend_direction():
    assert trend("calls_per_week", 10, 5)["trend"] == "improved"
    assert trend("overdue_tasks", 10, 5)["trend"] == "worsened"
    assert trend("calls_per_week", 5, 5)["trend"] == "flat"
    assert trend("calls_per_week", None, 5)["trend"] == "n/a"


# ------------------------------------------------------------------ role mapping / scope

def test_map_playbook_rule_order_and_overrides(playbooks):
    assert map_playbook("Sales User", "EMEA SDR", "a@x.com", playbooks) == "sdr"
    assert map_playbook("Sales User", "Account Manager - UK", "a@x.com", playbooks) == "account_manager"
    assert map_playbook("Sales User", "Sales Manager", "a@x.com", playbooks) == "sales_manager"
    assert map_playbook("Sales User", None, "a@x.com", playbooks) == "account_executive"
    playbooks["role_mapping"]["users"] = {"A@X.com": "sdr"}
    assert map_playbook("Sales User", "Sales Manager", "a@x.com", playbooks) == "sdr"


def _rep(uid, name, mgr=None, playbook="account_executive"):
    return Rep(uid, name, f"{name.lower()}@x.com", "Sales User", "AE", mgr, None, None, playbook)


def test_labels_stable_and_resolve():
    reps = [_rep(U2, "Bob", MGR), _rep(U1, "Alice", "005A00000000099AAA")]
    apply_labels(reps)
    assert {r.name: r.label for r in reps} == {"Alice": "Rep 01", "Bob": "Rep 02"}
    assert reps[0].manager_label == "Manager 01"  # MGR (outside scope) sorts first
    assert reps[1].manager_label == "Manager 02"
    scope = Scope(reps, masked=True)
    assert scope.resolve("rep 02").name == "Bob"
    assert scope.resolve(U1[:15]).name == "Alice"
    assert scope.resolve("ALICE@x.com").name == "Alice"
    with pytest.raises(UserNotFound):
        scope.resolve("Alice")  # names not accepted while masked
    with pytest.raises(UserNotFound):
        scope.resolve("005A00000000077AAA")


def test_public_hides_username_when_masked():
    rep = _rep(U1, "Alice")
    apply_labels([rep])
    assert "username" not in rep.public(True) and rep.public(True)["rep"] == "Rep 01"
    assert rep.public(False)["rep"] == "Alice"


def test_no_scope_means_all_active_users_minus_integration_user(fake_sf, cfg, playbooks, monkeypatch):
    cfg["scope"] = {"profiles": [], "roles": [], "public_groups": []}
    monkeypatch.setenv("SF_USERNAME", "coach.integration@x.com")
    fake_sf.route("FROM User", [
        {"Id": U1, "Name": "Fay Finance", "Username": "fay@x.com", "Profile": {"Name": "Standard User"},
         "UserRole": {"Name": "Accountant"}, "ManagerId": None, "Manager": None, "LastLoginDate": None},
    ])
    scope = load_scope(fake_sf, cfg, playbooks)
    q = fake_sf.calls[-1]
    assert "IsActive = true AND UserType = 'Standard'" in q
    assert "Username != 'coach.integration@x.com'" in q
    assert "Profile.Name IN" not in q and "UserRole.Name IN" not in q
    assert any("All active users" in n for n in scope.notes)


def test_scope_query_with_group_members(fake_sf, cfg, playbooks, monkeypatch):
    monkeypatch.delenv("SF_USERNAME", raising=False)
    cfg["scope"] = {"profiles": ["Sales User"], "roles": [], "public_groups": ["Sales_Team"]}
    fake_sf.route("FROM GroupMember", [{"UserOrGroupId": U1}, {"UserOrGroupId": "00GA00000000001AAA"}])
    fake_sf.route("FROM User", [
        {"Id": U1, "Name": "Alice", "Username": "alice@x.com", "Profile": {"Name": "Sales User"},
         "UserRole": {"Name": "EMEA SDR"}, "ManagerId": None, "Manager": None, "LastLoginDate": None},
    ])
    scope = load_scope(fake_sf, cfg, playbooks)
    user_q = fake_sf.calls[-1]
    assert "Profile.Name IN ('Sales User')" in user_q and f"Id IN ('{U1}')" in user_q
    assert "IsActive = true" in user_q
    assert scope.reps[0].playbook == "sdr"
    assert any("Nested groups" in n for n in scope.notes)
    assert "Username !=" not in user_q  # no integration user configured in this test


def test_shipped_playbooks_have_default_targets_and_role_mapping():
    import yaml
    from conftest import ROOT

    from sales_usage_coach.settings import load_playbooks

    shipped = yaml.safe_load((ROOT / "playbooks.yaml").read_text(encoding="utf-8"))
    roles = shipped["roles"]
    assert all(roles[k]["metrics"] for k in ("sdr", "account_executive", "account_manager", "sales_manager"))
    assert roles["other_user"]["metrics"] == {}
    assert shipped["role_mapping"]["default"] == "other_user"
    assert map_playbook("Standard User", "Accountant", "f@x.com", shipped) == "other_user"
    load_playbooks({"playbooks_file": str(ROOT / "playbooks.yaml"), "_dir": str(ROOT)})  # still valid
    assert map_playbook("Sales User", "EMEA SDR", "a@x.com", shipped) == "sdr"


def test_form_role_fields_map_users_first(monkeypatch):
    from conftest import ROOT

    from sales_usage_coach.settings import load_playbooks

    monkeypatch.setenv("SALES_COACH_SDR_ROLES", "Inside Sales, Lead Desk")
    monkeypatch.setenv("SALES_COACH_AM_ROLES", "Key Account Manager")
    monkeypatch.setenv("SALES_COACH_MANAGER_ROLES", "Manager")
    monkeypatch.setenv("SALES_COACH_AE_ROLES", "${user_config.ae_roles}")    # left empty
    pb = load_playbooks({"playbooks_file": str(ROOT / "playbooks.yaml"), "_dir": str(ROOT)})
    assert map_playbook("Standard User", "EMEA Inside Sales", "a@x.com", pb) == "sdr"
    assert map_playbook("Lead Desk", None, "a@x.com", pb) == "sdr"                 # profile name works too
    assert map_playbook("Sales", "Key Account Manager", "a@x.com", pb) == "account_manager"  # longest first
    assert map_playbook("Sales", "Regional Manager", "a@x.com", pb) == "sales_manager"
    assert map_playbook("Sales", "Account Executive", "a@x.com", pb) == "account_executive"  # built-in rule
