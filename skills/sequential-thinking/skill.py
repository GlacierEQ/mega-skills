#!/usr/bin/env python3
"""Execute the real Sequential Thinking MCP server over one stdio session."""
from __future__ import annotations

import argparse
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

TOOL = "sequentialthinking"
PACKAGE = "@modelcontextprotocol/server-sequential-thinking"


def validate_steps(steps):
    if not isinstance(steps, list) or not steps:
        raise ValueError("input must be a nonempty JSON array of thought objects")
    for step in steps:
        if not isinstance(step, dict) or not isinstance(step.get("thought"), str) or not step["thought"].strip():
            raise ValueError("each step requires a nonempty thought string")
        for key in ("thoughtNumber", "totalThoughts"):
            if type(step.get(key)) is not int or step[key] < 1:
                raise ValueError(f"{key} must be a positive integer")
        if type(step.get("nextThoughtNeeded")) is not bool:
            raise ValueError("nextThoughtNeeded must be boolean")
    return steps


def server_command():
    configured = os.environ.get("SEQUENTIAL_THINKING_MCP_COMMAND")
    if configured:
        argv = json.loads(configured)
        if not isinstance(argv, list) or not argv or not all(isinstance(x, str) and x for x in argv):
            raise ValueError("SEQUENTIAL_THINKING_MCP_COMMAND must be a JSON argv array")
        return argv
    binary = shutil.which("mcp-server-sequential-thinking")
    return [binary] if binary else ["npx", "--no-install", PACKAGE]


def execute(steps, argv, timeout):
    steps = validate_steps(steps)
    deadline = time.monotonic() + timeout
    messages = queue.Queue()
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, encoding="utf-8", bufsize=1)

    def read_stdout():
        try:
            for line in proc.stdout:
                messages.put(line)
        finally:
            messages.put(None)

    reader = threading.Thread(target=read_stdout, daemon=True)
    reader.start()

    def send(method, params=None, request_id=None):
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        if request_id is not None:
            message["id"] = request_id
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()
        if request_id is None:
            return None
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"MCP response timed out: {method}")
            try:
                line = messages.get(timeout=remaining)
            except queue.Empty as exc:
                raise TimeoutError(f"MCP response timed out: {method}") from exc
            if line is None:
                raise RuntimeError(f"MCP server closed stdout during {method}")
            try:
                reply = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(reply, dict) or reply.get("id") != request_id:
                continue
            if "error" in reply or not isinstance(reply.get("result"), dict):
                raise RuntimeError(f"MCP request failed: {method}")
            return reply["result"]

    try:
        init = send("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                   "clientInfo": {"name": "glaciereq-sequential-thinking", "version": "1.0.0"}}, 1)
        send("notifications/initialized")
        tools = send("tools/list", {}, 2)
        if not any(isinstance(tool, dict) and tool.get("name") == TOOL for tool in tools.get("tools", [])):
            raise RuntimeError("configured MCP server does not advertise sequentialthinking")
        results = []
        for index, step in enumerate(steps, 3):
            response = send("tools/call", {"name": TOOL, "arguments": step}, index)
            if response.get("isError"):
                raise RuntimeError(f"Sequential Thinking failed at request {index - 2}")
            result = response.get("structuredContent")
            if not isinstance(result, dict):
                result = None
                for part in response.get("content", []):
                    if not isinstance(part, dict) or part.get("type") != "text":
                        continue
                    try:
                        candidate = json.loads(part.get("text", ""))
                    except (TypeError, json.JSONDecodeError):
                        continue
                    if isinstance(candidate, dict) and "thoughtNumber" in candidate:
                        result = candidate
                        break
            if not isinstance(result, dict) or result.get("thoughtNumber") != step["thoughtNumber"]:
                raise RuntimeError(f"missing or mismatched Sequential Thinking response at request {index - 2}")
            if result.get("nextThoughtNeeded") is not step["nextThoughtNeeded"]:
                raise RuntimeError(f"MCP continuation mismatch at request {index - 2}")
            results.append(result)
        return {"skill": "sequential-thinking", "capability_executed": True,
                "status": "executed", "server": init.get("serverInfo", {}),
                "tool": TOOL, "calls_completed": len(results), "results": results}
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        reader.join(timeout=1)
        proc.stdout.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, help="JSON array; default is stdin")
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument("--execute", action="store_true", help="Compatibility flag; execution is already the default")
    parser.add_argument("--json", action="store_true", help="JSON output is the default")
    args = parser.parse_args()
    try:
        if not 0 < args.timeout <= 600:
            raise ValueError("timeout must be in (0, 600] seconds")
        steps = json.loads(args.input.read_text(encoding="utf-8")) if args.input else json.load(sys.stdin)
        result = execute(steps, server_command(), args.timeout)
    except (ValueError, OSError, RuntimeError, TimeoutError) as exc:
        print(json.dumps({"skill": "sequential-thinking", "status": "failed", "error": str(exc)}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
