import copy
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]

U1 = "005A00000000001AAA"
U2 = "005A00000000002AAA"
MGR = "005A00000000003AAA"
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


class FakeSF:
    """Stands in for ReadOnlySalesforce. Routes SOQL to canned rows by regex (first match wins)."""

    def __init__(self):
        self.routes: list[tuple[str, object]] = []
        self.calls: list[str] = []
        self.fields: dict[str, set] = {
            "Opportunity": {"Id", "OwnerId", "Amount", "NextStep", "CloseDate", "StageName", "Type"}
        }
        self.picklists: dict[tuple, list] = {("Opportunity", "Type"): ["New Customer", "Renewal", "Upsell"]}
        self.logs: dict[str, str] = {}
        self.describes: dict[str, dict] = {}
        self.tooling_routes: list[tuple[str, object]] = []
        self.tooling_calls: list[str] = []

    def route(self, pattern: str, result):
        self.routes.append((pattern, result))
        return self

    def query(self, soql: str):
        assert re.match(r"^\s*SELECT\s", soql, re.I), soql
        self.calls.append(soql)
        for pattern, result in self.routes:
            if re.search(pattern, soql, re.I | re.S):
                if isinstance(result, Exception):
                    raise result
                return copy.deepcopy(result(soql) if callable(result) else result)
        return []

    # describe(): objects in self.describes; anything else is "not readable"
    def describe(self, sobject):
        from sales_usage_coach.sf import SalesforceAccessError

        if sobject not in self.describes:
            raise SalesforceAccessError(f"Salesforce refused describe of {sobject}: NOT_FOUND", "NOT_FOUND")
        return self.describes[sobject]

    def describe_global(self):
        return [{"name": n, "queryable": True, "custom": n.endswith("__c")} for n in self.describes]

    def tooling_query(self, soql: str):
        assert re.match(r"^\s*SELECT\s", soql, re.I), soql
        self.tooling_calls.append(soql)
        for pattern, result in self.tooling_routes:
            if re.search(pattern, soql, re.I | re.S):
                if isinstance(result, Exception):
                    raise result
                return copy.deepcopy(result(soql) if callable(result) else result)
        return []

    def tooling(self, pattern: str, result):
        self.tooling_routes.append((pattern, result))
        return self

    def field_names(self, sobject):
        return self.fields.get(sobject, set())

    def picklist_values(self, sobject, field):
        return self.picklists.get((sobject, field), [])

    def download_event_log(self, log_id):
        return self.logs[log_id]


@pytest.fixture
def fake_sf():
    return FakeSF()


@pytest.fixture
def cfg():
    from sales_usage_coach.settings import DEFAULT_CONFIG, _deep_merge

    c = _deep_merge(DEFAULT_CONFIG, yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")))
    c["scope"]["profiles"] = ["Sales User"]
    c["opportunity"]["renewal_types"] = ["Renewal"]
    c["opportunity"]["upsell_types"] = ["Upsell"]
    c["_dir"] = str(ROOT)
    return c


@pytest.fixture
def playbooks():
    return yaml.safe_load((ROOT / "tests" / "fixtures" / "playbooks_with_targets.yaml").read_text(encoding="utf-8"))


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    """A temp config.yaml pointing at the repo playbooks, wired via SALES_COACH_CONFIG."""
    data = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    data["scope"]["profiles"] = ["Sales User", "Sales Manager"]
    data["playbooks_file"] = str(ROOT / "tests" / "fixtures" / "playbooks_with_targets.yaml")
    data["opportunity"]["renewal_types"] = ["Renewal"]
    data["opportunity"]["upsell_types"] = ["Upsell"]
    data["reports"]["output_dir"] = str(tmp_path / "reports")
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv("SALES_COACH_CONFIG", str(path))
    monkeypatch.delenv("MASK_NAMES", raising=False)
    monkeypatch.delenv("SALES_COACH_REPORTS_DIR", raising=False)
    return path


@pytest.fixture(autouse=True)
def _isolated_rules_folder(tmp_path_factory, monkeypatch):
    """Never touch the real Documents\\Sales Usage Coach\\rules.yaml during tests."""
    monkeypatch.setenv("SALES_COACH_RULES_DIR", str(tmp_path_factory.mktemp("rules")))
