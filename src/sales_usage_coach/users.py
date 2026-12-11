"""Sales-team scope, playbook role mapping and name masking."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .settings import env
from .sf import ReadOnlySalesforce, id_list, soql_list, soql_str


class UserNotFound(Exception):
    pass


@dataclass
class Rep:
    id: str
    name: str
    username: str
    profile: str | None
    role: str | None
    manager_id: str | None
    manager_name: str | None
    last_login: str | None
    playbook: str
    time_zone: str | None = None
    label: str = ""          # "Rep 01" etc.
    manager_label: str | None = None

    def display(self, masked: bool) -> str:
        return self.label if masked else self.name

    def public(self, masked: bool) -> dict:
        out = {
            "rep": self.display(masked),
            "user_id": self.id,
            "profile": self.profile,
            "role": self.role,
            "manager": (self.manager_label if masked else self.manager_name),
            "last_login": self.last_login,
            "playbook_role": self.playbook,
        }
        if not masked:
            out["username"] = self.username
        return out


@dataclass
class Scope:
    reps: list[Rep]
    masked: bool
    notes: list[str] = field(default_factory=list)

    def resolve(self, ident: str) -> Rep:
        """Find a rep by user id (15/18), username, masked label or exact name."""
        ident = (ident or "").strip()
        if not ident:
            raise UserNotFound("Pass a user id, username or rep label (e.g. 'Rep 03').")
        low = ident.lower()
        for rep in self.reps:
            if re.fullmatch(r"[a-zA-Z0-9]{15}([a-zA-Z0-9]{3})?", ident) and rep.id[:15] == ident[:15]:
                return rep
            if rep.username.lower() == low or rep.label.lower() == low:
                return rep
            if not self.masked and rep.name.lower() == low:
                return rep
        raise UserNotFound(
            f"'{ident}' is not an active user in scope. "
            "Use list_sales_users to see who is reviewed."
        )

    def direct_reports(self, manager_id: str) -> list[Rep]:
        return [r for r in self.reps if r.manager_id == manager_id]


def map_playbook(profile: str | None, role: str | None, username: str, playbooks: dict) -> str:
    mapping = playbooks.get("role_mapping") or {}
    users = {k.lower(): v for k, v in (mapping.get("users") or {}).items()}
    if username.lower() in users:
        return users[username.lower()]
    for rule in mapping.get("rules") or []:
        value = role if rule["field"] == "role" else profile
        if value and str(rule.get("contains", "")).lower() in value.lower():
            return rule["playbook"]
    default = mapping.get("default")
    if default:
        return default
    return next(iter(playbooks["roles"]))


def load_scope(sf: ReadOnlySalesforce, cfg: dict, playbooks: dict) -> Scope:
    scope_cfg = cfg.get("scope") or {}
    profiles = [p for p in scope_cfg.get("profiles") or [] if p]
    roles = [r for r in scope_cfg.get("roles") or [] if r]
    groups = [g for g in scope_cfg.get("public_groups") or [] if g]
    notes: list[str] = []
    conditions = []
    all_users = not (profiles or roles or groups)
    if profiles:
        conditions.append(f"Profile.Name IN {soql_list(profiles)}")
    if roles:
        conditions.append(f"UserRole.Name IN {soql_list(roles)}")
    if groups:
        members = sf.query(
            "SELECT UserOrGroupId FROM GroupMember WHERE Group.DeveloperName IN " + soql_list(groups)
        )
        user_ids = sorted({m["UserOrGroupId"] for m in members if str(m["UserOrGroupId"]).startswith("005")})
        if len(user_ids) < len(members):
            notes.append("Nested groups/roles inside the public group are not expanded; direct user members only.")
        if user_ids:
            conditions.append(f"Id IN {id_list(user_ids)}")
        elif not (profiles or roles):
            notes.append("The configured public group(s) have no direct user members.")
    if not conditions and not all_users:
        return Scope([], bool(cfg["masking"]["mask_names"]), notes)
    # Only real people: active, full-license (Standard) users. Portal, guest and automated users
    # have other UserTypes. The integration user the tool logs in as is never reviewed.
    where = "IsActive = true AND UserType = 'Standard'"
    integration_user = env("SF_USERNAME")
    if integration_user:
        where += f" AND Username != {soql_str(integration_user)}"
    if all_users:
        notes.append("All active users are in scope (no profile/role filter configured).")
    else:
        where += " AND (" + " OR ".join(conditions) + ")"
    rows = sf.query(
        "SELECT Id, Name, Username, Profile.Name, UserRole.Name, ManagerId, Manager.Name, LastLoginDate, TimeZoneSidKey "
        f"FROM User WHERE {where} ORDER BY Id"
    )
    reps = []
    for r in rows:
        profile = (r.get("Profile") or {}).get("Name")
        role = (r.get("UserRole") or {}).get("Name")
        reps.append(
            Rep(
                id=r["Id"],
                name=r.get("Name") or "",
                username=r.get("Username") or "",
                profile=profile,
                role=role,
                manager_id=r.get("ManagerId"),
                manager_name=(r.get("Manager") or {}).get("Name"),
                last_login=r.get("LastLoginDate"),
                playbook=map_playbook(profile, role, r.get("Username") or "", playbooks),
                time_zone=r.get("TimeZoneSidKey"),
            )
        )
    apply_labels(reps)
    return Scope(reps, bool(cfg["masking"]["mask_names"]), notes)


def apply_labels(reps: list[Rep]) -> None:
    """Stable labels: sorted by user Id. Managers outside scope get 'Manager NN'."""
    width = max(2, len(str(len(reps))))
    by_id = {}
    for i, rep in enumerate(sorted(reps, key=lambda r: r.id), start=1):
        rep.label = f"Rep {i:0{width}d}"
        by_id[rep.id] = rep.label
    outside = sorted({r.manager_id for r in reps if r.manager_id and r.manager_id not in by_id})
    outside_labels = {mid: f"Manager {i:02d}" for i, mid in enumerate(outside, start=1)}
    for rep in reps:
        if rep.manager_id:
            rep.manager_label = by_id.get(rep.manager_id) or outside_labels.get(rep.manager_id)
