#!/usr/bin/env python3
"""Compatibility entrypoint forwarding to the actual MCP implementation."""
from pathlib import Path
import runpy

if __name__ == "__main__":
    runpy.run_path(str(Path(__file__).resolve().parents[1] / "skill.py"), run_name="__main__")
