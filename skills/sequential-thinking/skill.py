#!/usr/bin/env python3
"""Execute the real Sequential Thinking MCP capability; discovery is explicit."""
import argparse
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys

WRAPPER = Path(__file__).with_name("st_call.py")


def validate_thoughts(thoughts):
    if not isinstance(thoughts, list) or not thoughts:
        raise ValueError("stdin must contain a nonempty JSON array of thought objects")
    for item in thoughts:
        if not isinstance(item, dict) or not isinstance(item.get("thought"), str) or not item["thought"].strip():
            raise ValueError("each thought requires nonempty thought text")
        for key in ("thoughtNumber", "totalThoughts"):
            if type(item.get(key)) is not int or item[key] < 1:
                raise ValueError(f"{key} must be a positive integer")
        if type(item.get("nextThoughtNeeded")) is not bool:
            raise ValueError("nextThoughtNeeded must be a boolean")
    return thoughts


def _invoke(payload, timeout):
    process = subprocess.Popen(
        [sys.executable, str(WRAPPER)], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        start_new_session=(os.name == "posix"),
    )
    try:
        stdout, stderr = process.communicate(payload, timeout=timeout)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
        process.communicate()
        raise
    if process.returncode != 0:
        raise RuntimeError(f"Sequential Thinking wrapper exited {process.returncode}: {stderr.strip()}")
    return stdout


def execute(thoughts, timeout=60, runner=None):
    validate_thoughts(thoughts)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be positive")
    stdout = (runner or _invoke)(json.dumps(thoughts), timeout)
    rows = [json.loads(line) for line in stdout.splitlines() if line.strip()]
    if len(rows) != len(thoughts):
        raise RuntimeError("MCP response count does not match the requested thought count")
    results = []
    for index, (row, thought) in enumerate(zip(rows, thoughts), 1):
        if not isinstance(row, dict) or not isinstance(row.get("result"), str):
            raise RuntimeError("MCP wrapper returned a malformed response")
        result = json.loads(row["result"])
        if not isinstance(result, dict):
            raise RuntimeError("MCP tool returned a malformed result")
        if (row.get("thoughtNumber") != thought["thoughtNumber"]
                or result.get("thoughtNumber") != thought["thoughtNumber"]
                or result.get("nextThoughtNeeded") != thought["nextThoughtNeeded"]
                or result.get("thoughtHistoryLength") != index):
            raise RuntimeError("MCP response does not confirm the requested sequential history")
        results.append(result)
    return {
        "skill": "sequential-thinking", "adapter": False,
        "capability_executed": True, "execution_attempted": True,
        "status": "completed", "transport": "mcp-stdio",
        "tool": "sequentialthinking", "results": results,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--execute", action="store_true", help="execute JSON thoughts from stdin (the default)")
    mode.add_argument("--describe", action="store_true", help="describe the entrypoint without executing")
    parser.add_argument("--timeout", type=float, default=60)
    args = parser.parse_args(argv)
    if args.describe:
        print(json.dumps({"skill": "sequential-thinking", "adapter": False,
                          "capability_executed": False, "status": "execution_available",
                          "entrypoint": "skill.py --execute", "input": "JSON thought array on stdin"}))
        return 0
    attempted = False
    try:
        thoughts = validate_thoughts(json.load(sys.stdin))
        if not math.isfinite(args.timeout) or args.timeout <= 0:
            raise ValueError("timeout must be positive")
        attempted = True
        result = execute(thoughts, args.timeout)
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        result = {"skill": "sequential-thinking", "adapter": False,
                  "capability_executed": False, "execution_attempted": attempted,
                  "partial_execution_possible": attempted, "status": "execution_failed",
                  "reason": str(error)}
        print(json.dumps(result))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
