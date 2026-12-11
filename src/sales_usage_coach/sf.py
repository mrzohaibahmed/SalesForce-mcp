"""Read-only Salesforce access.

Everything in this package talks to Salesforce through ReadOnlySalesforce, which exposes only
SOQL SELECT queries (REST and Tooling API), describe calls and EventLogFile downloads (all HTTP GET). The underlying
simple_salesforce client is kept private so no create/update/delete/Apex call is reachable.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Any, Callable

import requests

from .settings import REDACTOR, ConfigError, env, get_secret

log = logging.getLogger(__name__)

ID_RE = re.compile(r"^[a-zA-Z0-9]{15}([a-zA-Z0-9]{3})?$")
FIELD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)?$")
EVENT_LOG_ID_RE = re.compile(r"^0AT[a-zA-Z0-9]{12}([a-zA-Z0-9]{3})?$")
NEXT_TOOLING_RE = re.compile(r"^/services/data/v\d+\.\d+/tooling/query/[A-Za-z0-9-]+$")
MAX_TOOLING_PAGES = 50


class AuthError(Exception):
    """Could not authenticate. Message never contains secrets."""


class SalesforceAccessError(Exception):
    """A query failed; message explains which object/permission is likely missing."""

    def __init__(self, message: str, code: str = ""):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- SOQL helpers

def soql_str(value: str) -> str:
    """Quote a string literal for SOQL."""
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


def soql_list(values) -> str:
    return "(" + ",".join(soql_str(v) for v in values) + ")"


def id_list(ids) -> str:
    ids = list(ids)
    for i in ids:
        if not ID_RE.match(str(i)):
            raise ValueError(f"Invalid Salesforce Id: {i!r}")
    return "(" + ",".join(f"'{i}'" for i in ids) + ")"


def check_field(name: str) -> str:
    if not FIELD_RE.match(name):
        raise ConfigError(f"Invalid field name in config: {name!r}")
    return name


def chunks(items, size: int = 200):
    items = list(items)
    for i in range(0, len(items), size):
        yield items[i : i + size]


# ---------------------------------------------------------------- errors

_HINTS = {
    "INVALID_TYPE": "the object is not available to the integration user. Grant Read on it in the "
    "permission set (see README 'Minimum permissions'), or the feature is not enabled in this org.",
    "INVALID_FIELD": "a field is not visible to the integration user. Check field-level security in "
    "the permission set, or remove the field from config.yaml.",
    "INSUFFICIENT_ACCESS": "the integration user lacks a required permission (see README).",
    "INSUFFICIENT_ACCESS_OR_READONLY": "the integration user lacks a required permission (see README).",
    "API_DISABLED_FOR_ORG": "API access is not enabled for this org or user ('API Enabled' permission).",
    "REQUEST_LIMIT_EXCEEDED": "the org's daily API request limit has been reached; try again later.",
    "MALFORMED_QUERY": "the query was rejected (often a field or object name in config.yaml).",
}


def _object_from_soql(soql: str) -> str:
    m = re.search(r"\bFROM\s+(\w+)", soql, re.IGNORECASE)
    return m.group(1) if m else "?"


def translate_error(exc: Exception, context: str) -> SalesforceAccessError:
    from simple_salesforce import exceptions as sfe

    code, detail = "", str(exc)
    content = getattr(exc, "content", None)
    if isinstance(content, list) and content and isinstance(content[0], dict):
        code = content[0].get("errorCode", "") or ""
        detail = content[0].get("message", "") or detail
    if isinstance(exc, sfe.SalesforceExpiredSession):
        code = code or "INVALID_SESSION_ID"
    elif isinstance(exc, sfe.SalesforceRefusedRequest):
        code = code or "INSUFFICIENT_ACCESS"
    hint = _HINTS.get(code, "")
    msg = f"Salesforce refused {context}: {code or type(exc).__name__}: {detail}"
    if hint:
        msg += f" Likely cause: {hint}"
    return SalesforceAccessError(msg, code)


# ---------------------------------------------------------------- connection

def _token_url(domain: str) -> str:
    domain = (domain or "").strip().rstrip("/")
    if not domain:
        raise ConfigError("SF_DOMAIN is not set (use your My Domain, e.g. yourcompany.my).")
    if domain.startswith("http://"):
        raise ConfigError("SF_DOMAIN must use https.")
    if domain.startswith("https://"):
        base = domain
    elif domain.endswith(".salesforce.com"):
        base = f"https://{domain}"
    else:
        base = f"https://{domain}.salesforce.com"
    return f"{base}/services/oauth2/token"


def connect_client_credentials(api_version: str):
    """OAuth 2.0 client-credentials login. Returns (simple_salesforce client, user_id)."""
    from simple_salesforce import Salesforce

    client_id = get_secret("SF_CLIENT_ID")
    client_secret = get_secret("SF_CLIENT_SECRET")
    domain = env("SF_DOMAIN") or ""
    missing = [n for n, v in (("SF_CLIENT_ID", client_id), ("SF_CLIENT_SECRET", client_secret)) if not v]
    if missing:
        raise ConfigError(
            f"Missing {', '.join(missing)}. Set them in .env or the OS keychain (see README)."
        )
    REDACTOR.add(client_id)
    REDACTOR.add(client_secret)
    url = _token_url(domain)
    try:
        resp = requests.post(
            url,
            data={"grant_type": "client_credentials", "client_id": client_id, "client_secret": client_secret},
            timeout=30,
        )
    except requests.RequestException as exc:
        raise AuthError(f"Could not reach Salesforce at {url.split('/services')[0]}: {type(exc).__name__}") from None
    if resp.status_code != 200:
        try:
            body = resp.json()
            desc = f"{body.get('error', '')}: {body.get('error_description', '')}"
        except ValueError:
            desc = f"HTTP {resp.status_code}"
        hint = ""
        if domain.strip() in ("login", "test"):
            hint = " Client credentials needs your My Domain in SF_DOMAIN (e.g. yourcompany.my)."
        raise AuthError(f"Salesforce login failed ({desc}).{hint}")
    data = resp.json()
    token = data.get("access_token", "")
    REDACTOR.add(token)
    user_id = (data.get("id") or "").rstrip("/").split("/")[-1]
    sf = Salesforce(instance_url=data["instance_url"], session_id=token, version=api_version)
    return sf, user_id


# ---------------------------------------------------------------- read-only facade

class ReadOnlySalesforce:
    """The only Salesforce surface the rest of the package can use."""

    def __init__(self, connector: Callable[[], tuple[Any, str]], expected_username: str | None = None):
        self._connector = connector
        self._expected_username = (expected_username or "").strip().lower() or None
        self.__sf = None
        self._describe_cache: dict[str, dict] = {}

    # -- connection
    def _client(self):
        if self.__sf is None:
            sf, user_id = self._connector()
            self.__sf = sf
            self._verify_identity(user_id)
        return self.__sf

    def _verify_identity(self, user_id: str) -> None:
        if not self._expected_username:
            log.warning("SF_USERNAME not set: cannot confirm the session runs as the integration user.")
            return
        if not ID_RE.match(user_id or ""):
            self.__sf = None
            raise AuthError("Salesforce did not return the user id for this session.")
        rows = self.query(f"SELECT Username FROM User WHERE Id = '{user_id}'")
        actual = (rows[0]["Username"] if rows else "").lower()
        if actual != self._expected_username:
            self.__sf = None
            raise AuthError(
                "The Connected App's Run As user does not match SF_USERNAME. "
                "Refusing to continue; check the Connected App's client-credentials 'Run As' user."
            )

    def _reset(self) -> None:
        self.__sf = None

    # -- queries
    def query(self, soql: str) -> list[dict]:
        """Run a SOQL SELECT and return all records (paging handled)."""
        from simple_salesforce import exceptions as sfe

        if not re.match(r"^\s*SELECT\s", soql, re.IGNORECASE):
            raise ValueError("Only SOQL SELECT statements are allowed.")
        for attempt in (1, 2):
            try:
                result = self._client().query_all(soql)
                return [_strip_attributes(r) for r in result.get("records", [])]
            except sfe.SalesforceExpiredSession:
                self._reset()
                if attempt == 2:
                    raise AuthError("Salesforce session expired and re-login failed.") from None
            except sfe.SalesforceError as exc:
                raise translate_error(exc, f"a query on {_object_from_soql(soql)}") from None
        return []

    def describe(self, sobject: str) -> dict:
        from simple_salesforce import exceptions as sfe

        check_field(sobject)
        if sobject not in self._describe_cache:
            try:
                self._describe_cache[sobject] = getattr(self._client(), sobject).describe()
            except sfe.SalesforceError as exc:
                raise translate_error(exc, f"describe of {sobject}") from None
        return self._describe_cache[sobject]

    def _get_json(self, url: str, params: dict | None, context: str) -> dict:
        """HTTP GET on the REST API (the only verb this class uses besides query_all)."""
        for attempt in (1, 2):
            sf = self._client()
            full = url if url.startswith("https://") else f"{sf.base_url}{url}"
            resp = sf.session.get(full, headers=sf.headers, params=params, timeout=120)
            if resp.status_code == 401:
                self._reset()
                if attempt == 2:
                    raise AuthError("Salesforce session expired and re-login failed.")
                continue
            if resp.status_code != 200:
                code, detail = "", f"HTTP {resp.status_code}"
                try:
                    body = resp.json()
                    if isinstance(body, list) and body and isinstance(body[0], dict):
                        code, detail = body[0].get("errorCode", ""), body[0].get("message", detail)
                except ValueError:
                    pass
                if resp.status_code == 403 and not code:
                    code = "INSUFFICIENT_ACCESS"
                msg = f"Salesforce refused {context}: {code or 'error'}: {detail}"
                hint = _HINTS.get(code, "")
                if code in ("INSUFFICIENT_ACCESS", "INSUFFICIENT_ACCESS_OR_READONLY") and "tooling" in context:
                    hint = "the integration user needs 'View Setup and Configuration' for Tooling API reads."
                raise SalesforceAccessError(msg + (f" Likely cause: {hint}" if hint else ""), code)
            return resp.json()
        return {}

    def describe_global(self) -> list[dict]:
        """Object list (name, label, custom, queryable) from GET sobjects/."""
        if "__global__" not in self._describe_cache:
            body = self._get_json("sobjects/", None, "the global describe")
            self._describe_cache["__global__"] = {"sobjects": body.get("sobjects", [])}
        return self._describe_cache["__global__"]["sobjects"]

    def tooling_query(self, soql: str) -> list[dict]:
        """Run a SOQL SELECT on the Tooling API (GET tooling/query), following pages."""
        if not re.match(r"^\s*SELECT\s", soql, re.IGNORECASE):
            raise ValueError("Only SOQL SELECT statements are allowed.")
        context = f"a tooling query on {_object_from_soql(soql)}"
        body = self._get_json("tooling/query/", {"q": soql}, context)
        records = list(body.get("records", []))
        pages = 1
        while not body.get("done", True) and body.get("nextRecordsUrl") and pages < MAX_TOOLING_PAGES:
            nxt = body["nextRecordsUrl"]
            if not NEXT_TOOLING_RE.match(nxt):
                raise SalesforceAccessError(f"Unexpected paging URL from {context}.")
            root = self._client().base_url.split("/services/")[0]
            body = self._get_json(f"{root}{nxt}", None, context)
            records += body.get("records", [])
            pages += 1
        return [_strip_attributes(r) for r in records]

    def field_names(self, sobject: str) -> set[str]:
        return {f["name"] for f in self.describe(sobject).get("fields", [])}

    def picklist_values(self, sobject: str, field: str) -> list[str]:
        for f in self.describe(sobject).get("fields", []):
            if f["name"] == field:
                return [v["value"] for v in f.get("picklistValues", []) if v.get("active", True)]
        return []

    def download_event_log(self, log_id: str) -> str:
        """GET the CSV body of one EventLogFile."""
        if not EVENT_LOG_ID_RE.match(log_id or ""):
            raise ValueError("Invalid EventLogFile id")
        sf = self._client()
        url = f"{sf.base_url}sobjects/EventLogFile/{log_id}/LogFile"
        resp = sf.session.get(url, headers=sf.headers, timeout=120)
        if resp.status_code != 200:
            raise SalesforceAccessError(
                f"Could not download EventLogFile (HTTP {resp.status_code}). "
                "The integration user needs 'View Event Log Files'."
            )
        return resp.text


def _strip_attributes(record: Any) -> Any:
    if isinstance(record, dict):
        return {
            k: _strip_attributes(v) for k, v in record.items() if k != "attributes"
        }
    if isinstance(record, list):
        return [_strip_attributes(v) for v in record]
    return record


def build_client(cfg: dict) -> ReadOnlySalesforce:
    version = str(cfg.get("salesforce", {}).get("api_version", "62.0"))
    username = env("SF_USERNAME") or ""
    if not username:
        raise ConfigError(
            "SF_USERNAME is not set. Set it to the dedicated integration user so the server can "
            "verify it is running as that user (see README)."
        )
    return ReadOnlySalesforce(lambda: connect_client_credentials(version), expected_username=username)
