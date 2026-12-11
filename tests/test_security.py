"""Read-only guarantees, secret handling, error translation and report writing."""
import logging
import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from simple_salesforce import exceptions as sfe

from sales_usage_coach import reports, sf as sfmod
from sales_usage_coach.settings import ConfigError, RedactSecretsFilter
from sales_usage_coach.sf import AuthError, ReadOnlySalesforce, SalesforceAccessError, _token_url, soql_str

SRC = Path(__file__).resolve().parents[1] / "src" / "sales_usage_coach"


def _client(mock):
    return ReadOnlySalesforce(lambda: (mock, "005A00000000001AAA"))


def test_only_select_allowed():
    ro = _client(MagicMock())
    for bad in ("DELETE FROM Lead", "  update x", "INSERT", ""):
        with pytest.raises(ValueError):
            ro.query(bad)


def test_source_has_no_write_calls():
    """No module may call write/Apex APIs; only sf.py touches the raw client, and only via GET-style calls."""
    forbidden = re.compile(
        r"\.(create|upsert|undelete|apexecute|restful|bulk2?|deploy|toolingexecute|insert|submit)\s*\("
        r"|session\.(post|patch|put|delete|request)\(|method\s*=\s*['\"](POST|PATCH|PUT|DELETE)",
        re.I,
    )
    for path in SRC.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        for i, line in enumerate(text.splitlines(), 1):
            assert not forbidden.search(line), f"{path.name}:{i}: {line.strip()}"
        if path.name != "sf.py":
            assert "from simple_salesforce import Salesforce" not in text, path.name
            assert "requests.post" not in text, path.name
    sf_text = (SRC / "sf.py").read_text(encoding="utf-8")
    # every attribute used on the raw client
    used = set(re.findall(r"self\._client\(\)\.(\w+)", sf_text)) | set(re.findall(r"\bsf\.(\w+)", sf_text))
    used |= {"<sobject>.describe"} if "getattr(self._client(), sobject).describe()" in sf_text else set()
    assert used <= {"query_all", "base_url", "headers", "session", "<sobject>.describe"}, used
    assert "sf.session.get(" in sf_text and len(re.findall(r"requests\.post\(", sf_text)) == 1  # OAuth token only


def test_only_two_modules_write_files():
    """reports.py (on request) and rules_store.py (rules.yaml) are the only file writers, plus
    settings.seed_config_dir, which only runs when SALES_COACH_CONFIG_DIR is set (never by the bundle)."""
    writer = re.compile(r"write_text|write_bytes|os\.replace|mkstemp|open\([^)]*['\"][wa]b?['\"]|\.unlink\(|shutil\.")
    for path in SRC.glob("*.py"):
        if path.name in ("reports.py", "rules_store.py", "settings.py"):
            continue
        text = path.read_text(encoding="utf-8")
        assert not writer.search(text), path.name


def test_tooling_query_is_select_only_and_http_get_only():
    mock = MagicMock()
    mock.base_url = "https://acme.my.salesforce.com/services/data/v62.0/"
    page1 = MagicMock(status_code=200)
    page1.json.return_value = {"done": False, "nextRecordsUrl": "/services/data/v62.0/tooling/query/01gX-2000",
                               "records": [{"attributes": {}, "Id": "301A00000000001AAA"}]}
    page2 = MagicMock(status_code=200)
    page2.json.return_value = {"done": True, "records": [{"Id": "301A00000000002AAA"}]}
    mock.session.get.side_effect = [page1, page2]
    ro = _client(mock)
    with pytest.raises(ValueError):
        ro.tooling_query("DELETE FROM Flow")
    rows = ro.tooling_query("SELECT Id FROM Flow")
    assert [r["Id"] for r in rows] == ["301A00000000001AAA", "301A00000000002AAA"]
    first = mock.session.get.call_args_list[0]
    assert first.args[0].endswith("/tooling/query/") and first.kwargs["params"] == {"q": "SELECT Id FROM Flow"}
    assert not mock.session.post.called and not mock.session.patch.called and not mock.session.delete.called
    bad = MagicMock(status_code=200)
    bad.json.return_value = {"done": False, "nextRecordsUrl": "https://evil.example/x", "records": []}
    mock.session.get.side_effect = [bad]
    with pytest.raises(SalesforceAccessError, match="Unexpected paging URL"):
        ro.tooling_query("SELECT Id FROM Flow")


def test_tooling_permission_error_names_view_setup():
    mock = MagicMock()
    mock.base_url = "https://acme.my.salesforce.com/services/data/v62.0/"
    resp = MagicMock(status_code=403)
    resp.json.return_value = [{"errorCode": "INSUFFICIENT_ACCESS", "message": "no"}]
    mock.session.get.return_value = resp
    with pytest.raises(SalesforceAccessError, match="View Setup and Configuration"):
        _client(mock).tooling_query("SELECT Id FROM ValidationRule")


def test_no_sensitive_fields_queried():
    """Aggregates only: never select bodies, notes, subjects or contact details."""
    banned = re.compile(r"\b(Description|Subject|Body|TextBody|HtmlBody|Email|Phone|MobilePhone|Comments|Title)\b")
    text = "\n".join(p.read_text(encoding="utf-8") for p in SRC.glob("*.py"))
    # every SOQL literal, including f-strings and Tooling API queries split over lines
    for soql in re.findall(r'f?"(?:SELECT|\s*FROM|\s*WHERE)[^"]*"', text):
        assert not banned.search(soql), soql
    assert re.search(r'"SELECT Id, ValidationName', text) and "tooling_query(" in text  # tooling queries are scanned


def test_soql_injection_quoting():
    assert soql_str("O'Brien\\x") == "'O\\'Brien\\\\x'"
    with pytest.raises(ValueError):
        sfmod.id_list(["005' OR Id != '"])
    with pytest.raises(ConfigError):
        sfmod.check_field("Amount FROM User--")


def test_error_translation_gives_permission_hint():
    mock = MagicMock()
    mock.query_all.side_effect = sfe.SalesforceMalformedRequest(
        "url", 400, "Lead", [{"errorCode": "INVALID_TYPE", "message": "sObject type 'Lead' is not supported."}]
    )
    with pytest.raises(SalesforceAccessError) as err:
        _client(mock).query("SELECT Id FROM Lead")
    assert err.value.code == "INVALID_TYPE"
    assert "permission set" in str(err.value) and "Lead" in str(err.value)


def test_expired_session_reconnects_once():
    mock = MagicMock()
    mock.query_all.side_effect = [sfe.SalesforceExpiredSession("u", 401, "x", "expired"), {"records": [{"attributes": {}, "Id": "1"}]}]
    connects = []

    def connector():
        connects.append(1)
        return mock, "005A00000000001AAA"

    ro = ReadOnlySalesforce(connector)
    assert ro.query("SELECT Id FROM Lead") == [{"Id": "1"}]
    assert len(connects) == 2


def test_identity_must_match_integration_user():
    mock = MagicMock()
    mock.query_all.return_value = {"records": [{"Username": "someone.else@x.com"}]}
    ro = ReadOnlySalesforce(lambda: (mock, "005A00000000001AAA"), expected_username="integration@x.com")
    with pytest.raises(AuthError, match="does not match"):
        ro.query("SELECT Id FROM Lead")


def test_missing_credentials_message_has_no_secret(monkeypatch):
    monkeypatch.delenv("SF_CLIENT_ID", raising=False)
    monkeypatch.setenv("SF_CLIENT_SECRET", "supersecretvalue")
    monkeypatch.setattr(sfmod, "get_secret", lambda n: None if n == "SF_CLIENT_ID" else "supersecretvalue")
    with pytest.raises(ConfigError) as err:
        sfmod.connect_client_credentials("62.0")
    assert "SF_CLIENT_ID" in str(err.value) and "supersecretvalue" not in str(err.value)


def test_login_failure_message_has_no_secret(monkeypatch):
    monkeypatch.setattr(sfmod, "get_secret", lambda n: {"SF_CLIENT_ID": "cid123456", "SF_CLIENT_SECRET": "sekret123456"}[n])
    monkeypatch.setenv("SF_DOMAIN", "login")
    resp = MagicMock(status_code=400)
    resp.json.return_value = {"error": "invalid_grant", "error_description": "request not supported on this domain"}
    monkeypatch.setattr(sfmod.requests, "post", lambda *a, **k: resp)
    with pytest.raises(AuthError) as err:
        sfmod.connect_client_credentials("62.0")
    assert "My Domain" in str(err.value)
    assert "sekret123456" not in str(err.value) and "cid123456" not in str(err.value)


def test_token_url():
    assert _token_url("acme.my") == "https://acme.my.salesforce.com/services/oauth2/token"
    assert _token_url("acme--uat.sandbox.my") == "https://acme--uat.sandbox.my.salesforce.com/services/oauth2/token"
    assert _token_url("login") == "https://login.salesforce.com/services/oauth2/token"
    with pytest.raises(ConfigError):
        _token_url("http://acme.my.salesforce.com")


def test_redaction_filter():
    f = RedactSecretsFilter(["tok_ABCDEF123"])
    rec = logging.LogRecord("x", logging.INFO, "", 0, "token=%s", ("tok_ABCDEF123",), None)
    f.filter(rec)
    assert rec.getMessage() == "token=***"


def test_event_log_id_validated():
    ro = _client(MagicMock())
    with pytest.raises(ValueError):
        ro.download_event_log("../../sobjects/User")


# ------------------------------------------------------------------ reports

def test_report_disabled_without_folder():
    with pytest.raises(ConfigError, match="disabled"):
        reports.save_report({"reports": {"output_dir": ""}}, "a", "x")


def test_report_written_and_sanitised(tmp_path):
    cfg = {"reports": {"output_dir": str(tmp_path / "out")}}
    res = reports.save_report(cfg, "Team review Dec", "# Hi")
    assert Path(res["saved"]).read_text(encoding="utf-8") == "# Hi"
    assert res["saved"].endswith("Team review Dec.md")
    for bad in ("../evil", "..\\evil", "/etc/passwd", "a/b"):
        with pytest.raises(ValueError):
            reports.save_report(cfg, bad, "x")
    with pytest.raises(FileExistsError):
        reports.save_report(cfg, "Team review Dec", "again")
    reports.save_report(cfg, "Team review Dec", "again", overwrite=True)


def test_reserved_report_names_rejected(tmp_path):
    cfg = {"reports": {"output_dir": str(tmp_path)}}
    for bad in ("CON", "nul.md", "COM1", "report."):
        with pytest.raises(ValueError):
            reports.save_report(cfg, bad, "x")


def test_sf_username_required(monkeypatch):
    monkeypatch.delenv("SF_USERNAME", raising=False)
    with pytest.raises(ConfigError, match="SF_USERNAME"):
        sfmod.build_client({"salesforce": {"api_version": "62.0"}})


# ------------------------------------------------------------------ bundle settings

def test_env_treats_blank_and_unfilled_placeholders_as_unset(monkeypatch):
    from sales_usage_coach.settings import env

    monkeypatch.setenv("X_A", "${user_config.reports_dir}")
    monkeypatch.setenv("X_B", "   ")
    monkeypatch.setenv("X_C", " value ")
    assert env("X_A") is None and env("X_B") is None and env("X_C") == "value"


def test_config_dir_resolution_and_seeding(tmp_path, monkeypatch):
    from sales_usage_coach import settings

    defaults = tmp_path / "defaults"
    defaults.mkdir()
    (defaults / "config.yaml").write_text("period_days: 30\n", encoding="utf-8")
    (defaults / "playbooks.yaml").write_text("roles: {}\n", encoding="utf-8")
    cfg_dir = tmp_path / "My Config"
    monkeypatch.delenv("SALES_COACH_CONFIG", raising=False)
    monkeypatch.setenv("SALES_COACH_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("SALES_COACH_DEFAULTS_DIR", str(defaults))
    assert settings.config_path() == cfg_dir / "config.yaml"
    assert len(settings.seed_config_dir()) == 2
    (cfg_dir / "config.yaml").write_text("period_days: 7\n", encoding="utf-8")
    assert settings.seed_config_dir() == []                      # never overwrites edits
    assert (cfg_dir / "config.yaml").read_text(encoding="utf-8") == "period_days: 7\n"
    monkeypatch.setenv("SALES_COACH_CONFIG_DIR", "${user_config.config_dir}")
    assert settings.config_path() == settings.PROJECT_ROOT / "config.yaml"
    assert settings.seed_config_dir() == []


def test_settings_form_lists_override_config(config_file, monkeypatch):
    from sales_usage_coach.settings import load_config

    monkeypatch.setenv("SALES_COACH_PROFILES", " Sales User , Inside Sales ,")
    monkeypatch.setenv("SALES_COACH_ROLES", "${user_config.sales_roles}")   # left blank in the form
    monkeypatch.setenv("SALES_COACH_RENEWAL_TYPES", "Renewal - Annual")
    cfg = load_config()
    assert cfg["scope"]["profiles"] == ["Sales User", "Inside Sales"]
    assert cfg["scope"]["roles"] == []                                      # from config.yaml
    assert cfg["opportunity"]["renewal_types"] == ["Renewal - Annual"]
    assert cfg["leads"]["closed_statuses"] == ["Closed - Not Converted"]


def test_no_config_dir_uses_bundled_defaults_and_creates_nothing(tmp_path, monkeypatch):
    from sales_usage_coach import settings

    for var in ("SALES_COACH_CONFIG", "SALES_COACH_CONFIG_DIR"):
        monkeypatch.delenv(var, raising=False)
    assert settings.config_path() == settings.PROJECT_ROOT / "config.yaml"
    assert settings.seed_config_dir() == []
    cfg = settings.load_config()
    assert settings.load_playbooks(cfg)["roles"]


def test_single_team_field_sets_profiles_and_roles(config_file, monkeypatch):
    from pathlib import Path as P

    from sales_usage_coach.settings import load_config

    monkeypatch.setenv("SALES_COACH_TEAM", "EMEA SDR, Sales User")
    monkeypatch.setenv("SALES_COACH_REPORTS_DIR", "${HOME}/Documents/Sales Usage Coach Reports")
    cfg = load_config()
    assert "EMEA SDR" in cfg["scope"]["roles"] and "EMEA SDR" in cfg["scope"]["profiles"]
    assert "Sales User" in cfg["scope"]["profiles"]
    assert cfg["reports"]["output_dir"] == str(P.home()) + "/Documents/Sales Usage Coach Reports"


def test_bundle_never_enables_config_seeding():
    import json

    env = json.loads((SRC.parents[1] / "manifest.json").read_text(encoding="utf-8"))["server"]["mcp_config"]["env"]
    assert "SALES_COACH_CONFIG_DIR" not in env
