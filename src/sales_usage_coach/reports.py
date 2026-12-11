"""Write a report only when explicitly asked, only into the configured folder."""
from __future__ import annotations

import re
from pathlib import Path

from .settings import ConfigError

MAX_BYTES = 1_000_000
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,99}$")
WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def save_report(cfg: dict, filename: str, content: str, overwrite: bool = False) -> dict:
    folder = (cfg.get("reports") or {}).get("output_dir") or ""
    if not folder:
        raise ConfigError(
            "Report saving is disabled. Choose a 'Reports folder' in the extension's settings in "
            "Claude Desktop, or set reports.output_dir in config.yaml (or SALES_COACH_REPORTS_DIR)."
        )
    name = (filename or "").strip()
    if not NAME_RE.match(name) or ".." in name:
        raise ValueError("filename may only contain letters, digits, spaces, '_', '-', '.' (no folders).")
    if name.split(".")[0].strip().upper() in WINDOWS_RESERVED or name.endswith((" ", ".")):
        raise ValueError("filename is a reserved device name or ends with a space/dot.")
    if not name.lower().endswith(".md"):
        name += ".md"
    data = (content or "").encode("utf-8")
    if not data.strip():
        raise ValueError("content is empty")
    if len(data) > MAX_BYTES:
        raise ValueError("content is larger than 1 MB")
    base = Path(folder).expanduser().resolve()
    target = (base / name).resolve()
    if target.parent != base:
        raise ValueError("filename must not point outside the reports folder")
    if target.exists() and not overwrite:
        raise FileExistsError(f"{target.name} already exists; pass overwrite=true to replace it.")
    base.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return {"saved": str(target), "bytes": len(data)}
