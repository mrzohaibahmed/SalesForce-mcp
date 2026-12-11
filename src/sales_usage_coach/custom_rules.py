"""Custom rules: generic, read-only compliance checks on any object (Order, Booking__c, ...).

A rule names an object, the field that says which user a record belongs to, the date field
that puts a record in the review window, an optional filter, and one check:

- required_field: a field must be filled
- related_record: at least one child record (e.g. OrderItem via OrderId) must exist
- timing: a field on the record, or the first child record, must be set within
  within_hours / within_days of the record's date field. Date fields are read directly;
  other fields use the object's field history; children use their CreatedDate (or
  child_date_field).
- value_rule: a field must equal / not equal / be in / not in / be greater or less than a value

Rules live in rules.yaml in the user's custom rules folder (see rules_store). Every object and
field is checked with describe() before any query; a rule that does not validate is
reported, not run. Only SELECT queries are issued; results are counts, percentages and the
Ids of failed records. No other record contents leave this module.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field as dc_field
from datetime import date, datetime, time, timedelta, timezone

from .periods import Window, parse_dt, pct, soql_dt
from .rules_store import ID_RE, SOURCES, read_rules
from .settings import ConfigError
from .sf import SalesforceAccessError, chunks, id_list, soql_str

log = logging.getLogger(__name__)

API_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,79}$")
CHECK_TYPES = ("required_field", "related_record", "timing", "value_rule")
OPERATORS = ("equals", "not_equals", "in", "not_in", "gt", "gte", "lt", "lte")
ORDERED_OPS = ("gt", "gte", "lt", "lte")
MAX_FAILED_IDS = 20
DEFAULT_TARGET = 100.0

NUMBER_TYPES = {"double", "currency", "percent", "int", "long"}
DATE_TYPES = {"date"}
DATETIME_TYPES = {"datetime"}
BOOL_TYPES = {"boolean"}
TEXT_TYPES = {"string", "picklist", "textarea", "email", "phone", "url", "id", "reference", "combobox"}
FILTER_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9_]*)\s*(=|!=)\s*(.+?)\s*$")


# ---------------------------------------------------------------- validation


@dataclass
class Rule:
    id: str
    name: str
    description: str
    enabled: bool
    source: str
    target_pct: float
    object: str
    owner_field: str
    date_field: str
    date_is_datetime: bool
    check: str
    where: str = ""                       # SOQL condition from applies_when ("" = all records)
    applies_when: dict | None = None
    field: str | None = None              # required_field / value_rule / timing(field)
    field_type: str | None = None
    child_object: str | None = None       # related_record / timing(child)
    child_lookup_field: str | None = None
    child_date_field: str | None = None
    history: tuple[str, str] | None = None  # timing on a non-date field: (history object, parent field)
    within: timedelta | None = None       # timing
    operator: str | None = None           # value_rule
    values: list = dc_field(default_factory=list)

    def public(self) -> dict:
        out = {"id": self.id, "name": self.name, "description": self.description, "enabled": self.enabled,
               "source": self.source, "object": self.object, "check": self.check,
               "owner_field": self.owner_field, "date_field": self.date_field, "target_pct": self.target_pct}
        if self.field:
            out["field"] = self.field
        if self.child_object:
            out["child_object"] = self.child_object
            out["child_lookup_field"] = self.child_lookup_field
        if self.within is not None:
            hours = self.within.total_seconds() / 3600
            out["within"] = f"{int(hours // 24)} days" if hours % 24 == 0 else f"{hours:g} hours"
        if self.operator:
            out["operator"] = self.operator
            out["value"] = self.values if self.operator in ("in", "not_in") else self.values[0]
        if self.applies_when:
            out["filter"] = self.applies_when
        if self.history:
            out["timing_from"] = f"{self.history[0]} (field history)"
        return out


class RuleError(Exception):
    pass


def _api_name(value, what: str) -> str:
    if not isinstance(value, str) or not API_RE.match(value):
        raise RuleError(f"{what} must be an API name like Order or Booking__c, got {value!r}")
    return value


class _Describer:
    """describe() lookups with clear, user-facing errors."""

    def __init__(self, sf):
        self.sf = sf
        self.cache: dict[str, dict] = {}

    def obj(self, name: str) -> dict:
        if name not in self.cache:
            try:
                d = self.sf.describe(name)
            except (SalesforceAccessError, ConfigError):
                raise RuleError(
                    f"Object {name} not found or not readable by the integration user. "
                    f"Grant Read on {name} in its permission set."
                ) from None
            if d.get("queryable") is False:
                raise RuleError(f"Object {name} cannot be queried.")
            self.cache[name] = {"_obj": d, **{f["name"]: f for f in d.get("fields", [])}}
        return self.cache[name]

    def field(self, obj: str, name: str) -> dict:
        _api_name(name, f"Field on {obj}")
        fields = self.obj(obj)
        if name not in fields or name == "_obj":
            raise RuleError(
                f"Field {obj}.{name} not found or not readable by the integration user. "
                "Check the API name and the field-level security of the integration user's permission set."
            )
        return fields[name]


def _literal(value, ftype: str, where: str) -> str:
    """A SOQL literal for value, typed by the field's describe type."""
    if value is None:
        return "null"
    if ftype in BOOL_TYPES:
        if isinstance(value, bool):
            return "true" if value else "false"
        if str(value).strip().lower() in ("true", "false"):
            return str(value).strip().lower()
        raise RuleError(f"{where}: {value!r} is not true/false")
    if ftype in NUMBER_TYPES:
        try:
            num = float(value)
        except (TypeError, ValueError):
            raise RuleError(f"{where}: {value!r} is not a number") from None
        if num != num or num in (float("inf"), float("-inf")) or isinstance(value, bool):
            raise RuleError(f"{where}: {value!r} is not a number")
        return repr(int(num)) if num.is_integer() else repr(num)
    if ftype in DATE_TYPES:
        try:
            return date.fromisoformat(str(value)).isoformat()
        except ValueError:
            raise RuleError(f"{where}: {value!r} is not a date (YYYY-MM-DD)") from None
    if ftype in DATETIME_TYPES:
        dt = parse_dt(value)
        if dt is None:
            raise RuleError(f"{where}: {value!r} is not a date-time")
        return soql_dt(dt)
    if ftype in TEXT_TYPES:
        return soql_str(value)
    raise RuleError(f"{where}: fields of type {ftype} cannot be compared")


def _coerce(value, ftype: str):
    """Python value for comparisons (record values and rule values alike)."""
    if value is None:
        return None
    if ftype in NUMBER_TYPES:
        return float(value)
    if ftype in DATE_TYPES:
        return date.fromisoformat(str(value)[:10])
    if ftype in DATETIME_TYPES:
        return parse_dt(value)
    if ftype in BOOL_TYPES:
        return value if isinstance(value, bool) else str(value).strip().lower() == "true"
    return str(value)


def _values(spec: dict, op: str, where: str) -> list:
    if op in ("in", "not_in"):
        vals = spec.get("values", spec.get("value"))
        if not isinstance(vals, list) or not vals:
            raise RuleError(f"{where}: '{op}' needs a non-empty list in 'values'")
        return vals
    if "value" not in spec:
        raise RuleError(f"{where}: '{op}' needs 'value'")
    return [spec["value"]]


def _parse_filter(spec):
    """filter: {field: Status, equals: Activated} or the short form "Status = 'Activated'"."""
    if isinstance(spec, str):
        m = FILTER_RE.match(spec)
        if not m:
            raise RuleError("filter text must look like: Status = 'Activated' (or use field/equals/in keys)")
        value = m.group(3)
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        elif value.lower() in ("true", "false"):
            value = value.lower() == "true"
        return {"field": m.group(1), "equals" if m.group(2) == "=" else "not_equals": value}
    return spec


def _applies_when(d: _Describer, obj: str, spec) -> tuple[str, dict]:
    spec = _parse_filter(spec)
    if not isinstance(spec, dict) or "field" not in spec:
        raise RuleError("filter needs 'field' and one of equals / not_equals / in / not_in")
    fname = spec["field"]
    f = d.field(obj, fname)
    ops = [k for k in ("equals", "not_equals", "in", "not_in") if k in spec]
    if len(ops) != 1:
        raise RuleError("filter needs exactly one of equals / not_equals / in / not_in")
    op = ops[0]
    where = f"filter on {obj}.{fname}"
    if op in ("in", "not_in"):
        vals = spec[op]
        if not isinstance(vals, list) or not vals:
            raise RuleError(f"{where}: '{op}' needs a non-empty list")
        lits = ",".join(_literal(v, f["type"], where) for v in vals)
        clause = f"{fname} {'IN' if op == 'in' else 'NOT IN'} ({lits})"
    else:
        lit = _literal(spec[op], f["type"], where)
        clause = f"{fname} {'=' if op == 'equals' else '!='} {lit}"
    return clause, {"field": fname, op: spec[op]}


def _within(spec: dict) -> timedelta:
    hours, days = spec.get("within_hours"), spec.get("within_days")
    if (hours is None) == (days is None):
        raise RuleError("timing needs exactly one of within_hours or within_days")
    try:
        amount = float(hours if hours is not None else days)
    except (TypeError, ValueError):
        raise RuleError("within_hours / within_days must be a number") from None
    if amount <= 0 or amount > 3650:
        raise RuleError("within_hours / within_days must be positive")
    return timedelta(hours=amount) if hours is not None else timedelta(days=amount)


def _child(d: _Describer, parent: str, spec: dict) -> tuple[str, str]:
    child = _api_name(spec.get("child_object"), "child_object")
    lookup = _api_name(spec.get("child_lookup_field"), "child_lookup_field")
    f = d.field(child, lookup)
    if f.get("type") != "reference" or parent not in (f.get("referenceTo") or []):
        raise RuleError(f"{child}.{lookup} is not a lookup to {parent}")
    return child, lookup


def _history(d: _Describer, obj: str, fname: str) -> tuple[str, str]:
    """The field-history object for obj and its lookup to obj."""
    hist, parent = (obj[:-3] + "__History", "ParentId") if obj.endswith("__c") else (obj + "History", obj + "Id")
    try:
        d.obj(hist)
        d.field(hist, parent)
        d.field(hist, "Field")
    except RuleError:
        raise RuleError(
            f"{obj}.{fname} is not a date field, so timing needs its field history, but {hist} is not "
            f"readable. Turn on field history tracking for {obj}.{fname} and grant Read on {obj}."
        ) from None
    return hist, parent


def _target(raw: dict) -> float:
    value = raw.get("target_pct", DEFAULT_TARGET)
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise RuleError("target_pct must be a number from 0 to 100") from None
    if not 0 <= value <= 100:
        raise RuleError("target_pct must be a number from 0 to 100")
    return value


def validate_rule(d: _Describer, raw: dict) -> Rule:
    if not isinstance(raw, dict):
        raise RuleError("each rule must be a mapping with id, object and check")
    rid = raw.get("id")
    if not isinstance(rid, str) or not ID_RE.match(rid):
        raise RuleError("id must be lower_snake_case (letters, digits, underscores; starts with a letter)")
    source = raw.get("source") or "manual"
    if source not in SOURCES:
        raise RuleError(f"source must be one of: {', '.join(SOURCES)}")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise RuleError("enabled must be true or false")
    target = _target(raw)
    obj = _api_name(raw.get("object"), "object")
    d.obj(obj)
    owner = raw.get("owner_field") or "OwnerId"
    of = d.field(obj, owner)
    if of.get("type") != "reference" or "User" not in (of.get("referenceTo") or []):
        raise RuleError(f"owner_field {obj}.{owner} must be a lookup to User (e.g. OwnerId or CreatedById)")
    date_field = raw.get("date_field") or "CreatedDate"
    df = d.field(obj, date_field)
    if df.get("type") not in DATE_TYPES | DATETIME_TYPES:
        raise RuleError(f"date_field {obj}.{date_field} must be a date or date-time field")

    spec = raw.get("check")
    if isinstance(spec, str):
        spec = {"type": spec}
    if not isinstance(spec, dict) or spec.get("type") not in CHECK_TYPES:
        raise RuleError(f"check.type must be one of: {', '.join(CHECK_TYPES)}")
    rule = Rule(
        id=rid,
        name=" ".join(str(raw.get("name") or rid).split())[:120],
        description=" ".join(str(raw.get("description") or "").split())[:500],
        enabled=enabled,
        source=source,
        target_pct=target,
        object=obj,
        owner_field=owner,
        date_field=date_field,
        date_is_datetime=df["type"] in DATETIME_TYPES,
        check=spec["type"],
    )
    flt = raw.get("filter", raw.get("applies_when", spec.get("when")))
    if flt is not None:
        rule.where, rule.applies_when = _applies_when(d, obj, flt)

    if rule.check == "required_field":
        rule.field = _api_name(spec.get("field"), "check.field")
        rule.field_type = d.field(obj, rule.field)["type"]
    elif rule.check == "related_record":
        rule.child_object, rule.child_lookup_field = _child(d, obj, spec)
    elif rule.check == "timing":
        rule.within = _within(spec)
        has_field, has_child = spec.get("field") is not None, spec.get("child_object") is not None
        if has_field == has_child:
            raise RuleError("timing needs either 'field' or 'child_object' + 'child_lookup_field'")
        if has_field:
            rule.field = _api_name(spec["field"], "check.field")
            rule.field_type = d.field(obj, rule.field)["type"]
            if rule.field_type not in DATE_TYPES | DATETIME_TYPES:
                rule.history = _history(d, obj, rule.field)
        else:
            rule.child_object, rule.child_lookup_field = _child(d, obj, spec)
            rule.child_date_field = spec.get("child_date_field") or "CreatedDate"
            cdf = d.field(rule.child_object, rule.child_date_field)
            if cdf.get("type") not in DATE_TYPES | DATETIME_TYPES:
                raise RuleError(f"{rule.child_object}.{rule.child_date_field} must be a date or date-time field")
    elif rule.check == "value_rule":
        rule.field = _api_name(spec.get("field"), "check.field")
        rule.field_type = d.field(obj, rule.field)["type"]
        op = spec.get("operator")
        if op not in OPERATORS:
            raise RuleError(f"check.operator must be one of: {', '.join(OPERATORS)}")
        if op in ORDERED_OPS and rule.field_type not in NUMBER_TYPES | DATE_TYPES | DATETIME_TYPES:
            raise RuleError(f"'{op}' needs a number or date field; {obj}.{rule.field} is {rule.field_type}")
        rule.operator = op
        rule.values = _values(spec, op, f"check on {obj}.{rule.field}")
        for v in rule.values:  # validates the value against the field type
            _literal(v, rule.field_type, f"check on {obj}.{rule.field}")
    return rule


@dataclass
class RuleSet:
    rules: list[Rule]                 # valid rules, enabled or not
    errors: list[dict]                # [{"id", "error"}] for rules that did not validate
    source: str | None                # rules.yaml path shown to the user ("" if none)
    raw: list[dict] = dc_field(default_factory=list)

    @property
    def enabled(self) -> list[Rule]:
        return [r for r in self.rules if r.enabled]

    def get(self, rule_id: str) -> Rule:
        key = (rule_id or "").strip()
        for r in self.rules:
            if r.id == key:
                return r
        bad = next((e for e in self.errors if e["id"] == key), None)
        if bad:
            raise ValueError(f"Custom rule '{key}' is not valid: {bad['error']}")
        known = ", ".join(r.id for r in self.rules) or "none"
        raise ValueError(f"Unknown custom rule '{key}'. Rules in rules.yaml: {known}")

    def summary(self) -> dict:
        """For the PDF comparison: the enabled rules Claude can map document rules to."""
        return {
            "rules_file": self.source,
            "enabled_rules": [{"id": r.id, "name": r.name, "description": r.description} for r in self.enabled],
            "disabled_rules": len(self.rules) - len(self.enabled),
            "invalid_rules": self.errors,
        }


def load_rules(sf, cfg: dict) -> RuleSet:
    """Read rules.yaml and validate every rule with describe(). Bad rules are reported, not fatal."""
    try:
        defs, path = read_rules(cfg)
    except ConfigError as exc:
        return RuleSet([], [{"id": "(rules.yaml)", "error": str(exc)}], None)
    d = _Describer(sf)
    rules, errors, seen = [], [], set()
    for i, raw in enumerate(defs, 1):
        label = raw.get("id") if isinstance(raw, dict) and isinstance(raw.get("id"), str) else f"rule #{i}"
        if label in seen:
            errors.append({"id": label, "error": "duplicate rule id"})
            continue
        seen.add(label)
        try:
            rules.append(validate_rule(d, raw))
        except RuleError as exc:
            errors.append({"id": label, "error": str(exc)})
    for e in errors:
        log.warning("Custom rule %s is invalid: %s", e["id"], e["error"])
    return RuleSet(rules, errors, str(path) if path and path.is_file() else None, list(defs))


# ---------------------------------------------------------------- evaluation


def _as_dt(value, is_datetime: bool) -> datetime | None:
    if value is None:
        return None
    if is_datetime:
        return parse_dt(value)
    try:
        return datetime.combine(date.fromisoformat(str(value)[:10]), time.min, tzinfo=timezone.utc)
    except ValueError:
        return None


def _filled(value, ftype: str | None) -> bool:
    if value is None:
        return False
    if ftype in BOOL_TYPES:
        return value is True
    return str(value).strip() != ""


def _compare(value, op: str, targets: list, ftype: str) -> bool:
    if value is None or (ftype in TEXT_TYPES and str(value).strip() == ""):
        return op in ("not_equals", "not_in")
    v = _coerce(value, ftype)
    ts = [_coerce(t, ftype) for t in targets]
    if ftype in TEXT_TYPES:  # picklist / text comparisons ignore case and outer spaces
        v = str(v).strip().lower()
        ts = [str(t).strip().lower() for t in ts]
    if v is None or None in ts:
        return False
    if op == "equals":
        return v == ts[0]
    if op == "not_equals":
        return v != ts[0]
    if op == "in":
        return v in ts
    if op == "not_in":
        return v not in ts
    t = ts[0]
    return {"gt": v > t, "gte": v >= t, "lt": v < t, "lte": v <= t}[op]


def _parents(sf, rule: Rule, user_ids: list[str], w: Window) -> list[dict]:
    cols = ["Id", rule.owner_field, rule.date_field]
    for extra in (rule.field, "CreatedDate" if rule.history else None):
        if extra and extra not in cols:
            cols.append(extra)
    lo, hi = (w.s, w.e) if rule.date_is_datetime else (w.sd, w.ed)
    rows = []
    for batch in chunks(user_ids, 200):
        soql = (
            f"SELECT {', '.join(cols)} FROM {rule.object} "
            f"WHERE {rule.owner_field} IN {id_list(batch)} "
            f"AND {rule.date_field} >= {lo} AND {rule.date_field} < {hi}"
        )
        if rule.where:
            soql += f" AND {rule.where}"
        rows += sf.query(soql)
    return rows


def _children(sf, rule: Rule, parent_ids: list[str]) -> dict[str, object]:
    """Parent id -> True (child exists), or for timing the earliest child date."""
    found: dict[str, object] = {}
    lk = rule.child_lookup_field
    timing = rule.check == "timing"
    for batch in chunks(parent_ids, 200):
        if timing:
            soql = (f"SELECT {lk}, MIN({rule.child_date_field}) first_at FROM {rule.child_object} "
                    f"WHERE {lk} IN {id_list(batch)} GROUP BY {lk}")
        else:
            soql = f"SELECT {lk} FROM {rule.child_object} WHERE {lk} IN {id_list(batch)} GROUP BY {lk}"
        for row in sf.query(soql):
            pid = row.get(lk)
            if pid:
                found[pid] = row.get("first_at") if timing else True
    return found


def _history_times(sf, rule: Rule, parent_ids: list[str]) -> dict[str, str]:
    """Parent id -> when the field was first changed (from field history)."""
    hist, parent = rule.history
    first: dict[str, str] = {}
    for batch in chunks(parent_ids, 200):
        soql = (f"SELECT {parent}, MIN(CreatedDate) first_at FROM {hist} "
                f"WHERE {parent} IN {id_list(batch)} AND Field = {soql_str(rule.field)} GROUP BY {parent}")
        for row in sf.query(soql):
            if row.get(parent):
                first[row[parent]] = row.get("first_at")
    return first


def _status(rule: Rule, rec: dict, related: dict, now: datetime) -> str:
    if rule.check == "required_field":
        return "passed" if _filled(rec.get(rule.field), rule.field_type) else "failed"
    if rule.check == "related_record":
        return "passed" if rec["Id"] in related else "failed"
    if rule.check == "value_rule":
        return "passed" if _compare(rec.get(rule.field), rule.operator, rule.values, rule.field_type) else "failed"
    # timing
    start = _as_dt(rec.get(rule.date_field), rule.date_is_datetime)
    if start is None:
        return "failed"
    deadline = start + rule.within
    if rule.child_object:
        done = parse_dt(related.get(rec["Id"]))
    elif rule.history:
        if not _filled(rec.get(rule.field), rule.field_type):
            done = None
        elif rec["Id"] in related:
            done = parse_dt(related[rec["Id"]])
        else:  # filled but never changed since: it was set when the record was created
            done = parse_dt(rec.get("CreatedDate"))
    else:
        done = _as_dt(rec.get(rule.field), rule.field_type in DATETIME_TYPES)
    if done is not None:
        return "passed" if done <= deadline else "failed"
    return "pending" if now < deadline else "failed"


def _empty() -> dict:
    return {"records": 0, "passed": 0, "failed": 0, "pending": 0, "_failed_ids": []}


def _finish(stats: dict, target: float) -> dict:
    ids = stats.pop("_failed_ids")
    decided = stats["passed"] + stats["failed"]
    stats["compliance_pct"] = pct(stats["passed"], decided)
    stats["target_pct"] = target
    if not decided:
        stats["verdict"] = "no records"
    else:
        stats["verdict"] = "met" if stats["passed"] * 100 >= target * decided else "not met"
    stats["failed_record_ids"] = ids[:MAX_FAILED_IDS]
    if len(ids) > MAX_FAILED_IDS:
        stats["failed_ids_not_shown"] = len(ids) - MAX_FAILED_IDS
    return stats


def evaluate_rule(sf, rule: Rule, user_ids: list[str], w: Window) -> dict[str, dict]:
    """Per user: records, passed, failed, pending (timing not yet due), compliance, verdict, failed ids."""
    if not user_ids:
        return {}
    out = {uid: _empty() for uid in user_ids}
    parents = _parents(sf, rule, user_ids, w)
    ids = [p["Id"] for p in parents]
    related: dict = {}
    if rule.child_object and ids:
        related = _children(sf, rule, ids)
    elif rule.history and ids:
        related = _history_times(sf, rule, ids)
    for p in parents:
        stats = out.get(p.get(rule.owner_field))
        if stats is None:
            continue
        stats["records"] += 1
        status = _status(rule, p, related, w.now)
        stats[status] += 1
        if status == "failed":
            stats["_failed_ids"].append(p["Id"])
    return {uid: _finish(s, rule.target_pct) for uid, s in out.items()}


def evaluate_rules(sf, rules: list[Rule], user_ids: list[str], w: Window) -> dict[str, dict]:
    """user id -> {rule id -> result}. A rule whose query fails is marked unavailable."""
    out: dict[str, dict] = {uid: {} for uid in user_ids}
    for rule in rules:
        try:
            res = evaluate_rule(sf, rule, user_ids, w)
        except SalesforceAccessError as exc:
            res = {uid: {"available": False, "reason": str(exc)} for uid in user_ids}
        for uid in user_ids:
            out[uid][rule.id] = res.get(uid) or _finish(_empty(), rule.target_pct)
    return out


def combine(results: list[dict], target: float) -> dict:
    """Team total for one rule across users (unavailable users skipped)."""
    total = _empty()
    for r in results:
        if r.get("available") is False:
            continue
        for k in ("records", "passed", "failed", "pending"):
            total[k] += r[k]
        total["_failed_ids"] += r["failed_record_ids"]
    return _finish(total, target)


# ---------------------------------------------------------------- managing rules.yaml

OVERRIDE_KEYS = {"name", "description", "enabled", "source", "object", "owner_field", "date_field", "filter",
                 "target_pct", "check"}
CHECK_OVERRIDE_KEYS = {"type", "field", "child_object", "child_lookup_field", "child_date_field", "within_hours",
                       "within_days", "operator", "value", "values"}


def _apply_override(rule: dict, override) -> dict:
    if override is None:
        return rule
    if not isinstance(override, dict):
        raise RuleError("overrides for a rule must be a mapping of field -> value")
    bad = set(override) - OVERRIDE_KEYS - CHECK_OVERRIDE_KEYS
    if bad:
        raise RuleError(f"unknown override keys: {', '.join(sorted(bad))}")
    out = dict(rule)
    check = dict(out.get("check") or {}) if isinstance(out.get("check"), dict) else {"type": out.get("check")}
    for k, v in override.items():
        if k == "check":
            if isinstance(v, str):
                v = {"type": v}
            if not isinstance(v, dict):
                raise RuleError("check override must be a mapping")
            check |= v
        elif k in CHECK_OVERRIDE_KEYS:
            if k in ("within_hours", "within_days"):  # switching units replaces the other one
                check.pop("within_hours", None)
                check.pop("within_days", None)
            check[k] = v
        else:
            out[k] = v
    out["check"] = check
    return out


def approve(sf, cfg: dict, rule_ids: list[str], suggestions: dict[str, dict], overrides: dict | None,
            write, today: str) -> dict:
    """Add approved suggestions (or enable existing rules) in rules.yaml. Validates before writing.

    rule_ids: ids of suggestions, of rules already in rules.yaml, or of new rules fully given
    in overrides (e.g. a rule taken from the PDF with source: pdf). Approval enables the rule
    unless the override says enabled: false. Nothing is written if no id is valid.
    """
    if not rule_ids:
        raise ValueError("rule_ids is empty: pass the ids the user approved.")
    overrides = overrides or {}
    if not isinstance(overrides, dict):
        raise ValueError("overrides must map rule id -> {field: value}")
    current, _ = read_rules(cfg)
    current = [dict(r) if isinstance(r, dict) else r for r in current]
    index = {r.get("id"): i for i, r in enumerate(current) if isinstance(r, dict)}
    d = _Describer(sf)
    done, errors = [], []
    for rid in dict.fromkeys(str(x).strip() for x in rule_ids):
        try:
            ov = overrides.get(rid)
            if rid in index:
                base, action = current[index[rid]], "enabled"
            elif rid in suggestions:
                base, action = dict(suggestions[rid]), "added"
            elif isinstance(ov, dict) and "object" in ov and "check" in ov:
                base, action = {"id": rid, "source": ov.get("source", "manual")}, "added"
            else:
                raise RuleError("not a suggestion from suggest_rules, not in rules.yaml, and no full rule in overrides")
            rule = _apply_override(base, ov)
            rule["id"] = rid
            rule.setdefault("source", "discovered")
            rule["enabled"] = rule.get("enabled", True) if ov and "enabled" in ov else True
            rule["approved_on"] = today
            rule.setdefault("target_pct", DEFAULT_TARGET)
            validate_rule(d, rule)
            if rid in index:
                current[index[rid]] = rule
            else:
                index[rid] = len(current)
                current.append(rule)
            done.append({"id": rid, "action": action, "enabled": rule["enabled"], "source": rule["source"]})
        except RuleError as exc:
            errors.append({"id": rid, "error": str(exc)})
    out = {"approved": done, "not_approved": errors}
    if done:
        out["rules_file"] = str(write(cfg, current))
    else:
        out["note"] = "Nothing was written."
    return out


def list_all(sf, cfg: dict) -> dict:
    """Every rule in rules.yaml with its state, whether it validates, and why not."""
    rs = load_rules(sf, cfg)
    valid = {r.id: r for r in rs.rules}
    errs = {e["id"]: e["error"] for e in rs.errors}
    rows = []
    for i, raw in enumerate(rs.raw, 1):
        rid = raw.get("id") if isinstance(raw, dict) else None
        rid = rid if isinstance(rid, str) else f"rule #{i}"
        if rid in valid:
            rows.append(valid[rid].public() | {"valid": True})
        else:
            r = raw if isinstance(raw, dict) else {}
            rows.append({"id": rid, "name": r.get("name"), "enabled": r.get("enabled", False),
                         "source": r.get("source", "manual"), "object": r.get("object"),
                         "valid": False, "error": errs.get(rid, "invalid rule")})
    file_err = errs.get("(rules.yaml)")
    out = {"rules_file": rs.source, "count": len(rows), "enabled": sum(1 for r in rows if r["enabled"] is True and r["valid"]),
           "rules": rows}
    if file_err:
        out["error"] = file_err
    if not rows:
        out["note"] = ("No rules yet. Use discover_business_process and suggest_rules, then approve_rules with the "
                       "ids the user approves, or edit rules.yaml by hand.")
    return out
