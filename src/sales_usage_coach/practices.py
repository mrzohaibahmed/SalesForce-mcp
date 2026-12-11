"""The optional "sales practices" document: how a sales user is expected to use Salesforce.

The user picks a PDF (or .txt/.md) in the extension settings. Its text is extracted locally and
handed to Claude through the get_sales_practices tool, so verdicts can cite the team's own
practices alongside the measurable playbook targets. The file is only read, never modified.
"""
from __future__ import annotations

from pathlib import Path

from .settings import ConfigError, env

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_PAGES = 300
DEFAULT_CHARS = 15_000
MAX_CHARS = 50_000
ALLOWED = {".pdf", ".txt", ".md"}

_cache: dict[tuple[str, float, int], tuple[str, int]] = {}


def practices_path(cfg: dict) -> Path | None:
    value = env("SALES_COACH_PRACTICES_FILE") or (cfg.get("practices_file") or "").strip()
    if not value:
        return None
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path(cfg.get("_dir", ".")) / path
    return path


def _extract(path: Path) -> tuple[str, int]:
    """Return (text, pages). Cached per file path + modification time + size."""
    stat = path.stat()
    key = (str(path.resolve()), stat.st_mtime, stat.st_size)
    if key in _cache:
        return _cache[key]
    if path.suffix.lower() == ".pdf":
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError

        try:
            reader = PdfReader(str(path))
            if reader.is_encrypted:
                try:
                    reader.decrypt("")
                except Exception:
                    raise ConfigError("The practices PDF is password-protected. Save an unprotected copy.") from None
            pages = reader.pages[:MAX_PAGES]
            parts = []
            for i, page in enumerate(pages, start=1):
                text = (page.extract_text() or "").strip()
                if text:
                    parts.append(f"[Page {i}]\n{text}")
        except ConfigError:
            raise
        except (PdfReadError, Exception) as exc:  # damaged/unusual PDFs raise various types
            raise ConfigError(f"Could not read the practices PDF ({type(exc).__name__}: {exc})") from None
        result = ("\n\n".join(parts), len(reader.pages))
    else:
        result = (path.read_text(encoding="utf-8", errors="replace"), 1)
    _cache.clear()  # keep only the current document in memory
    _cache[key] = result
    return result


def get_practices(cfg: dict, offset: int = 0, max_chars: int = DEFAULT_CHARS) -> dict:
    path = practices_path(cfg)
    if path is None:
        return {
            "configured": False,
            "message": "No sales practices document configured. Judge reps against the playbook "
            "intended_use and targets only. (Add one under 'Sales practices document' in the "
            "extension settings.)",
        }
    if not path.is_file():
        raise ConfigError(f"Sales practices document not found: {path.name}. Pick the file again in the extension settings.")
    if path.suffix.lower() not in ALLOWED:
        raise ConfigError("The sales practices document must be a .pdf, .txt or .md file.")
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ConfigError("The sales practices document is larger than 20 MB.")
    text, pages = _extract(path)
    if not text.strip():
        raise ConfigError(
            "No text could be extracted from the practices PDF (it may be a scanned image). "
            "Export it as a text-based PDF or save it as .txt."
        )
    offset = max(0, int(offset))
    max_chars = min(max(1000, int(max_chars)), MAX_CHARS)
    chunk = text[offset : offset + max_chars]
    end = offset + len(chunk)
    return {
        "configured": True,
        "document": path.name,
        "pages": pages,
        "total_chars": len(text),
        "offset": offset,
        "next_offset": end if end < len(text) else None,
        "text": chunk,
        "note": "Reference material written by the sales team: use it as the standard for intended use. "
        "Practices that no tool measures cannot be verified from Salesforce data; say so.",
    }
