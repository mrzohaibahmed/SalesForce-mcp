"""MCP Bundle entry point (uv runtime): `uv run --frozen --no-dev --directory <bundle> main.py`.

Claude Desktop creates the environment from pyproject.toml / uv.lock; this script only starts
sales_usage_coach.server over stdio. src/ is put on sys.path so it also works if the project
itself was not installed into that environment.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))

from sales_usage_coach.server import main  # noqa: E402

main()
