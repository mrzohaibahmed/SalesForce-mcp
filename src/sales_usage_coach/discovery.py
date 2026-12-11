"""Business-process discovery (read-only) and rule suggestions.

Reads org configuration, not records:
- describe(): sales objects, their custom child objects, lookup / master-detail
  relationships, required fields, Status/Stage picklist values
- Tooling API (GET tooling/query, needs 'View Setup and Configuration'): active Flows
  with their trigger and the objects/fields they create or update, and active validation
  rules with their error message and a formula summary

Output contains object/field/flow/rule names, picklist values and config text only, never
record data. suggest() turns the findings into proposed custom rules, all disabled, which
only become active after the user approves them with approve_rules.
"""
from __future__ import annotations

import logging
import re

from .custom_rules import API_RE, RuleError, _Describer, validate_rule
from .rules_store import ID_RE
from .sf import ID_RE as SF_ID_RE, SalesforceAccessError

log = logging.getLogger(__name__)

SALES_OBJECTS = ("Lead", "Opportunity", "Account", "Order")
MAX_RELATED = 40
MAX_FLOW_METADATA = 60
MAX_VR_METADATA = 80
SKIP_REQUIRED = {"Id", "OwnerId", "CreatedById", "LastModifiedById", "CreatedDate", "LastModifiedDate",
                 "SystemModstamp", "IsDeleted", "Name"}
STATUS_NAMES = {"Status", "StageName"}
FUNC_RE = re.compile(r"\b([A-Z][A-Z0-9_]{2,})\s*\(")
TOKEN_RE = re.compile(r"\b([A-Za-z][A-Za-z0-9_]*(?:__c|__r)?)\b")
PATTERN_RE = re.compile(
    r"ISPICKVAL\(\s*([A-Za-z][A-Za-z0-9_]*)\s*,\s*['\"]([^'\"]{1,80})['\"]\s*\)\s*(?:&&|AND|,)\s*"
    r"(?:ISBLANK|ISNULL)\(\s*([A-Za-z][A-Za-z0-9_]*)\s*\)"
    r"|(?:ISBLANK|ISNULL)\(\s*([A-Za-z][A-Za-z0-9_]*)\s*\)\s*(?:&&|AND|,)\s*"
    r"ISPICKVAL\(\s*([A-Za-z][A-Za-z0-9_]*)\s*,\s*['\"]([^'\"]{1,80})['\"]\s*\)",
    re.I,
)


def _section(fn):
    try:
        return fn()
    except SalesforceAccessError as exc:
        return {"available": False, "reason": str(exc)}


# ---------------------------------------------------------------- objects


def _object_info(d: _Describer, name: str, focus: set[str]) -> dict:
    desc = d.obj(name)
    fields = [f for k, f in desc.items() if k != "_obj"]
    rels, required, status = [], [], {}
    for f in fields:
        if f.get("type") == "reference":
            targets = [t for t in (f.get("referenceTo") or []) if t in focus or t.endswith("__c")]
            if targets:
                kind = "master-detail" if f.get("cascadeDelete") or f.get("relationshipOrder") is not None else "lookup"
                rels.append({"field": f["name"], "to": targets, "type": kind})
        if (f.get("nillable") is False and f.get("createable") and not f.get("defaultedOnCreate")
                and f.get("type") != "boolean" and f["name"] not in SKIP_REQUIRED):
            required.append(f["name"])
        if f.get("type") == "picklist" and (f["name"] in STATUS_NAMES or re.search(r"(Status|Stage)__c$", f["name"])):
            status[f["name"]] = [v["value"] for v in f.get("picklistValues", []) if v.get("active", True)][:50]
    children = [
        {"object": c["childSObject"], "field": c["field"]}
        for c in desc["_obj"].get("childRelationships", []) or []
        if c.get("childSObject", "").endswith("__c") and c.get("field")
    ]
    return {"object": name, "custom": name.endswith("__c"), "relationships": rels,
            "custom_children": children, "required_fields": sorted(required), "status_fields": status}


def discover_objects(d: _Describer, sf, focus: list[str]) -> tuple[dict, list[str]]:
    available = {o.get("name") for o in sf.describe_global() if o.get("queryable", True)}
    notes, out = [], {}
    names = [o for o in focus if o in available]
    notes += [f"{o} not found or not readable by the integration user." for o in focus if o not in available]
    queue = list(names)
    while queue and len(out) < len(names) + MAX_RELATED:
        name = queue.pop(0)
        if name in out:
            continue
        try:
            info = _object_info(d, name, set(names))
        except RuleError as exc:
            notes.append(str(exc))
            continue
        out[name] = info
        if name in names:  # one level: custom children of the focus objects
            queue += [c["object"] for c in info["custom_children"] if c["object"] in available and c["object"] not in out]
    if queue:
        notes.append(f"Stopped after {MAX_RELATED} related custom objects; pass objects=[...] to narrow the scan.")
    return out, notes


# ---------------------------------------------------------------- flows


def _filter_text(filters, logic) -> str:
    parts = []
    for f in filters or []:
        val = f.get("value") or {}
        v = next((val[k] for k in ("stringValue", "booleanValue", "numberValue", "dateValue", "elementReference")
                  if val.get(k) is not None), "")
        parts.append(f"{f.get('field')} {f.get('operator')} {v}".strip())
    return f" {('OR' if str(logic).lower() == 'or' else 'AND')} ".join(parts)


def _flow_summary(row: dict, meta: dict) -> dict:
    start = meta.get("start") or {}
    trigger_obj = start.get("object")
    trigger_type = start.get("triggerType")
    if trigger_type in ("RecordAfterSave", "RecordBeforeSave"):
        kind = "record-triggered"
    elif meta.get("screens") or row.get("ProcessType") == "Flow":
        kind = "screen"
    else:
        kind = "autolaunched"
    when = {"Create": "created", "Update": "updated", "CreateAndUpdate": "created or updated",
            "Delete": "deleted"}.get(start.get("recordTriggerType"), "")
    condition = _filter_text(start.get("filters"), start.get("filterLogic"))
    if not condition and start.get("filterFormula"):
        condition = "formula condition"

    def writes(items, is_update=False):
        out = []
        for it in items or []:
            obj = it.get("object")
            if not obj and is_update and str(it.get("inputReference") or "") == "$Record":
                obj = trigger_obj
            fields = sorted({a.get("field") for a in it.get("inputAssignments") or [] if a.get("field")})
            out.append({"object": obj or "(from a variable)", "fields": fields})
        return out

    return {
        "name": row.get("MasterLabel"),
        "api_name": (row.get("Definition") or {}).get("DeveloperName"),
        "type": kind,
        "trigger_object": trigger_obj,
        "trigger": f"when a record is {when}" if when else None,
        "trigger_condition": condition or None,
        "creates": writes(meta.get("recordCreates")),
        "updates": writes(meta.get("recordUpdates"), True),
        "screens": len(meta.get("screens") or []),
    }


def discover_flows(sf, objects: set[str]) -> dict:
    rows = sf.tooling_query(
        "SELECT Id, MasterLabel, ProcessType, Definition.DeveloperName FROM Flow "
        "WHERE Status = 'Active' AND ProcessType IN ('AutoLaunchedFlow', 'Flow')"
    )
    flows, skipped = [], 0
    for row in rows[:MAX_FLOW_METADATA]:
        if not SF_ID_RE.match(str(row.get("Id", ""))):
            continue
        meta_rows = sf.tooling_query(f"SELECT Id, Metadata FROM Flow WHERE Id = '{row['Id']}'")
        meta = (meta_rows[0].get("Metadata") if meta_rows else None) or {}
        f = _flow_summary(row, meta)
        touched = {f["trigger_object"]} | {w["object"] for w in f["creates"] + f["updates"]}
        if touched & objects:
            flows.append(f)
        else:
            skipped += 1
    out = {"active_flows": flows, "flows_not_touching_these_objects": skipped}
    if len(rows) > MAX_FLOW_METADATA:
        out["note"] = f"Only the first {MAX_FLOW_METADATA} of {len(rows)} active flows were read."
    return out


# ---------------------------------------------------------------- validation rules


def _formula_summary(formula: str, fields: set[str]) -> dict:
    tokens = set(TOKEN_RE.findall(formula or ""))
    summary = {
        "fields_referenced": sorted(t for t in tokens if t in fields),
        "functions": sorted(set(FUNC_RE.findall((formula or "").upper()))),
    }
    m = PATTERN_RE.search(formula or "")
    if m:
        if m.group(1):
            status_field, value, required = m.group(1), m.group(2), m.group(3)
        else:
            required, status_field, value = m.group(4), m.group(5), m.group(6)
        if status_field in fields and required in fields:
            summary["requires"] = {"field": required, "when": {"field": status_field, "equals": value}}
    return summary


def discover_validation_rules(sf, d: _Describer, objects: set[str]) -> dict:
    rows = sf.tooling_query(
        "SELECT Id, ValidationName, ErrorMessage, ErrorDisplayField, EntityDefinition.QualifiedApiName "
        "FROM ValidationRule WHERE Active = true"
    )
    rules = []
    rows = [r for r in rows if (r.get("EntityDefinition") or {}).get("QualifiedApiName") in objects]
    for row in rows[:MAX_VR_METADATA]:
        obj = row["EntityDefinition"]["QualifiedApiName"]
        formula = ""
        if SF_ID_RE.match(str(row.get("Id", ""))):
            meta_rows = sf.tooling_query(f"SELECT Id, Metadata FROM ValidationRule WHERE Id = '{row['Id']}'")
            formula = ((meta_rows[0].get("Metadata") if meta_rows else None) or {}).get("errorConditionFormula") or ""
        fields = {k for k in d.obj(obj) if k != "_obj"}
        rules.append({
            "object": obj,
            "name": row.get("ValidationName"),
            "error_message": " ".join(str(row.get("ErrorMessage") or "").split())[:300],
            "error_field": row.get("ErrorDisplayField"),
            "formula_summary": _formula_summary(formula, fields),
        })
    out = {"active_validation_rules": rules}
    if len(rows) > MAX_VR_METADATA:
        out["note"] = f"Only the first {MAX_VR_METADATA} of {len(rows)} validation rules were read."
    return out


# ---------------------------------------------------------------- entry points


def discover(sf, objects: list[str] | None = None) -> dict:
    focus = list(objects or SALES_OBJECTS)
    for o in focus:
        if not isinstance(o, str) or not API_RE.match(o):
            raise ValueError(f"Not an object API name: {o!r}")
    d = _Describer(sf)
    objs, notes = discover_objects(d, sf, focus[:20])
    names = set(objs)
    return {
        "objects_scanned": sorted(names),
        "objects": list(objs.values()),
        "flows": _section(lambda: discover_flows(sf, names)),
        "validation_rules": _section(lambda: discover_validation_rules(sf, d, names)),
        "notes": notes,
        "_describer": d,
    }


def _slug(*parts: str) -> str:
    s = "_".join(re.sub(r"__c$", "", p).lower() for p in parts if p)
    s = re.sub(r"[^a-z0-9_]+", "_", s).strip("_")
    s = re.sub(r"_+", "_", s)
    if not s or not s[0].isalpha():
        s = "r_" + s
    return s[:64].rstrip("_")


def _flow_filter(flow: dict, d: _Describer):
    """A single 'Field EqualTo value' trigger condition becomes the rule filter."""
    cond = flow.get("trigger_condition") or ""
    m = re.fullmatch(r"([A-Za-z][A-Za-z0-9_]*) EqualTo (.+)", cond)
    if not m:
        return None
    value = m.group(2)
    return {"field": m.group(1), "equals": {"true": True, "false": False}.get(value.lower(), value)}


def suggest(discovery: dict) -> dict:
    """Proposed rules (all disabled) with a plain-English explanation and the evidence."""
    d: _Describer = discovery["_describer"]
    objs = {o["object"]: o for o in discovery["objects"]}
    suggestions, seen = [], set()

    def add(rule: dict, explanation: str, evidence: dict):
        base = rule["id"]
        n = 2
        while rule["id"] in seen:
            rule["id"] = f"{base[:60]}_{n}"
            n += 1
        rule |= {"enabled": False, "source": "discovered", "target_pct": 100}
        try:
            validate_rule(d, rule)
        except RuleError as exc:
            log.info("Suggestion %s dropped: %s", rule["id"], exc)
            return
        if not ID_RE.match(rule["id"]):
            return
        seen.add(rule["id"])
        suggestions.append({"id": rule["id"], "explanation": explanation, "evidence": evidence, "rule": rule})

    flows = discovery.get("flows") or {}
    for flow in flows.get("active_flows", []) if isinstance(flows, dict) else []:
        trig = flow.get("trigger_object")
        made = [c["object"] for c in flow.get("creates", [])]
        parents = [p for p in dict.fromkeys(([trig] if trig else []) + made) if p in objs]
        for created in flow.get("creates", []):
            child = created["object"]
            # 1) the flow creates child C linked to P (the trigger record or a record it also creates)
            for parent in parents:
                if parent == child:
                    continue
                lookups = [r["field"] for r in objs.get(child, {}).get("relationships", []) if parent in r["to"]]
                if not lookups:
                    continue
                rule = {
                    "id": _slug(parent, "has", child),
                    "name": f"Every {parent} has a {child} within 1 day",
                    "description": f"Flow '{flow['name']}' creates a {child} for each {parent}; "
                                   f"a {parent} without one means the flow was bypassed or failed.",
                    "object": parent,
                    "date_field": "CreatedDate",
                    "check": {"type": "timing", "child_object": child, "child_lookup_field": lookups[0],
                              "within_days": 1},
                }
                flt = _flow_filter(flow, d) if parent == trig else None
                if flt:
                    rule["filter"] = flt
                add(rule,
                    f"Flow '{flow['name']}' creates {child} records linked to {parent} "
                    f"({child}.{lookups[0]}), so every {parent}"
                    f"{' matching ' + flow['trigger_condition'] if flt else ''} should have a related "
                    f"{child} within 1 day. Records without one show where reps bypass the flow.",
                    {"flow": flow["name"], "flow_type": flow["type"], "creates": child,
                     "lookup": f"{child}.{lookups[0]}", "trigger_condition": flow.get("trigger_condition")})
            # 2) a screen flow creates records and sets custom fields: missing values = created outside the flow
            if flow["type"] == "screen" and child in objs:
                custom = [f for f in created["fields"] if f.endswith("__c")]
                if custom:
                    owner = "CreatedById" if "CreatedById" in d.obj(child) else "OwnerId"
                    add({
                        "id": _slug(child, custom[0], "set_by_flow"),
                        "name": f"{child} created through flow '{flow['name']}' ({custom[0]} filled)",
                        "description": f"Flow '{flow['name']}' fills {custom[0]} on every {child} it creates.",
                        "object": child,
                        "owner_field": owner,
                        "check": {"type": "required_field", "field": custom[0]},
                    },
                        f"Screen flow '{flow['name']}' creates {child} records and always sets {custom[0]}. "
                        f"{child} records where {custom[0]} is empty were probably created outside the flow "
                        f"(checked per {'creator, CreatedById' if owner == 'CreatedById' else 'owner'}).",
                        {"flow": flow["name"], "flow_type": "screen", "creates": child, "fields_set": created["fields"]})

    vrs = discovery.get("validation_rules") or {}
    for vr in vrs.get("active_validation_rules", []) if isinstance(vrs, dict) else []:
        req = vr["formula_summary"].get("requires")
        if not req:
            continue
        add({
            "id": _slug(vr["object"], req["field"], "when", str(req["when"]["equals"])),
            "name": f"{vr['object']}.{req['field']} filled when {req['when']['field']} = {req['when']['equals']}",
            "description": f"Mirrors validation rule '{vr['name']}'.",
            "object": vr["object"],
            "filter": req["when"],
            "check": {"type": "required_field", "field": req["field"]},
        },
            f"Validation rule '{vr['name']}' requires {req['field']} when {req['when']['field']} is "
            f"'{req['when']['equals']}'. Salesforce enforces it on save; this rule finds records from before "
            f"the rule existed or loaded by bypassing it.",
            {"validation_rule": vr["name"], "object": vr["object"], "error_message": vr["error_message"]})

    return {
        "suggestions": suggestions,
        "count": len(suggestions),
        "note": "Nothing is enabled. Show these to the user; only call approve_rules with the ids the user "
                "explicitly approves.",
    }
