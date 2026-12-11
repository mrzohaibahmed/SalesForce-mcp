"""Configuration (config.yaml, playbooks.yaml) and environment (.env / OS keychain)."""
from __future__ import annotations

import copy
import logging
import os
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
KEYRING_SERVICE = "sales-usage-coach"
SECRET_ENV_KEYS = ("SF_CLIENT_SECRET", "SF_CLIENT_ID")

DEFAULT_CONFIG: dict[str, Any] = {
    "period_days": 30,
    "scope": {"profiles": [], "roles": [], "public_groups": []},
    "stale_opp_days": 14,
    "stale_lead_days": 30,
    "lead_sla_hours": 24,
    "leads": {"lead_sources": [], "closed_statuses": ["Closed - Not Converted"]},
    "opportunity": {
        "required_fields": ["Amount", "NextStep", "CloseDate"],
        "renewal_types": [],
        "upsell_types": [],
        "stage_order": [],
    },
    "event_monitoring": {"enabled": True, "max_files": 120},
    "evaluation": {"above_margin_pct": 20},
    "masking": {"mask_names": False},
    "reports": {"output_dir": ""},
    "playbooks_file": "playbooks.yaml",
    "practices_file": "",
    "salesforce": {"api_version": "62.0"},
}


class ConfigError(Exception):
    """Configuration is missing or invalid. Message is safe to show to the user."""


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _truthy(value: Any) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def env(name: str) -> str | None:
    """Read an env var; treat empty values and unfilled ${...} placeholders (e.g. an optional
    MCP Bundle user_config left blank) as not set."""
    value = os.environ.get(name)
    if value is None:
        return None
    value = value.strip()
    if not value or (value.startswith("${") and value.endswith("}")):
        return None
    return value


def load_env() -> None:
    """Load .env from the project root (Claude Desktop starts us with an unknown cwd).
    Values already in the environment (e.g. from the MCP Bundle) win."""
    load_dotenv(PROJECT_ROOT / ".env", override=False)


CONFIG_FILES = ("config.yaml", "playbooks.yaml")

# env var -> (config section, key); set from the extension's settings form
LIST_OVERRIDES = {
    "SALES_COACH_PROFILES": ("scope", "profiles"),
    "SALES_COACH_ROLES": ("scope", "roles"),
    "SALES_COACH_GROUPS": ("scope", "public_groups"),
    "SALES_COACH_RENEWAL_TYPES": ("opportunity", "renewal_types"),
    "SALES_COACH_UPSELL_TYPES": ("opportunity", "upsell_types"),
    "SALES_COACH_LEAD_CLOSED_STATUSES": ("leads", "closed_statuses"),
}


# playbook role -> env var set from the extension's settings form (comma-separated Role/Profile names)
ROLE_ENV = {
    "sdr": "SALES_COACH_SDR_ROLES",
    "account_executive": "SALES_COACH_AE_ROLES",
    "account_manager": "SALES_COACH_AM_ROLES",
    "sales_manager": "SALES_COACH_MANAGER_ROLES",
}


def env_list(name: str) -> list[str] | None:
    """Comma-separated env value as a list; None when not set (so config.yaml is used)."""
    value = env(name)
    if value is None:
        return None
    items = [v.strip() for v in value.split(",") if v.strip()]
    return items or None


def config_path() -> Path:
    """SALES_COACH_CONFIG (a file) > SALES_COACH_CONFIG_DIR (a folder) > project root."""
    explicit = env("SALES_COACH_CONFIG")
    if explicit:
        return Path(explicit).expanduser()
    folder = env("SALES_COACH_CONFIG_DIR")
    if folder:
        return Path(folder).expanduser() / "config.yaml"
    return PROJECT_ROOT / "config.yaml"


def seed_config_dir() -> list[str]:
    """If SALES_COACH_CONFIG_DIR is set, copy the default config.yaml/playbooks.yaml there when
    they are missing. Existing files are never overwritten. Returns the files created."""
    folder = env("SALES_COACH_CONFIG_DIR")
    if not folder:
        return []
    defaults = Path(env("SALES_COACH_DEFAULTS_DIR") or PROJECT_ROOT)
    target = Path(folder).expanduser()
    created = []
    for name in CONFIG_FILES:
        dest, src = target / name, defaults / name
        if not dest.exists() and src.exists():
            target.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(src.read_bytes())
            created.append(str(dest))
    return created


def _read_yaml(path: Path) -> dict:
    if not path.exists():
        raise ConfigError(f"Config file not found: {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"Could not parse {path.name}: {exc}") from None
    if not isinstance(data, dict):
        raise ConfigError(f"{path.name} must contain a mapping at the top level")
    return data


def load_config(path: Path | None = None) -> dict:
    path = path or config_path()
    cfg = _deep_merge(DEFAULT_CONFIG, _read_yaml(path))
    cfg["_dir"] = str(path.parent)
    env_mask = env("MASK_NAMES")
    if env_mask is not None:
        cfg["masking"]["mask_names"] = _truthy(env_mask)
    env_reports = env("SALES_COACH_REPORTS_DIR")
    if env_reports:
        cfg["reports"]["output_dir"] = env_reports.replace("${HOME}", str(Path.home()))
    # One form field for the sales team: names matched against Profile OR Role.
    team = env_list("SALES_COACH_TEAM")
    if team:
        cfg["scope"]["profiles"] = sorted(set(cfg["scope"].get("profiles") or []) | set(team))
        cfg["scope"]["roles"] = sorted(set(cfg["scope"].get("roles") or []) | set(team))
    # Values from the Claude Desktop settings form (comma-separated) override config.yaml.
    for var, (section, key) in LIST_OVERRIDES.items():
        values = env_list(var)
        if values is not None:
            cfg[section][key] = values
    days = cfg.get("period_days")
    if not isinstance(days, int) or days < 1:
        raise ConfigError("period_days must be a positive integer")
    return cfg


def load_playbooks(cfg: dict) -> dict:
    path = Path(cfg["playbooks_file"])
    if not path.is_absolute():
        path = Path(cfg.get("_dir", PROJECT_ROOT)) / path
    data = _read_yaml(path)
    roles = data.get("roles")
    if not isinstance(roles, dict) or not roles:
        raise ConfigError(f"{path.name} must define at least one role under 'roles'")
    mapping = data.get("role_mapping") or {}
    default = mapping.get("default")
    if default and default not in roles:
        raise ConfigError(f"role_mapping.default '{default}' is not a role in {path.name}")
    for rule in mapping.get("rules") or []:
        if rule.get("playbook") not in roles:
            raise ConfigError(f"role_mapping rule {rule} points to unknown playbook")
        if rule.get("field") not in ("role", "profile"):
            raise ConfigError(f"role_mapping rule {rule}: field must be 'role' or 'profile'")
    for user, pb in (mapping.get("users") or {}).items():
        if pb not in roles:
            raise ConfigError(f"role_mapping.users['{user}'] points to unknown playbook '{pb}'")
    # Role names entered in the extension's settings form come first (longest name first, so
    # "Account Manager" wins over "Manager"); they match a user's Role or Profile name.
    form_rules = []
    for key, var in ROLE_ENV.items():
        if key in roles:
            for name in env_list(var) or []:
                form_rules += [{"field": f, "contains": name, "playbook": key} for f in ("role", "profile")]
    if form_rules:
        form_rules.sort(key=lambda r: -len(r["contains"]))
        mapping["rules"] = form_rules + list(mapping.get("rules") or [])
        data["role_mapping"] = mapping
    return data


def get_secret(name: str) -> str | None:
    """Read a secret from the environment, falling back to the OS keychain if installed."""
    value = env(name)
    if value:
        return value
    try:
        import keyring  # optional dependency
    except ImportError:
        return None
    try:
        return keyring.get_password(KEYRING_SERVICE, name)
    except Exception:  # keychain locked / no backend: treat as not set
        return None


class RedactSecretsFilter(logging.Filter):
    """Belt-and-braces: scrub any known secret value from log records."""

    def __init__(self, secrets: list[str]):
        super().__init__()
        self._secrets = [s for s in secrets if s and len(s) >= 6]

    def add(self, secret: str | None) -> None:
        if secret and len(secret) >= 6 and secret not in self._secrets:
            self._secrets.append(secret)

    def filter(self, record: logging.LogRecord) -> bool:
        if self._secrets:
            msg = record.getMessage()
            for secret in self._secrets:
                msg = msg.replace(secret, "***")
            record.msg, record.args = msg, None
        return True


REDACTOR = RedactSecretsFilter([])


def setup_logging() -> None:
    """Log to stderr only (stdout carries the MCP protocol); quiet HTTP libraries."""
    handler = logging.StreamHandler()
    handler.addFilter(REDACTOR)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)
    for noisy in ("urllib3", "requests", "simple_salesforce"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    for key in SECRET_ENV_KEYS:
        REDACTOR.add(env(key))
