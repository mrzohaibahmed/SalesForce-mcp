"""Orchestration behind the MCP tools. Nothing here is persisted between calls except the
Salesforce session; config.yaml and playbooks.yaml are re-read on every call."""
from __future__ import annotations

import logging

from collections import Counter
from dataclasses import dataclass, field
from typing import Callable

from . import collectors as c
from .activity_log import MAX_DAYS, MAX_LIMIT, build_activity_log
from .evaluation import METRICS, scorecard, trend
from .definitions import apply_definitions
from .periods import Window
from .practices import practices_path
from .settings import ConfigError, load_config, load_playbooks
from .sf import AuthError, ReadOnlySalesforce, SalesforceAccessError, build_client
from .users import Rep, Scope, load_scope

log = logging.getLogger(__name__)

ALL_SECTIONS = ("logins", "event_monitoring", "activity", "leads", "pipeline", "stages", "outcomes", "team")


@dataclass
class Ctx:
    sf: ReadOnlySalesforce
    cfg: dict
    playbooks: dict
    cache: dict = field(default_factory=dict)
    definitions: dict = field(default_factory=dict)
    _scope: Scope | None = None
    _stages: c.StageInfo | None = None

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

    def standard(self) -> dict:
        """What reps are judged against: the practices document and/or numeric playbook targets."""
        path = practices_path(self.cfg)
        doc = path.name if path else None
        if doc and self.has_targets:
            how = "Judge against the sales practices document (read it with get_sales_practices); the scorecard adds fixed targets from playbooks.yaml."
        elif doc:
            how = ("Judge every expectation against the sales practices document: read it with get_sales_practices and "
                   "compare each practice to these metrics. There are no fixed targets; do not invent thresholds.")
        elif self.has_targets:
            how = "No practices document configured; judge against the playbook targets in the scorecard."
        else:
            how = ("No practices document and no targets configured: report the numbers only, without verdicts, and ask "
                   "the user to choose a 'Sales practices document' in the extension settings.")
        return {"practices_document": doc, "numeric_targets": self.has_targets, "how_to_judge": how}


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
    return snaps


class Coach:
    def __init__(self, client_factory: Callable[[dict], ReadOnlySalesforce] = build_client):
        self._client_factory = client_factory
        self._sf: ReadOnlySalesforce | None = None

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
        card, gaps, unknown = scorecard(snap, pb, ctx.cfg["evaluation"]["above_margin_pct"])
        unavailable = sorted(
            f"{sec}: {val.get('reason')}"
            for sec, val in _flatten_sections(snap)
            if isinstance(val, dict) and val.get("available") is False
        )
        out = self._header(ctx, rep, w) | {
            "playbook": {
                "role": rep.playbook,
                "name": pb.get("name", rep.playbook),
                "intended_use": " ".join(str(pb.get("intended_use", "")).split()),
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
        with_targets = ctx.has_targets
        rows, gap_counter = [], Counter()
        get = lambda s, m: METRICS[m].extract(s)  # noqa: E731
        key_metrics = [
            "login_days_per_week", "calls_per_week", "emails_per_week", "meetings_per_week", "overdue_tasks",
            "stale_opps", "opps_past_close_date", "win_rate_pct", "speed_to_lead_median_hours",
        ]
        for rep in reps:
            snap = snaps[rep.id]
            row = [rep.display(ctx.masked), rep.playbook] + [get(snap, m) for m in key_metrics]
            if with_targets:
                _, gaps, _ = scorecard(snap, ctx.playbook(rep.playbook), margin)
                gap_counter.update(gaps)
                row += [len(gaps), ",".join(gaps)]
            rows.append(row)
        columns = ["rep", "role", "login_days_wk", "calls_wk", "emails_wk", "meetings_wk",
                   "overdue_tasks", "stale_opps", "past_close", "win_pct", "speed_to_lead_h"]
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
            "notes": ctx.scope.notes + ["Use evaluate_rep for the full numbers behind any row."],
        }
        return out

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
        sections = ("logins", "event_monitoring", "activity", "leads", "stages", "outcomes")
        cur = collect(ctx, [rep], cur_w, sections)[rep.id]
        prev = collect(ctx, [rep], prev_w, sections)[rep.id]
        # activities_per_open_opp needs today's pipeline for both periods
        pipe = collect(ctx, [rep], cur_w, ("pipeline",))[rep.id].get("pipeline")
        cur["pipeline"] = prev["pipeline"] = pipe
        in_playbook = set((ctx.playbook(rep.playbook).get("metrics") or {}).keys())
        trends = {}
        for name, metric in METRICS.items():
            if metric.snapshot:
                continue
            t = trend(name, metric.extract(cur), metric.extract(prev))
            if t["current"] is None and t["previous"] is None:
                continue
            t["in_playbook"] = name in in_playbook
            trends[name] = t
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
