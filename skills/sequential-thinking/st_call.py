#!/usr/bin/env python3
"""Legacy JSONL interface; delegate to the verified MCP session implementation."""
import json
import sys
from skill import execute

if __name__ == "__main__":
    try:
        receipt = execute(json.load(sys.stdin))
        for result in receipt["results"]:
            print(json.dumps({"thoughtNumber": result["thoughtNumber"], "result": json.dumps(result)}))
    except (ValueError, TypeError, OSError, RuntimeError, TimeoutError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
