"""Per-user activity log: what a user did in Salesforce, when, and how.

Builds a timeline from LoginHistory, Tasks, Events, records the user created or last edited,
and field-history changes the user made, plus usage patterns (days, hours, channels, objects).
Privacy: no names, subjects, descriptions, email/note bodies or contact details are selected;
entries carry record ids, object types, times and (for a few pipeline fields) old/new values.
"""
from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from .collectors import _channel, classify_event, classify_task
from .periods import Window, parse_dt
from .sf import ReadOnlySalesforce, SalesforceAccessError

MAX_DAYS = 90
MAX_LIMIT = 1000
RECORD_OBJECTS = ("Lead", "Opportunity", "Account", "Contact")
# Field changes whose values are shown (pipeline/process fields, never contact details).
VALUE_FIELDS = {"StageName", "CloseDate", "Amount", "ForecastCategoryName", "Probability", "Status", "LeadSource", "Type"}
PREFIX = {"006": "Opportunity", "001": "Account", "00Q": "Lead", "003": "Contact", "500": "Case"}
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _tz(name: str | None):
    try:
        return ZoneInfo(name) if name else timezone.utc
    except Exception:
        return timezone.utc


def _related(row) -> str | None:
    for key in ("WhatId", "WhoId"):
        rid = str(row.get(key) or "")
        if rid:
            return PREFIX.get(rid[:3], "Other")
    return None


def build_activity_log(sf: ReadOnlySalesforce, user_id: str, tz_name: str | None, w: Window, limit: int) -> dict:
    tz = _tz(tz_name)
    entries: list[tuple[datetime, dict]] = []
    unavailable: list[str] = []

    def section(name, fn):
        try:
            fn()
        except SalesforceAccessError as exc:
            unavailable.append(f"{name}: {exc}")

    def add(when, what, **detail):
        if when is None:
            return
        entries.append((when, {"what": what, **{k: v for k, v in detail.items() if v not in (None, "")}}))

    uid = f"'{user_id}'"

    def logins():
        for r in sf.query(
            "SELECT LoginTime, Status, LoginType, Application, Platform FROM LoginHistory "
            f"WHERE UserId = {uid} AND LoginTime >= {w.s} AND LoginTime < {w.e}"
        ):
            ok = (r.get("Status") or "") == "Success"
            add(parse_dt(r["LoginTime"]), "login" if ok else "failed login", channel=_channel(r),
                app=r.get("Application"), status=None if ok else r.get("Status"))

    def tasks():
        for r in sf.query(
            "SELECT Id, CreatedDate, Type, TaskSubtype, IsClosed, ActivityDate, WhatId, WhoId FROM Task "
            f"WHERE OwnerId = {uid} AND CreatedDate >= {w.s} AND CreatedDate < {w.e}"
        ):
            kind = classify_task(r)
            label = {"calls": "call logged", "emails": "email logged", "meetings": "meeting task"}.get(kind, "task created")
            add(parse_dt(r["CreatedDate"]), label, record=r["Id"], related_to=_related(r),
                status="completed" if r.get("IsClosed") else "open", due=r.get("ActivityDate"))

    def events():
        for r in sf.query(
            "SELECT Id, StartDateTime, Type, WhatId, WhoId FROM Event "
            f"WHERE OwnerId = {uid} AND StartDateTime >= {w.s} AND StartDateTime < {w.e}"
        ):
            kind = classify_event(r)
            add(parse_dt(r["StartDateTime"]), "meeting" if kind == "meetings" else f"event ({kind[:-1]})",
                record=r["Id"], related_to=_related(r))

    def records():
        for obj in RECORD_OBJECTS:
            try:
                created = sf.query(
                    f"SELECT Id, CreatedDate FROM {obj} WHERE CreatedById = {uid} "
                    f"AND CreatedDate >= {w.s} AND CreatedDate < {w.e}"
                )
                created_ids = set()
                for r in created:
                    created_ids.add(r["Id"])
                    add(parse_dt(r["CreatedDate"]), f"created {obj}", record=r["Id"])
                for r in sf.query(
                    f"SELECT Id, LastModifiedDate FROM {obj} WHERE LastModifiedById = {uid} "
                    f"AND LastModifiedDate >= {w.s} AND LastModifiedDate < {w.e}"
                ):
                    if r["Id"] not in created_ids:
                        add(parse_dt(r["LastModifiedDate"]), f"edited {obj} (latest edit)", record=r["Id"])
            except SalesforceAccessError as exc:
                unavailable.append(f"{obj} records: {exc}")

    def history():
        for obj, id_field in (("OpportunityFieldHistory", "OpportunityId"), ("LeadHistory", "LeadId")):
            target = "Opportunity" if obj.startswith("Opportunity") else "Lead"
            try:
                rows = sf.query(
                    f"SELECT {id_field}, Field, OldValue, NewValue, CreatedDate FROM {obj} "
                    f"WHERE CreatedById = {uid} AND CreatedDate >= {w.s} AND CreatedDate < {w.e}"
                )
            except SalesforceAccessError as exc:
                unavailable.append(f"{obj}: {exc}")
                continue
            for r in rows:
                fld = r.get("Field") or ""
                if fld.lower() == "created":
                    continue  # already covered by "created <object>"
                detail = {"record": r.get(id_field), "field": fld}
                if fld in VALUE_FIELDS:
                    detail |= {"from": r.get("OldValue"), "to": r.get("NewValue")}
                add(parse_dt(r["CreatedDate"]), f"changed {target}.{fld}", **detail)
        # Stage/amount/close-date snapshots the user caused (OpportunityHistory needs no tracking setup)
        try:
            for r in sf.query(
                "SELECT OpportunityId, StageName, CloseDate, Amount, CreatedDate FROM OpportunityHistory "
                f"WHERE CreatedById = {uid} AND CreatedDate >= {w.s} AND CreatedDate < {w.e}"
            ):
                add(parse_dt(r["CreatedDate"]), "updated Opportunity (stage/amount/close date)",
                    record=r["OpportunityId"], stage=r.get("StageName"), close_date=r.get("CloseDate"), amount=r.get("Amount"))
        except SalesforceAccessError as exc:
            unavailable.append(f"OpportunityHistory: {exc}")

    for name, fn in (("logins", logins), ("tasks", tasks), ("events", events), ("records", records), ("history", history)):
        section(name, fn)

    entries.sort(key=lambda e: e[0], reverse=True)
    return {
        "time_zone": str(tz) if tz is not timezone.utc else "UTC",
        "patterns": _patterns(entries, tz),
        "timeline": [{"time": when.astimezone(tz).strftime("%Y-%m-%d %H:%M"), **e} for when, e in entries[:limit]],
        "timeline_total": len(entries),
        "timeline_truncated": len(entries) > limit,
        "unavailable": unavailable,
        "note": "No record names or content are included; use the record ids to look records up in Salesforce. "
        "'edited (latest edit)' only shows the most recent edit per record.",
    }


def _patterns(entries, tz) -> dict:
    """How the user works: active days, hours, weekdays, channels, what they do and where."""
    # meetings are scheduled times, not system use; logins/records/changes/tasks are system use
    system = [(w.astimezone(tz), e) for w, e in entries if e["what"] != "meeting"]
    by_day = defaultdict(list)
    for when, _ in system:
        by_day[when.date()].append(when)
    first = [min(v).hour + min(v).minute / 60 for v in by_day.values()]
    last = [max(v).hour + max(v).minute / 60 for v in by_day.values()]
    weekday = Counter(WEEKDAYS[when.weekday()] for when, _ in system)
    hours = Counter(when.hour for when, _ in system)
    actions = Counter(e["what"].split(" (")[0] for _, e in entries)
    channels = Counter(e.get("channel") for _, e in entries if e["what"] == "login")
    objects = Counter()
    for _, e in entries:
        words = e["what"].split()
        if len(words) >= 2 and words[0] in ("created", "edited", "updated"):
            objects[words[1]] += 1
        elif e["what"].startswith("changed "):
            objects[e["what"].split()[1].split(".")[0]] += 1
        elif e.get("related_to"):
            objects[e["related_to"]] += 1

    def hhmm(x):
        return None if x is None else f"{int(x):02d}:{int(round((x % 1) * 60)) % 60:02d}"

    return {
        "active_days": len(by_day),
        "typical_first_activity": hhmm(statistics.median(first)) if first else None,
        "typical_last_activity": hhmm(statistics.median(last)) if last else None,
        "by_weekday": {d: weekday[d] for d in WEEKDAYS if weekday[d]},
        "busiest_hours": [f"{h:02d}:00" for h, _ in hours.most_common(3)],
        "actions": dict(actions.most_common()),
        "login_channels": dict(channels),
        "objects_worked_in": dict(objects.most_common()),
    }
