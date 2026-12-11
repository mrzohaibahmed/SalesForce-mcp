"""The bundle manifest must list exactly the tools/prompts the server registers."""
import asyncio
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_manifest_matches_server():
    from sales_usage_coach.server import mcp

    manifest = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))
    tools = {t.name for t in asyncio.run(mcp.list_tools())}
    prompts = {p.name for p in asyncio.run(mcp.list_prompts())}
    assert {t["name"] for t in manifest["tools"]} == tools
    assert {p["name"] for p in manifest["prompts"]} == prompts


def test_manifest_secret_is_sensitive_and_env_wired():
    manifest = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))
    uc, env = manifest["user_config"], manifest["server"]["mcp_config"]["env"]
    assert uc["sf_client_secret"]["sensitive"] is True
    for key in uc:
        assert f"${{user_config.{key}}}" in env.values(), key
    server = manifest["server"]
    assert manifest["manifest_version"] == "0.4" and server["type"] == "uv"
    assert server["mcp_config"]["args"] == ["run", "--frozen", "--no-dev", "--directory", "${__dirname}", server["entry_point"]]
    assert (ROOT / server["entry_point"]).exists()
    assert "config_dir" not in uc and "SALES_COACH_CONFIG_DIR" not in env   # form-only setup


def test_form_fields_only_document_is_optional():
    manifest = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))
    uc = manifest["user_config"]
    assert list(uc) == ["sf_domain", "sf_client_id", "sf_client_secret", "sf_username", "practices_file", "rules_dir"]
    assert [k for k, f in uc.items() if f["required"] is not True] == ["practices_file", "rules_dir"]
    assert uc["rules_dir"]["type"] == "directory"
    assert manifest["server"]["mcp_config"]["env"]["SALES_COACH_RULES_DIR"] == "${user_config.rules_dir}"
