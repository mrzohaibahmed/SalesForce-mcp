"""The local rules.yaml: the only file the server writes besides requested reports.

It lives in the folder chosen in the extension settings ('Custom rules folder',
SALES_COACH_RULES_DIR), never inside the bundle. People edit it by hand; approve_rules adds
or enables rules in it. It holds rule definitions only (object/field names, thresholds),
never credentials or record data.
"""
from __future__ import annotations

import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import yaml

from .settings import ConfigError, env

FILE_NAME = "rules.yaml"
MAX_BYTES = 256 * 1024
MAX_RULES = 100
SOURCES = ("manual", "discovered", "pdf")

HEADER = """\
# Sales Usage Coach custom rules (read-only checks on Salesforce records).
# Edit by hand or approve suggestions with the approve_rules tool. A rule only runs when
# enabled: true. Each check is one of required_field, related_record, timing, value_rule.
# See README "Custom rules" for the format. This file never contains credentials.
"""


def rules_dir(cfg: dict | None = None) -> Path | None:
    raw = env("SALES_COACH_RULES_DIR") or ((cfg or {}).get("custom_rules_dir") or "")
    raw = str(raw).replace("${HOME}", str(Path.home())).strip()
    return Path(raw).expanduser() if raw else None


def rules_file(cfg: dict | None = None) -> Path | None:
    folder = rules_dir(cfg)
    if folder is None:
        return None
    base = folder.resolve()
    target = (base / FILE_NAME).resolve()
    if target.parent != base:  # e.g. rules.yaml is a link pointing elsewhere
        raise ConfigError("rules.yaml must be a plain file inside the custom rules folder.")
    return target


def read_rules(cfg: dict | None = None) -> tuple[list[dict], Path | None]:
    """Raw rule dicts and the file they came from. Missing folder/file means no rules."""
    path = rules_file(cfg)
    if path is None or not path.is_file():
        return [], path
    if path.stat().st_size > MAX_BYTES:
        raise ConfigError("rules.yaml is too large (limit 256 KB).")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise ConfigError(f"Cannot read rules.yaml: {type(exc).__name__}. Fix the YAML syntax.") from None
    items = data.get("rules") if isinstance(data, dict) else data
    if items is None:
        items = []
    if not isinstance(items, list):
        raise ConfigError("rules.yaml must contain a list under 'rules:'.")
    if len(items) > MAX_RULES:
        raise ConfigError(f"rules.yaml has {len(items)} rules; the limit is {MAX_RULES}.")
    return items, path


def write_rules(cfg: dict | None, rules: list[dict]) -> Path:
    """Atomically replace rules.yaml in the configured folder."""
    path = rules_file(cfg)
    if path is None:
        raise ConfigError(
            "No custom rules folder is set. Choose a 'Custom rules folder' in the extension's settings "
            "(Claude Desktop > Settings > Extensions > Sales Usage Coach)."
        )
    if len(rules) > MAX_RULES:
        raise ConfigError(f"Too many rules ({len(rules)}); the limit is {MAX_RULES}.")
    text = HEADER + yaml.safe_dump({"rules": rules}, sort_keys=False, allow_unicode=True, width=100)
    data = text.encode("utf-8")
    if len(data) > MAX_BYTES:
        raise ConfigError("rules.yaml would be larger than 256 KB.")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".rules-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path


def today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
