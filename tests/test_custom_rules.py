"""Custom rules engine, rules.yaml store, discovery and suggestions (mocked describe + Tooling API)."""
from datetime import timedelta

import pytest
import yaml
from conftest import NOW, U1, U2, FakeSF

from sales_usage_coach import custom_rules as cr
from sales_usage_coach import discovery as disc
from sales_usage_coach import rules_store
from sales_usage_coach.periods import Window, soql_dt
from sales_usage_coach.settings import ConfigError

W = Window.last_days(30, now=NOW)


def f(name, type="string", **kw):
    return {"name": name, "type": type, "nillable": True, "createable": True, **kw}


def ref(name, *to, **kw):
    return f(name, "reference", referenceTo=list(to), **kw)


ORDER = {
    "queryable": True,
    "fields": [
        f("Id", "id", nillable=False, createable=False), ref("OwnerId", "User", nillable=False),
        ref("CreatedById", "User"), f("CreatedDate", "datetime"), f("EffectiveDate", "date", nillable=False),
        f("ActivatedDate", "datetime"), f("TotalAmount", "currency"), f("PoNumber"), f("IsReductionOrder", "boolean"),
        f("Status", "picklist", nillable=False, picklistValues=[{"value": "Draft", "active": True},
                                                               {"value": "Activated", "active": True}]),
        ref("Dispatch_Plan__c", "Dispatch_Plan__c"), ref("AccountId", "Account", nillable=False),
    ],
    "childRelationships": [{"childSObject": "Dispatch_Plan__c", "field": "Order__c"},
                           {"childSObject": "OrderItem", "field": "OrderId"}],
}
DISPATCH = {"queryable": True, "fields": [
    f("Id", "id"), ref("OwnerId", "User"), ref("CreatedById", "User"), f("CreatedDate", "datetime"), ref("Order__c", "Order", nillable=False),
    f("Carrier__c", nillable=False), f("Status__c", "picklist", picklistValues=[{"value": "Planned", "active": True}]),
], "childRelationships": []}
ORDERITEM = {"queryable": True, "fields": [f("Id", "id"), ref("OrderId", "Order"), f("CreatedDate", "datetime")]}
ORDERHISTORY = {"queryable": True, "fields": [f("Id", "id"), ref("OrderId", "Order"), f("Field", "picklist"),
                                               f("CreatedDate", "datetime")]}


def org() -> FakeSF:
    sf = FakeSF()
    sf.describes = {"Order": ORDER, "Dispatch_Plan__c": DISPATCH, "OrderItem": ORDERITEM, "OrderHistory": ORDERHISTORY,
                    "Account": {"queryable": True, "fields": [f("Id", "id"), ref("OwnerId", "User")],
                                "childRelationships": []}}
    return sf


def ts(days_ago=0, hours=0):
    return soql_dt(NOW - timedelta(days=days_ago, hours=hours))


def oid(n):
    return f"801A0000000{n:04d}AAA"


def rule(**kw):
    base = {"id": "r1", "object": "Order", "enabled": True}
    return cr.validate_rule(cr._Describer(SF_CACHE), base | kw)


SF_CACHE = org()


# ------------------------------------------------------------------ validation

@pytest.mark.parametrize("raw, msg", [
    ({"object": "Booking__c", "check": {"type": "required_field", "field": "X__c"}}, "Object Booking__c not found or not readable"),
    ({"check": {"type": "required_field", "field": "Nope__c"}}, "Field Order.Nope__c not found or not readable"),
    ({"owner_field": "PoNumber", "check": "related_record"}, "must be a lookup to User"),
    ({"date_field": "PoNumber", "check": {"type": "required_field", "field": "PoNumber"}}, "date or date-time"),
    ({"check": {"type": "related_record", "child_object": "OrderItem", "child_lookup_field": "Id"}}, "not a lookup to Order"),
    ({"check": {"type": "timing", "field": "ActivatedDate"}}, "exactly one of within_hours or within_days"),
    ({"check": {"type": "timing", "field": "ActivatedDate", "child_object": "OrderItem",
                "child_lookup_field": "OrderId", "within_days": 1}}, "either 'field' or 'child_object'"),
    ({"check": {"type": "value_rule", "field": "PoNumber", "operator": "gt", "value": 3}}, "needs a number or date field"),
    ({"check": {"type": "value_rule", "field": "TotalAmount", "operator": "gte", "value": "lots"}}, "not a number"),
    ({"check": {"type": "value_rule", "field": "TotalAmount", "operator": "gte", "value": "inf"}}, "not a number"),
    ({"check": {"type": "value_rule", "field": "Status", "operator": "in", "value": "Draft"}}, "non-empty list"),
    ({"check": {"type": "explode"}}, "check.type must be one of"),
    ({"filter": "Status LIKE 'x'", "check": {"type": "required_field", "field": "PoNumber"}}, "filter text must look like"),
    ({"target_pct": 150, "check": {"type": "required_field", "field": "PoNumber"}}, "target_pct"),
    ({"enabled": "yes", "check": {"type": "required_field", "field": "PoNumber"}}, "enabled must be true or false"),
    ({"source": "magic", "check": {"type": "required_field", "field": "PoNumber"}}, "source must be one of"),
    ({"id": "Bad Id", "check": {"type": "required_field", "field": "PoNumber"}}, "lower_snake_case"),
    ({"object": "Order; DELETE", "check": "related_record"}, "API name"),
])
def test_validation_errors_are_clear(raw, msg):
    with pytest.raises(cr.RuleError, match=msg):
        rule(**raw)


def test_load_rules_reports_bad_rules_without_failing(tmp_path, monkeypatch):
    monkeypatch.setenv("SALES_COACH_RULES_DIR", str(tmp_path))
    (tmp_path / "rules.yaml").write_text(yaml.safe_dump({"rules": [
        {"id": "ok", "object": "Order", "enabled": True, "check": {"type": "required_field", "field": "PoNumber"}},
        {"id": "off", "object": "Order", "check": {"type": "required_field", "field": "PoNumber"}},
        {"id": "bad", "object": "Booking__c", "enabled": True, "check": "related_record"},
        {"id": "ok", "object": "Order", "check": "related_record"},
    ]}), encoding="utf-8")
    rs = cr.load_rules(org(), {})
    assert [r.id for r in rs.rules] == ["ok", "off"] and [r.id for r in rs.enabled] == ["ok"]
    assert {e["id"] for e in rs.errors} == {"bad", "ok"}
    assert rs.rules[1].enabled is False and rs.rules[1].target_pct == 100  # defaults: disabled, 100 %
    with pytest.raises(ValueError, match="not valid"):
        rs.get("bad")


def test_filter_short_form_and_literals_are_typed_and_quoted():
    r = rule(filter="Status = 'Activated'", check={"type": "required_field", "field": "PoNumber"})
    assert r.where == "Status = 'Activated'"
    r = rule(filter={"field": "PoNumber", "in": ["A'B", "C"]}, check={"type": "required_field", "field": "PoNumber"})
    assert r.where == "PoNumber IN ('A\\'B','C')"
    r = rule(filter={"field": "IsReductionOrder", "equals": False}, check="related_record" if False else
             {"type": "required_field", "field": "PoNumber"})
    assert r.where == "IsReductionOrder = false"
    r = rule(filter={"field": "TotalAmount", "not_equals": "100"}, check={"type": "required_field", "field": "PoNumber"})
    assert r.where == "TotalAmount != 100"
    with pytest.raises(cr.RuleError):
        rule(filter={"field": "EffectiveDate", "equals": "2026-13-01"}, check={"type": "required_field", "field": "PoNumber"})


# ------------------------------------------------------------------ check types

def test_required_field_with_filter_counts_and_ids():
    sf = org()
    sf.route("FROM Order WHERE OwnerId", [
        {"Id": oid(1), "OwnerId": U1, "CreatedDate": ts(3), "PoNumber": "PO-1"},
        {"Id": oid(2), "OwnerId": U1, "CreatedDate": ts(3), "PoNumber": "  "},
        {"Id": oid(3), "OwnerId": U2, "CreatedDate": ts(3), "PoNumber": None},
    ])
    r = rule(filter="Status = 'Activated'", target_pct=90, check={"type": "required_field", "field": "PoNumber"})
    res = cr.evaluate_rule(sf, r, [U1, U2], W)
    q = sf.calls[0]
    assert "SELECT Id, OwnerId, CreatedDate, PoNumber FROM Order" in q and "AND Status = 'Activated'" in q
    assert f"CreatedDate >= {W.s}" in q and f"CreatedDate < {W.e}" in q
    assert res[U1] == {"records": 2, "passed": 1, "failed": 1, "pending": 0, "compliance_pct": 50.0,
                       "target_pct": 90.0, "verdict": "not met", "failed_record_ids": [oid(2)]}
    assert res[U2]["failed_record_ids"] == [oid(3)]


def test_related_record_uses_grouped_child_query():
    sf = org()
    sf.route("FROM Order WHERE", [{"Id": oid(i), "OwnerId": U1, "CreatedDate": ts(2)} for i in (1, 2)])
    sf.route("FROM OrderItem", [{"OrderId": oid(1)}])
    r = rule(check={"type": "related_record", "child_object": "OrderItem", "child_lookup_field": "OrderId"})
    res = cr.evaluate_rule(sf, r, [U1], W)[U1]
    assert res["passed"] == 1 and res["failed_record_ids"] == [oid(2)]
    assert "GROUP BY OrderId" in sf.calls[1] and oid(2) in sf.calls[1]


def test_timing_on_child_passed_failed_and_pending():
    sf = org()
    sf.route("FROM Order WHERE", [
        {"Id": oid(1), "OwnerId": U1, "CreatedDate": ts(5)},              # plan after 2 h  -> passed
        {"Id": oid(2), "OwnerId": U1, "CreatedDate": ts(5)},              # plan after 3 d  -> failed
        {"Id": oid(3), "OwnerId": U1, "CreatedDate": ts(4)},              # no plan, overdue -> failed
        {"Id": oid(4), "OwnerId": U1, "CreatedDate": ts(0, hours=2)},     # no plan, not due -> pending
    ])
    sf.route("FROM Dispatch_Plan__c", [{"Order__c": oid(1), "first_at": ts(5, hours=-2)},
                                       {"Order__c": oid(2), "first_at": ts(2)}])
    r = rule(check={"type": "timing", "child_object": "Dispatch_Plan__c", "child_lookup_field": "Order__c",
                    "within_days": 1})
    res = cr.evaluate_rule(sf, r, [U1], Window.last_days(30))[U1]
    assert (res["passed"], res["failed"], res["pending"]) == (1, 2, 1)
    assert res["compliance_pct"] == 33.3 and res["verdict"] == "not met"
    assert "MIN(CreatedDate) first_at" in sf.calls[1]


def test_timing_on_date_field_and_date_typed_window():
    sf = org()
    sf.route("FROM Order WHERE", [
        {"Id": oid(1), "OwnerId": U1, "EffectiveDate": "2026-12-01", "ActivatedDate": "2026-12-03T10:00:00.000+0000"},
        {"Id": oid(2), "OwnerId": U1, "EffectiveDate": "2026-12-01", "ActivatedDate": "2026-12-20T10:00:00.000+0000"},
    ])
    r = rule(date_field="EffectiveDate", check={"type": "timing", "field": "ActivatedDate", "within_days": 7})
    res = cr.evaluate_rule(sf, r, [U1], W)[U1]
    assert (res["passed"], res["failed"]) == (1, 1)
    assert f"EffectiveDate >= {W.sd}" in sf.calls[0]  # date literal, not date-time


def test_timing_on_lookup_field_uses_field_history():
    sf = org()
    sf.route("FROM Order WHERE", [
        {"Id": oid(1), "OwnerId": U1, "CreatedDate": ts(5), "Dispatch_Plan__c": "a01A00000000001AAA"},  # set by edit
        {"Id": oid(2), "OwnerId": U1, "CreatedDate": ts(5), "Dispatch_Plan__c": "a01A00000000002AAA"},  # set on create
        {"Id": oid(3), "OwnerId": U1, "CreatedDate": ts(5), "Dispatch_Plan__c": None},
    ])
    sf.route("FROM OrderHistory", [{"OrderId": oid(1), "first_at": ts(1)}])
    r = rule(check={"type": "timing", "field": "Dispatch_Plan__c", "within_hours": 24})
    assert r.history == ("OrderHistory", "OrderId")
    res = cr.evaluate_rule(sf, r, [U1], W)[U1]
    assert (res["passed"], res["failed"]) == (1, 2) and res["failed_record_ids"] == [oid(1), oid(3)]
    assert "Field = 'Dispatch_Plan__c'" in sf.calls[1]


def test_timing_history_not_readable_is_a_clear_error():
    sf = org()
    del sf.describes["OrderHistory"]
    with pytest.raises(cr.RuleError, match="field history"):
        cr.validate_rule(cr._Describer(sf), {"id": "x", "object": "Order",
                                             "check": {"type": "timing", "field": "PoNumber", "within_days": 1}})


@pytest.mark.parametrize("check, passed", [
    ({"field": "Status", "operator": "equals", "value": "activated"}, 1),
    ({"field": "Status", "operator": "in", "values": ["Draft", "Activated"]}, 2),
    ({"field": "Status", "operator": "not_in", "values": ["Draft"]}, 2),
    ({"field": "TotalAmount", "operator": "gt", "value": 100}, 1),
    ({"field": "TotalAmount", "operator": "lte", "value": 100}, 1),
])
def test_value_rule_operators(check, passed):
    sf = org()
    sf.route("FROM Order WHERE", [
        {"Id": oid(1), "OwnerId": U1, "CreatedDate": ts(1), "Status": "Activated", "TotalAmount": 500},
        {"Id": oid(2), "OwnerId": U1, "CreatedDate": ts(1), "Status": "Draft", "TotalAmount": 50},
        {"Id": oid(3), "OwnerId": U1, "CreatedDate": ts(1), "Status": None, "TotalAmount": None},
    ])
    r = rule(check={"type": "value_rule"} | check)
    assert cr.evaluate_rule(sf, r, [U1], W)[U1]["passed"] == passed


def test_failed_ids_capped_at_20_and_no_record_contents():
    sf = org()
    sf.route("FROM Order WHERE", [{"Id": oid(i), "OwnerId": U1, "CreatedDate": ts(1), "PoNumber": None}
                                  for i in range(30)])
    res = cr.evaluate_rule(sf, rule(check={"type": "required_field", "field": "PoNumber"}), [U1], W)[U1]
    assert len(res["failed_record_ids"]) == 20 and res["failed_ids_not_shown"] == 10
    assert set(res) <= {"records", "passed", "failed", "pending", "compliance_pct", "target_pct", "verdict",
                        "failed_record_ids", "failed_ids_not_shown"}


def test_no_records_verdict_and_team_combine():
    sf = org()
    r = rule(check={"type": "required_field", "field": "PoNumber"})
    res = cr.evaluate_rule(sf, r, [U1, U2], W)
    assert res[U1]["verdict"] == "no records" and res[U1]["compliance_pct"] is None
    total = cr.combine([res[U1], {"available": False, "reason": "x"}], 100)
    assert total["records"] == 0


# ------------------------------------------------------------------ rules.yaml store and approval

def test_rules_folder_defaults_to_documents_and_writes_only_there(tmp_path, monkeypatch):
    from pathlib import Path

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    default = (tmp_path / "home" / "Documents" / "Sales Usage Coach" / "rules.yaml").resolve()
    monkeypatch.delenv("SALES_COACH_RULES_DIR", raising=False)
    assert rules_store.read_rules({}) == ([], default)               # nothing there yet, nothing created
    assert not default.parent.exists()
    monkeypatch.setenv("SALES_COACH_RULES_DIR", "${user_config.rules_dir}")  # optional field left empty
    assert rules_store.write_rules({}, [{"id": "d", "object": "Order"}]) == default
    monkeypatch.setenv("SALES_COACH_RULES_DIR", str(tmp_path / "rules"))
    path = rules_store.write_rules({}, [{"id": "a", "object": "Order"}])
    assert path == (tmp_path / "rules" / "rules.yaml").resolve()
    assert sorted(p.name for p in (tmp_path / "rules").iterdir()) == ["rules.yaml"]  # temp file cleaned up
    assert rules_store.read_rules({})[0] == [{"id": "a", "object": "Order"}]
    (tmp_path / "rules" / "rules.yaml").write_text("rules: [unclosed", encoding="utf-8")
    with pytest.raises(ConfigError, match="YAML"):
        rules_store.read_rules({})


def test_approve_adds_suggestion_enables_existing_and_rejects_unknown(tmp_path, monkeypatch):
    monkeypatch.setenv("SALES_COACH_RULES_DIR", str(tmp_path))
    rules_store.write_rules({}, [{"id": "po_needed", "object": "Order", "enabled": False, "source": "manual",
                                  "check": {"type": "required_field", "field": "PoNumber"}}])
    sugg = {"order_has_dispatch_plan": {
        "id": "order_has_dispatch_plan", "object": "Order", "enabled": False, "source": "discovered", "target_pct": 100,
        "check": {"type": "timing", "child_object": "Dispatch_Plan__c", "child_lookup_field": "Order__c", "within_days": 1}}}
    out = cr.approve(org(), {}, ["order_has_dispatch_plan", "po_needed", "made_up"], sugg,
                     {"order_has_dispatch_plan": {"within_hours": 12, "target_pct": 95}},
                     rules_store.write_rules, "2026-12-11")
    assert [a["id"] for a in out["approved"]] == ["order_has_dispatch_plan", "po_needed"]
    assert out["not_approved"][0]["id"] == "made_up"
    saved = {r["id"]: r for r in rules_store.read_rules({})[0]}
    new = saved["order_has_dispatch_plan"]
    assert new["enabled"] is True and new["source"] == "discovered" and new["target_pct"] == 95
    assert new["check"]["within_hours"] == 12 and "within_days" not in new["check"]
    assert saved["po_needed"]["enabled"] is True and saved["po_needed"]["approved_on"] == "2026-12-11"


def test_approve_validates_and_writes_nothing_when_invalid(tmp_path, monkeypatch):
    monkeypatch.setenv("SALES_COACH_RULES_DIR", str(tmp_path))
    out = cr.approve(org(), {}, ["pdf_rule"], {},
                     {"pdf_rule": {"object": "Booking__c", "source": "pdf", "check": "related_record"}},
                     rules_store.write_rules, "2026-12-11")
    assert out["approved"] == [] and "not readable" in out["not_approved"][0]["error"]
    assert not (tmp_path / "rules.yaml").exists()
    out = cr.approve(org(), {}, ["pdf_rule"], {},
                     {"pdf_rule": {"object": "Order", "source": "pdf", "enabled": False,
                                   "check": {"type": "required_field", "field": "PoNumber"}}},
                     rules_store.write_rules, "2026-12-11")
    assert out["approved"] == [{"id": "pdf_rule", "action": "added", "enabled": False, "source": "pdf"}]
    with pytest.raises(ValueError):
        cr.approve(org(), {}, [], {}, None, rules_store.write_rules, "x")


# ------------------------------------------------------------------ discovery and suggestions

BOOK_ORDER_META = {
    "start": {"object": "Order", "triggerType": "RecordAfterSave", "recordTriggerType": "Update",
              "filters": [{"field": "Status", "operator": "EqualTo", "value": {"stringValue": "Activated"}}]},
    "recordCreates": [{"name": "Create_Plan", "object": "Dispatch_Plan__c",
                       "inputAssignments": [{"field": "Order__c", "value": {"elementReference": "$Record.Id"}},
                                            {"field": "Carrier__c", "value": {"stringValue": "SECRET CARRIER NOTE"}}]}],
    "recordUpdates": [{"inputReference": "$Record", "inputAssignments": [{"field": "PoNumber"}]}],
}


def discovery_org():
    sf = org()
    sf.tooling(r"FROM Flow WHERE Status = 'Active'", [
        {"Id": "301A00000000001AAA", "MasterLabel": "Book Order", "ProcessType": "AutoLaunchedFlow",
         "Definition": {"DeveloperName": "Book_Order"}},
        {"Id": "301A00000000002AAA", "MasterLabel": "Case Router", "ProcessType": "AutoLaunchedFlow",
         "Definition": {"DeveloperName": "Case_Router"}},
    ])
    sf.tooling(r"FROM Flow WHERE Id = '301A00000000001AAA'", [{"Id": "301A00000000001AAA", "Metadata": BOOK_ORDER_META}])
    sf.tooling(r"FROM Flow WHERE Id = '301A00000000002AAA'", [{"Id": "301A00000000002AAA", "Metadata": {
        "start": {"object": "Case", "triggerType": "RecordAfterSave", "recordTriggerType": "Create"}}}])
    sf.tooling(r"FROM ValidationRule WHERE Active", [
        {"Id": "03dA00000000001AAA", "ValidationName": "PO_Required_On_Activation", "ErrorMessage": "Enter a PO number.",
         "ErrorDisplayField": "PoNumber", "EntityDefinition": {"QualifiedApiName": "Order"}},
    ])
    sf.tooling(r"FROM ValidationRule WHERE Id", [{"Metadata": {
        "errorConditionFormula": "AND(ISPICKVAL(Status, 'Activated'), ISBLANK(PoNumber))"}}])
    return sf


def test_discover_business_process_reads_metadata_only():
    sf = discovery_org()
    out = disc.discover(sf, ["Order", "Lead"])
    assert out["objects_scanned"] == ["Dispatch_Plan__c", "Order"]
    assert "Lead not found or not readable" in out["notes"][0]
    order = next(o for o in out["objects"] if o["object"] == "Order")
    assert order["status_fields"]["Status"] == ["Draft", "Activated"]
    assert "EffectiveDate" in order["required_fields"] and "AccountId" in order["required_fields"]
    plan = next(o for o in out["objects"] if o["object"] == "Dispatch_Plan__c")
    assert {"field": "Order__c", "to": ["Order"], "type": "lookup"} in plan["relationships"]
    flows = out["flows"]["active_flows"]
    assert [fl["name"] for fl in flows] == ["Book Order"] and out["flows"]["flows_not_touching_these_objects"] == 1
    book = flows[0]
    assert book["type"] == "record-triggered" and book["trigger_condition"] == "Status EqualTo Activated"
    assert book["creates"] == [{"object": "Dispatch_Plan__c", "fields": ["Carrier__c", "Order__c"]}]
    assert book["updates"] == [{"object": "Order", "fields": ["PoNumber"]}]
    vr = out["validation_rules"]["active_validation_rules"][0]
    assert vr["formula_summary"]["requires"] == {"field": "PoNumber", "when": {"field": "Status", "equals": "Activated"}}
    assert "SECRET CARRIER NOTE" not in repr(out)            # assignment values are never returned
    assert all(q.lstrip().upper().startswith("SELECT") for q in sf.tooling_calls)
    assert sf.calls == []                                   # discovery reads no records


def test_discovery_without_setup_permission_degrades():
    from sales_usage_coach.sf import SalesforceAccessError

    sf = org()
    sf.tooling("FROM Flow", SalesforceAccessError("needs View Setup and Configuration", "INSUFFICIENT_ACCESS"))
    sf.tooling("FROM ValidationRule", SalesforceAccessError("needs View Setup and Configuration", "INSUFFICIENT_ACCESS"))
    out = disc.discover(sf, ["Order"])
    assert out["flows"]["available"] is False and "View Setup" in out["flows"]["reason"]
    assert out["objects_scanned"]


def test_suggest_rules_from_flow_and_validation_rule():
    out = disc.suggest(disc.discover(discovery_org(), ["Order"]))
    by_id = {s["id"]: s for s in out["suggestions"]}
    plan = by_id["order_has_dispatch_plan"]
    assert plan["rule"]["enabled"] is False and plan["rule"]["source"] == "discovered"
    assert plan["rule"]["check"] == {"type": "timing", "child_object": "Dispatch_Plan__c",
                                     "child_lookup_field": "Order__c", "within_days": 1}
    assert plan["rule"]["filter"] == {"field": "Status", "equals": "Activated"}
    assert plan["evidence"]["flow"] == "Book Order" and "Book Order" in plan["explanation"]
    po = by_id["order_ponumber_when_activated"]
    assert po["rule"]["check"] == {"type": "required_field", "field": "PoNumber"}
    assert po["evidence"]["validation_rule"] == "PO_Required_On_Activation"
    assert "Nothing is enabled" in out["note"]


def test_screen_flow_fields_become_evidence_of_flow_use():
    sf = org()
    sf.tooling(r"FROM Flow WHERE Status", [{"Id": "301A00000000003AAA", "MasterLabel": "New Dispatch",
                                            "ProcessType": "Flow", "Definition": {"DeveloperName": "New_Dispatch"}}])
    sf.tooling(r"FROM Flow WHERE Id", [{"Metadata": {"screens": [{"name": "s1"}], "recordCreates": [
        {"object": "Dispatch_Plan__c", "inputAssignments": [{"field": "Carrier__c"}, {"field": "Order__c"}]}]}}])
    out = disc.suggest(disc.discover(sf, ["Order"]))
    s = next(x for x in out["suggestions"] if x["rule"]["object"] == "Dispatch_Plan__c")
    assert s["rule"]["owner_field"] == "CreatedById" and s["rule"]["check"]["type"] == "required_field"
    assert "outside the flow" in s["explanation"]


# ------------------------------------------------------------------ through the Coach

@pytest.fixture
def rules_coach(config_file, tmp_path, monkeypatch):
    from test_service import build_org

    from sales_usage_coach.service import Coach

    sf = build_org()
    sf.describes = org().describes
    sf.route("FROM Order WHERE", lambda q: [
        {"Id": oid(1), "OwnerId": U1, "CreatedDate": ts(2), "PoNumber": None},
        {"Id": oid(2), "OwnerId": U1, "CreatedDate": ts(2), "PoNumber": "PO"},
        {"Id": oid(3), "OwnerId": U2, "CreatedDate": ts(2), "PoNumber": "PO"},
    ] if ts(60)[:4] in q else [])
    rules_dir = tmp_path / "my rules"
    monkeypatch.setenv("SALES_COACH_RULES_DIR", str(rules_dir))
    monkeypatch.delenv("SALES_COACH_PRACTICES_FILE", raising=False)
    rules_store.write_rules({}, [
        {"id": "po_on_orders", "name": "Orders have a PO number", "object": "Order", "enabled": True,
         "source": "pdf", "check": {"type": "required_field", "field": "PoNumber"}},
        {"id": "off_rule", "object": "Order", "check": "related_record" if False else
         {"type": "related_record", "child_object": "OrderItem", "child_lookup_field": "OrderId"}},
    ])
    coach = Coach(client_factory=lambda cfg: sf)
    coach.org = sf
    return coach


def test_check_custom_rules_team_and_user(rules_coach):
    team = rules_coach.check_custom_rules(days=30)
    assert [r["id"] for r in team["results"]] == ["po_on_orders"]              # disabled rule not run
    res = team["results"][0]
    assert res["team"]["records"] == 3 and res["team"]["compliance_pct"] == 66.7 and res["team"]["verdict"] == "not met"
    assert res["team"]["failed_record_ids"] == [oid(1)]
    assert res["by_user"][0]["rep"] == "Alice Able" and res["by_user"][0]["compliance_pct"] == 50.0
    one = rules_coach.check_custom_rules("bob@x.com", 30)
    assert one["results"][0]["result"]["verdict"] == "met"
    with pytest.raises(ValueError, match="Unknown custom rule"):
        rules_coach.check_custom_rules(rule_id="nope")


def test_rules_in_evaluate_rep_team_summary_and_standard(rules_coach, monkeypatch):
    ev = rules_coach.evaluate_rep("alice@x.com", 30)
    cr_res = ev["metrics"]["custom_rules"]["po_on_orders"]
    assert cr_res["verdict"] == "not met" and cr_res["basis"] == "custom rule (pdf)"
    srcs = [s["source"] for s in ev["standard"]["sources"]]
    assert srcs == ["playbook default targets", "custom rules"]
    assert ev["standard"]["custom_rules"]["enabled_rules"][0]["name"] == "Orders have a PO number"
    team = rules_coach.team_summary(30)
    assert "po_on_orders_pct" in team["columns"] and "rules_not_met" in team["columns"]
    monkeypatch.setenv("MASK_NAMES", "true")
    masked = rules_coach.check_custom_rules(days=30)
    assert all(u["rep"].startswith("Rep ") for u in masked["results"][0]["by_user"])


def test_list_rules_and_daily_digest(rules_coach):
    lr = rules_coach.list_rules()
    assert [(r["id"], r["enabled"], r["valid"]) for r in lr["rules"]] == [("po_on_orders", True, True), ("off_rule", False, True)]
    dg = rules_coach.daily_digest("today")
    assert "rule_failures" in dg["columns"] and dg["notes"][0] == "Day boundaries are UTC."
    with pytest.raises(ValueError):
        rules_coach.daily_digest("2020-01-01")


def test_approve_rules_tool_writes_only_approved_suggestion(rules_coach):
    rules_coach._suggestions = {"order_has_products": {
        "id": "order_has_products", "object": "Order", "enabled": False, "source": "discovered", "target_pct": 100,
        "check": {"type": "related_record", "child_object": "OrderItem", "child_lookup_field": "OrderId"}}}
    out = rules_coach.approve_rules(["order_has_products"])
    assert out["approved"][0]["enabled"] is True
    ids = [r["id"] for r in rules_store.read_rules({})[0]]
    assert ids == ["po_on_orders", "off_rule", "order_has_products"]
    assert rules_coach.org.calls == []          # approval validates with describe() only; reads no records
