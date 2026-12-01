#!/usr/bin/env python3
"""Compatibility entry point that executes the actual MCP-backed skill."""
from pathlib import Path
import runpy

if __name__ == "__main__":
    runpy.run_path(str(Path(__file__).resolve().parents[1] / "skill.py"), run_name="__main__")
