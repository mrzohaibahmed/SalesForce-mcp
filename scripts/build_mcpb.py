"""Build dist/sales-usage-coach.mcpb (uv runtime).

    uv run python scripts/build_mcpb.py

1. Copies the version from pyproject.toml into manifest.json.
2. Checks that uv.lock is in sync (the bundle runs `uv run --frozen`).
3. Runs `mcpb validate` and `mcpb pack` (.mcpbignore decides what is left out).
4. Opens the finished .mcpb and fails if it holds anything that must never ship
   (.env, keys, tests, reports, venv, bundled packages) or misses a required file.
"""
from __future__ import annotations

import fnmatch
import json
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "dist" / "sales-usage-coach.mcpb"
MCPB = "@anthropic-ai/mcpb@2.1.2"

REQUIRED = {"manifest.json", "main.py", "pyproject.toml", "uv.lock", "README.md", "config.yaml",
            "playbooks.yaml", "src/sales_usage_coach/server.py"}
FORBIDDEN_NAMES = [".env", ".env.*", "*.pem", "*.key", "*.mcpb", "conftest.py", "test_*.py", "*.pyc"]
FORBIDDEN_DIRS = ["tests/", "reports/", ".venv/", "venv/", "server/", "build/", "dist/", "scripts/", ".git/"]


def run(cmd: list[str]) -> None:
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True, cwd=ROOT, shell=(sys.platform == "win32" and cmd[0] == "npx"))


def main() -> None:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    manifest_path = ROOT / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest["version"] != version:
        manifest["version"] = version
        manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"manifest.json version set to {version}")

    run(["uv", "lock", "--check"])
    OUT.parent.mkdir(exist_ok=True)
    if OUT.exists():
        OUT.unlink()
    run(["npx", "-y", MCPB, "validate", "manifest.json"])
    run(["npx", "-y", MCPB, "pack", ".", str(OUT)])

    names = [n.replace("\\", "/") for n in zipfile.ZipFile(OUT).namelist()]
    bad = [
        n for n in names
        if any(fnmatch.fnmatch(n.rsplit("/", 1)[-1], p) for p in FORBIDDEN_NAMES)
        or any(n.startswith(d) or f"/{d}" in n for d in FORBIDDEN_DIRS)
    ]
    missing = REQUIRED - set(names)
    if bad or missing:
        OUT.unlink()
        sys.exit(f"Bundle rejected and deleted. Forbidden: {bad} Missing: {sorted(missing)}")
    print(f"\nBuilt {OUT} (version {version}, {OUT.stat().st_size / 1024:.0f} KB, {len(names)} files)")
    for n in sorted(names):
        print("  ", n)


if __name__ == "__main__":
    main()
