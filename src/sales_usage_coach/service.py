"""Orchestration behind the MCP tools. Nothing here is persisted between calls except the
Salesforce session; config.yaml and playbooks.yaml are re-read on every call."""
from __future__ import annotations

import logging

from collections import Counter
from dataclasses import dataclass, field
from typing import Callable

from datetime import date, datetime, time, timedelta, timezone

from . import collectors as c
from . import custom_rules as cr
from . import discovery as disc
from . import rules_store
from .activity_log import MAX_DAYS, MAX_LIMIT, build_activity_log
from .evaluation import METRICS, scorecard, trend
from .definitions import apply_definitions
from .periods import Window
from .practices import document_status
from .settings import ConfigError, load_config, load_playbooks
from .sf import AuthError, ReadOnlySalesforce, SalesforceAccessError, build_client
from .users import Rep, Scope, load_scope

log = logging.getLogger(__name__)

ALL_SECTIONS = ("logins", "event_monitoring", "activity", "leads", "pipeline", "stages", "outcomes", "team",
                "custom_rules")


@dataclass
class Ctx:
    sf: ReadOnlySalesforce
    cfg: dict
    playbooks: dict
    cache: dict = field(default_factory=dict)
    definitions: dict = field(default_factory=dict)
    _scope: Scope | None = None
    _stages: c.StageInfo | None = None
    _rules: cr.RuleSet | None = None

    @property
    def rules(self) -> cr.RuleSet:
        """rules.yaml, validated with describe() on first use in this call."""
        if self._rules is None:
            self._rules = cr.load_rules(self.sf, self.cfg)
        return self._rules

    @property
    def scope(self) -> Scope:
        if self._scope is None:
            self._scope = load_scope(self.sf, self.cfg, self.playbooks)
        return self._scope

    @property
    def stages(self) -> c.StageInfo:
        if self._stages is None:
            self._stages = c.load_stage_info(self.sf, self.cfg)
        return self._stages

    @property
    def masked(self) -> bool:
        return bool(self.cfg["masking"]["mask_names"])

    def window(self, days: int | None) -> Window:
        return Window.last_days(int(days or self.cfg["period_days"]))

    def playbook(self, key: str) -> dict:
        return self.playbooks["roles"][key]

    @property
    def has_targets(self) -> bool:
        return any((r.get("metrics") or {}) for r in self.playbooks["roles"].values())

    @property
    def document(self) -> str | None:
        return document_status(self.cfg)[0]

    @property
    def use_targets(self) -> bool:
        """Playbook targets are the fallback standard: used only when no practices document is set."""
        return self.has_targets and not self.document

    def standard(self) -> dict:
        """What reps are judged against, and where each kind of verdict comes from."""
        doc, problem = document_status(self.cfg)
        rules = self.rules.enabled
        sources = []
        if doc:
            sources.append({"source": "sales practices document", "document": doc,
                            "used_for": "expectations read with get_sales_practices and compared to the metrics"})
        elif self.has_targets:
            sources.append({"source": "playbook default targets", "file": "playbooks.yaml",
                            "used_for": "the scorecard (meets / below / above per metric)"})
        if rules:
            kinds = Counter(r.source for r in rules)
            sources.append({"source": "custom rules", "file": "rules.yaml", "enabled": len(rules),
                            "by_origin": dict(kinds), "used_for": "record-level checks with their own target and verdict"})
        if doc:
            how = ("Judge every expectation against the sales practices document: read it with get_sales_practices "
                   "and compare each practice to these metrics. Do not invent thresholds.")
        elif self.has_targets:
            how = ("No practices document is configured, so judge against the playbook default targets in the "
                   "scorecard (basis: 'playbook default').")
        else:
            how = "No practices document and no playbook targets: report the numbers only, without verdicts."
        if rules:
            how += (" Enabled custom rules (custom_rules) add record-level checks with their own target and verdict"
                    + ("; match document rules to them by name/description." if doc else "."))
        how += " For every verdict, state its basis: document (with page), playbook default, or custom rule."
        out = {"practices_document": doc, "numeric_targets": self.use_targets, "sources": sources,
               "how_to_judge": how, "custom_rules": self.rules.summary()}
        if problem:
            out["document_problem"] = problem + " Falling back to playbook targets and custom rules."
        return out


def _unavailable(ids, exc: Exception) -> dict:
    return {uid: {"available": False, "reason": str(exc)} for uid in ids}


def _clean(obj):
    """Drop internal keys (leading underscore) and sets before returning to the client."""
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items() if not str(k).startswith("_")}
    if isinstance(obj, list):
        return [_clean(v) for v in obj]
    return obj


def collect(ctx: Ctx, reps: list[Rep], w: Window, sections=ALL_SECTIONS) -> dict[str, dict]:
    """Run the requested collectors for all reps at once. A failing section is marked
    unavailable with its reason; the others still return."""
    ids = [r.id for r in reps]
    snaps: dict[str, dict] = {uid: {"_weeks": w.weeks} for uid in ids}
    if not ids:
        return snaps

    def run(name: str, fn: Callable[[], dict]) -> dict:
        try:
            return fn()
        except (SalesforceAccessError, ConfigError) as exc:
            return _unavailable(ids, exc)
        except AuthError:
            raise  # wrong/expired identity must stop the call, not degrade it
        except Exception as exc:  # keep other sections usable; report the type and message only
            log.warning("Section %s failed: %s", name, type(exc).__name__)
            return _unavailable(ids, Exception(f"{name} failed: {type(exc).__name__}: {exc}"))

    if "logins" in sections or "event_monitoring" in sections:
        logins = run("logins", lambda: c.collect_logins(ctx.sf, ids, w)) if "logins" in sections else {}
        em = (
            run("event_monitoring", lambda: c.collect_event_monitoring(ctx.sf, ids, w, ctx.cfg, ctx.cache))
            if "event_monitoring" in sections
            else {}
        )
        for uid in ids:
            snaps[uid]["adoption"] = {k: v for k, v in (("logins", logins.get(uid)), ("event_monitoring", em.get(uid))) if v}
    if "activity" in sections:
        activity = run("activity", lambda: c.collect_activity(ctx.sf, ids, w))
        if all(activity[u].get("available") is not False for u in ids):
            coverage = run("account_coverage", lambda: c.collect_account_coverage(ctx.sf, ids, activity))
            for uid in ids:
                activity[uid]["account_coverage"] = coverage[uid]
        for uid in ids:
            snaps[uid]["activity"] = activity[uid]
    if "leads" in sections:
        for uid, v in run("leads", lambda: c.collect_leads(ctx.sf, ids, w, ctx.cfg)).items():
            snaps[uid]["leads"] = v
    if "pipeline" in sections:
        for uid, v in run("pipeline", lambda: c.collect_pipeline(ctx.sf, ids, w, ctx.cfg)).items():
            snaps[uid]["pipeline"] = v
    if "stages" in sections:
        for uid, v in run("stages", lambda: c.collect_stages(ctx.sf, ids, w, ctx.cfg, ctx.stages, ctx.cache)).items():
            snaps[uid]["stages"] = v
    if "outcomes" in sections:
        for uid, v in run("outcomes", lambda: c.collect_outcomes(ctx.sf, ids, w, ctx.cfg, ctx.cache)).items():
            snaps[uid]["outcomes"] = v
    if "team" in sections:
        managers = {
            r.id: [d.id for d in ctx.scope.direct_reports(r.id)]
            for r in reps
            if r.playbook == "sales_manager" or ctx.scope.direct_reports(r.id)
        }
        if managers:
            team = run("team", lambda: c.collect_team_coverage(ctx.sf, managers, w, ctx.cfg))
            for uid, v in team.items():
                snaps[uid]["team"] = v
    if "custom_rules" in sections and ctx.rules.enabled:
        res = run("custom_rules", lambda: cr.evaluate_rules(ctx.sf, ctx.rules.enabled, ids, w))
        for uid in ids:
            snaps[uid]["custom_rules"] = res[uid]
    return snaps


class Coach:
    def __init__(self, client_factory: Callable[[dict], ReadOnlySalesforce] = build_client):
        self._client_factory = client_factory
        self._sf: ReadOnlySalesforce | None = None
        self._suggestions: dict[str, dict] = {}  # last suggest_rules result, in memory only

    def ctx(self, defs: dict | None = None) -> Ctx:
        cfg = load_config()
        used = apply_definitions(cfg, **(defs or {}))
        playbooks = load_playbooks(cfg)
        if self._sf is None:
            self._sf = self._client_factory(cfg)
        return Ctx(self._sf, cfg, playbooks, definitions=used)

    # ------------------------------------------------------------- helpers
    def _header(self, ctx: Ctx, rep: Rep, w: Window) -> dict:
        return {"rep": rep.public(ctx.masked), "period": w.describe(), "definitions": ctx.definitions}

    def _single(self, user: str, days: int | None, section: str, defs: dict | None = None) -> dict:
        ctx = self.ctx(defs)
        rep = ctx.scope.resolve(user)
        w = ctx.window(days)
        snap = collect(ctx, [rep], w, (section,))[rep.id]
        body = {k: v for k, v in snap.items() if not k.startswith("_")}
        return _clean(self._header(ctx, rep, w) | body)

    # ------------------------------------------------------------- tools
    def list_sales_users(self) -> dict:
        ctx = self.ctx()
        scope = ctx.scope
        return {
            "count": len(scope.reps),
            "names_masked": scope.masked,
            "users": [r.public(scope.masked) for r in scope.reps],
            "notes": scope.notes,
        }

    def get_adoption(self, user: str, days: int | None = None) -> dict:
        ctx = self.ctx()
        rep = ctx.scope.resolve(user)
        w = ctx.window(days)
        snap = collect(ctx, [rep], w, ("logins", "event_monitoring"))[rep.id]
        return _clean(self._header(ctx, rep, w) | snap["adoption"])

    def get_activity_summary(self, user: str, days: int | None = None) -> dict:
        return self._single(user, days, "activity")

    def get_lead_handling(self, user: str, days: int | None = None, defs: dict | None = None) -> dict:
        return self._single(user, days, "leads", defs)

    def get_pipeline_hygiene(self, user: str, days: int | None = None, defs: dict | None = None) -> dict:
        out = self._single(user, days, "pipeline", defs)
        out["note"] = "Pipeline hygiene is a snapshot of open opportunities today; days does not change it."
        return out

    def get_stage_discipline(self, user: str, days: int | None = None) -> dict:
        return self._single(user, days, "stages")

    def get_outcomes(self, user: str, days: int | None = None) -> dict:
        return self._single(user, days, "outcomes")

    def get_role_playbook(self, role: str) -> dict:
        ctx = self.ctx()
        roles = ctx.playbooks["roles"]
        key = next(
            (k for k, v in roles.items() if role.strip().lower() in (k.lower(), str(v.get("name", "")).lower())),
            None,
        )
        if key is None:
            raise ValueError(f"Unknown role '{role}'. Available: {', '.join(roles)}")
        pb = roles[key]
        return {
            "role": key,
            "name": pb.get("name", key),
            "intended_use": " ".join(str(pb.get("intended_use", "")).split()),
            "targets": pb.get("metrics") or {},
            "metric_definitions": {
                m: METRICS[m].description or METRICS[m].better + " is better"
                for m in (pb.get("metrics") or {})
                if m in METRICS
            },
        }

    def evaluate_rep(self, user: str, days: int | None = None, defs: dict | None = None) -> dict:
        ctx = self.ctx(defs)
        rep = ctx.scope.resolve(user)
        w = ctx.window(days)
        snap = collect(ctx, [rep], w)[rep.id]
        pb = ctx.playbook(rep.playbook)
        card, gaps, unknown = ({}, [], [])
        if ctx.use_targets:
            card, gaps, unknown = scorecard(snap, pb, ctx.cfg["evaluation"]["above_margin_pct"])
            for v in card.values():
                v["basis"] = "playbook default"
        for rid, res in (snap.get("custom_rules") or {}).items():
            if isinstance(res, dict) and "verdict" in res:
                res["basis"] = f"custom rule ({ctx.rules.get(rid).source})"
        unavailable = sorted(
            f"{sec}: {val.get('reason')}"
            for sec, val in _flatten_sections(snap)
            if isinstance(val, dict) and val.get("available") is False
        )
        out = self._header(ctx, rep, w) | {
            "playbook": {
                "role": rep.playbook,
                "name": pb.get("name", rep.playbook),
                "intended_use": (f"As defined for {pb.get('name', rep.playbook)} in the sales practices document."
                                 if ctx.document else " ".join(str(pb.get("intended_use", "")).split())),
            },
            "standard": ctx.standard(),
            "metrics": {k: v for k, v in snap.items() if not k.startswith("_")},
            "unavailable": unavailable,
        }
        if card:
            out["scorecard"], out["gap_count"], out["gaps"] = card, len(gaps), gaps
        if unknown:
            out["playbook_warnings"] = [f"Unknown metric in playbooks.yaml: {m}" for m in unknown]
        return _clean(out)

    def team_summary(self, days: int | None = None, defs: dict | None = None) -> dict:
        ctx = self.ctx(defs)
        reps = ctx.scope.reps
        w = ctx.window(days)
        snaps = collect(ctx, reps, w)
        margin = ctx.cfg["evaluation"]["above_margin_pct"]
        with_targets = ctx.use_targets
        rows, gap_counter = [], Counter()
        get = lambda s, m: METRICS[m].extract(s)  # noqa: E731
        key_metrics = [
            "login_days_per_week", "calls_per_week", "emails_per_week", "meetings_per_week", "overdue_tasks",
            "stale_opps", "opps_past_close_date", "win_rate_pct", "speed_to_lead_median_hours",
        ]
        rule_ids = [r.id for r in ctx.rules.enabled]
        for rep in reps:
            snap = snaps[rep.id]
            row = [rep.display(ctx.masked), rep.playbook] + [get(snap, m) for m in key_metrics]
            row += _rule_cells(snap, rule_ids)
            if with_targets:
                _, gaps, _ = scorecard(snap, ctx.playbook(rep.playbook), margin)
                gap_counter.update(gaps)
                row += [len(gaps), ",".join(gaps)]
            rows.append(row)
        columns = ["rep", "role", "login_days_wk", "calls_wk", "emails_wk", "meetings_wk",
                   "overdue_tasks", "stale_opps", "past_close", "win_pct", "speed_to_lead_h"]
        if rule_ids:
            columns += [f"{rid}_pct" for rid in rule_ids] + ["rules_not_met"]
        out = {"period": w.describe(), "names_masked": ctx.masked, "standard": ctx.standard(), "definitions": ctx.definitions}
        if with_targets:
            rows.sort(key=lambda r: (-r[-2], r[0]))
            columns += ["target_gaps", "gap_metrics"]
            out["reps_with_target_gaps"] = sum(1 for r in rows if r[-2])
            out["most_common_target_gaps"] = dict(gap_counter.most_common(5))
        else:
            rows.sort(key=lambda r: (r[1], r[0]))
        out |= {
            "columns": columns,
            "rows": rows,
            "reps": len(reps),
            "notes": ctx.scope.notes + ["Use evaluate_rep for the full numbers behind any row."]
            + (["Custom rule columns are % compliance; use check_custom_rules for failed record IDs."] if rule_ids else []),
        }
        return out

    # ------------------------------------------------------------- custom rules
    def check_custom_rules(self, user: str = "", days: int | None = None, rule_id: str = "") -> dict:
        ctx = self.ctx()
        rs = ctx.rules
        rules = [rs.get(rule_id)] if (rule_id or "").strip() else rs.enabled
        w = ctx.window(days)
        base = {"period": w.describe(), "rules_file": rs.source, "names_masked": ctx.masked}
        if rs.errors:
            base["invalid_rules"] = rs.errors
        if not rules:
            return base | {"results": [], "note": "No enabled custom rules. Use list_rules, or "
                           "discover_business_process + suggest_rules and approve_rules with the user's approval."}
        if (user or "").strip():
            rep = ctx.scope.resolve(user)
            res = cr.evaluate_rules(ctx.sf, rules, [rep.id], w)[rep.id]
            return _clean(base | {"rep": rep.public(ctx.masked),
                                  "results": [r.public() | {"result": res[r.id]} for r in rules]})
        reps = ctx.scope.reps
        res = cr.evaluate_rules(ctx.sf, rules, [r.id for r in reps], w)
        results = []
        for r in rules:
            per = [(rep, res[rep.id][r.id]) for rep in reps]
            total = cr.combine([v for _, v in per], r.target_pct)
            by_user = [
                {"rep": rep.display(ctx.masked)} | {k: v.get(k) for k in
                 ("records", "passed", "failed", "pending", "compliance_pct", "verdict", "failed_record_ids", "reason")
                 if k in v}
                for rep, v in per if v.get("records") or v.get("available") is False
            ]
            by_user.sort(key=lambda x: (x.get("compliance_pct") is None, x.get("compliance_pct") or 0))
            results.append(r.public() | {"team": total, "by_user": by_user})
        return _clean(base | {"reps": len(reps), "results": results})

    def list_rules(self) -> dict:
        ctx = self.ctx()
        return cr.list_all(ctx.sf, ctx.cfg)

    def discover_business_process(self, objects: list[str] | None = None) -> dict:
        ctx = self.ctx()
        found = disc.discover(ctx.sf, objects)
        return _clean(found)

    def suggest_rules(self, objects: list[str] | None = None) -> dict:
        ctx = self.ctx()
        found = disc.discover(ctx.sf, objects)
        out = disc.suggest(found)
        existing = {r.get("id") for r in ctx.rules.raw if isinstance(r, dict)}
        for sug in out["suggestions"]:
            sug["already_in_rules_yaml"] = sug["id"] in existing
        self._suggestions = {sg["id"]: sg["rule"] for sg in out["suggestions"]}
        return _clean(out | {"based_on": {"objects": found["objects_scanned"], "notes": found["notes"]}})

    def approve_rules(self, rule_ids: list[str], overrides: dict | None = None) -> dict:
        ctx = self.ctx()
        wanted = [str(x).strip() for x in rule_ids or []]
        if any(r not in self._suggestions for r in wanted) and not self._suggestions:
            # the server restarted since suggest_rules: rebuild suggestions (nothing is persisted)
            try:
                self._suggestions = {sg["id"]: sg["rule"] for sg in disc.suggest(disc.discover(ctx.sf))["suggestions"]}
            except SalesforceAccessError:
                pass
        return cr.approve(ctx.sf, ctx.cfg, wanted, self._suggestions, overrides,
                          rules_store.write_rules, rules_store.today())

    def daily_digest(self, day: str = "yesterday", user: str = "") -> dict:
        ctx = self.ctx()
        w = day_window(day)
        reps = [ctx.scope.resolve(user)] if (user or "").strip() else ctx.scope.reps
        snaps = collect(ctx, reps, w, ("logins", "activity", "leads", "pipeline", "custom_rules"))
        g = lambda snap, *p: _dig(snap, *p)  # noqa: E731
        rule_ids = [r.id for r in ctx.rules.enabled]
        columns = ["rep", "role", "logged_in", "calls", "emails", "meetings", "leads_new", "leads_contacted",
                   "overdue_tasks_now", "opps_past_close_now", "stale_opps_now"] + (["rule_failures"] if rule_ids else [])
        rows, failures = [], []
        for rep in reps:
            snap = snaps[rep.id]
            login_days = g(snap, "adoption", "logins", "login_days")
            row = [rep.display(ctx.masked), rep.playbook, None if login_days is None else login_days > 0,
                   g(snap, "activity", "totals", "calls"), g(snap, "activity", "totals", "emails"),
                   g(snap, "activity", "totals", "meetings"), g(snap, "leads", "leads_created"),
                   g(snap, "leads", "contacted"), g(snap, "activity", "overdue_tasks_now"),
                   g(snap, "pipeline", "past_close_date"), g(snap, "pipeline", "stale_opps")]
            if rule_ids:
                res = snap.get("custom_rules") or {}
                n = 0
                for rid in rule_ids:
                    v = res.get(rid) or {}
                    if v.get("failed"):
                        n += v["failed"]
                        failures.append({"rep": rep.display(ctx.masked), "rule": rid, "failed": v["failed"],
                                         "failed_record_ids": v.get("failed_record_ids", [])})
                row.append(n)
            rows.append(row)
        active = [r for r in rows if any(x for x in r[2:])]
        return _clean({
            "day": w.describe(),
            "names_masked": ctx.masked,
            "columns": columns,
            "rows": active,
            "reps_with_no_activity": [r[0] for r in rows if not any(x for x in r[2:])] if not user else [],
            "custom_rule_failures": failures,
            "notes": ["Day boundaries are UTC.", "'_now' columns are today's snapshot, not the day's change.",
                      "Custom rules count records whose date field falls on this day."],
        })

    def get_user_activity_log(self, user: str, days: int = 7, limit: int = 200) -> dict:
        ctx = self.ctx()
        rep = ctx.scope.resolve(user)
        days = min(max(int(days), 1), MAX_DAYS)
        limit = min(max(int(limit), 1), MAX_LIMIT)
        w = Window.last_days(days)
        log = build_activity_log(ctx.sf, rep.id, rep.time_zone, w, limit)
        return _clean({"rep": rep.public(ctx.masked), "period": w.describe()} | log)

    def compare_periods(self, user: str, days: int | None = None, defs: dict | None = None) -> dict:
        ctx = self.ctx(defs)
        rep = ctx.scope.resolve(user)
        cur_w = ctx.window(days)
        prev_w = cur_w.previous()
        sections = ("logins", "event_monitoring", "activity", "leads", "stages", "outcomes", "custom_rules")
        cur = collect(ctx, [rep], cur_w, sections)[rep.id]
        prev = collect(ctx, [rep], prev_w, sections)[rep.id]
        # activities_per_open_opp needs today's pipeline for both periods
        pipe = collect(ctx, [rep], cur_w, ("pipeline",))[rep.id].get("pipeline")
        cur["pipeline"] = prev["pipeline"] = pipe
        in_playbook = set((ctx.playbook(rep.playbook).get("metrics") or {}).keys()) if ctx.use_targets else set()
        trends = {}
        for name, metric in METRICS.items():
            if metric.snapshot:
                continue
            t = trend(name, metric.extract(cur), metric.extract(prev))
            if t["current"] is None and t["previous"] is None:
                continue
            t["in_playbook"] = name in in_playbook
            trends[name] = t
        for rid, res in (cur.get("custom_rules") or {}).items():
            before = (prev.get("custom_rules") or {}).get(rid) or {}
            a, b = res.get("compliance_pct"), before.get("compliance_pct")
            if a is None and b is None:
                continue
            change = None if a is None or b is None else round(a - b, 1)
            direction = "n/a" if change is None else "flat" if change == 0 else "improved" if change > 0 else "worsened"
            trends[f"custom_rule:{rid}"] = {"current": a, "previous": b, "change": change, "trend": direction}
        return _clean(
            self._header(ctx, rep, cur_w)
            | {
                "previous_period": prev_w.describe(),
                "trends": trends,
                "note": "Snapshot metrics (open pipeline, overdue tasks, stale leads) have no history and are excluded.",
            }
        )


def _flatten_sections(snap: dict):
    for key, val in snap.items():
        if key.startswith("_") or not isinstance(val, dict):
            continue
        if key == "adoption":
            for sub, sv in val.items():
                yield f"adoption.{sub}", sv
            continue
        yield key, val
        if key == "activity" and isinstance(val.get("account_coverage"), dict):
            yield "activity.account_coverage", val["account_coverage"]
        if key == "custom_rules" and val.get("available") is not False:
            for rid, rv in val.items():
                yield f"custom_rules.{rid}", rv


def _rule_cells(snap: dict, rule_ids: list[str]) -> list:
    if not rule_ids:
        return []
    res = snap.get("custom_rules") or {}
    if res.get("available") is False:
        return [None] * len(rule_ids) + [None]
    cells = [(res.get(rid) or {}).get("compliance_pct") for rid in rule_ids]
    return cells + [sum(1 for rid in rule_ids if (res.get(rid) or {}).get("verdict") == "not met")]


def day_window(day: str) -> Window:
    """One UTC calendar day: 'yesterday' (default), 'today' (so far) or YYYY-MM-DD."""
    now = datetime.now(timezone.utc)
    key = (day or "yesterday").strip().lower()
    if key == "today":
        d = now.date()
    elif key == "yesterday":
        d = now.date() - timedelta(days=1)
    else:
        try:
            d = date.fromisoformat(key)
        except ValueError:
            raise ValueError("day must be 'yesterday', 'today' or a date like 2026-12-10") from None
        if d > now.date() or (now.date() - d).days > 90:
            raise ValueError("day must be today or within the last 90 days")
    start = datetime.combine(d, time.min, tzinfo=timezone.utc)
    return Window(start, start + timedelta(days=1), now)


def _dig(snap: dict, *path):
    cur = snap
    for p in path:
        if not isinstance(cur, dict) or cur.get("available") is False:
            return None
        cur = cur.get(p)
    return cur
