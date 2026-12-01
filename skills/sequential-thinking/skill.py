#!/usr/bin/env python3
"""Execute the pinned Sequential Thinking MCP capability, not an adapter."""
from __future__ import annotations

import argparse
import json
import math
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

TOOL = "sequentialthinking"
PACKAGE = "@modelcontextprotocol/server-sequential-thinking@2.2.0"
SERVER = {"name": "sequential-thinking-server", "version": "2.2.0"}


def validate_thoughts(thoughts):
    if not isinstance(thoughts, list) or not thoughts:
        raise ValueError("input must be a nonempty JSON array of thought objects")
    for step in thoughts:
        if not isinstance(step, dict) or not isinstance(step.get("thought"), str) or not step["thought"].strip():
            raise ValueError("each thought requires nonempty thought text")
        for key in ("thoughtNumber", "totalThoughts"):
            if type(step.get(key)) is not int or step[key] < 1:
                raise ValueError(f"{key} must be a positive integer")
        if type(step.get("nextThoughtNeeded")) is not bool:
            raise ValueError("nextThoughtNeeded must be boolean")
    return thoughts


def server_command():
    configured = os.environ.get("SEQUENTIAL_THINKING_MCP_COMMAND")
    if configured:
        argv = json.loads(configured)
        if not isinstance(argv, list) or not argv or not all(isinstance(x, str) and x for x in argv):
            raise ValueError("SEQUENTIAL_THINKING_MCP_COMMAND must be a JSON argv array")
        return argv
    binary = shutil.which("mcp-server-sequential-thinking")
    if binary:
        return [binary]
    return ["npx", "--no-install", PACKAGE]


def _terminate(proc):
    # Own the launched process group, not unrelated processes. Kill remaining
    # descendants even if an npm launcher exited before its child server.
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    elif proc.poll() is None:
        proc.kill()
    proc.wait(timeout=2)


def _tool_result(response, step, index):
    if response.get("isError", False) is not False:
        raise RuntimeError(f"Sequential Thinking tool error at call {index}")
    result = response.get("structuredContent")
    text_results = []
    for part in response.get("content", []):
        if not isinstance(part, dict) or part.get("type") != "text":
            continue
        try:
            candidate = json.loads(part.get("text", ""))
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(candidate, dict) and "thoughtNumber" in candidate:
            text_results.append(candidate)
    if result is None and text_results:
        result = text_results[0]
    if not isinstance(result, dict) or any(value != result for value in text_results):
        raise RuntimeError(f"missing or conflicting MCP result at call {index}")
    expected = {"thoughtNumber": step["thoughtNumber"],
                "totalThoughts": max(step["thoughtNumber"], step["totalThoughts"]),
                "nextThoughtNeeded": step["nextThoughtNeeded"],
                "thoughtHistoryLength": index}
    if any(type(result.get(k)) is not type(v) or result[k] != v for k, v in expected.items()):
        raise RuntimeError(f"mismatched Sequential Thinking response/history at call {index}")
    if step.get("branchFromThought") and step.get("branchId"):
        if step["branchId"] not in result.get("branches", []):
            raise RuntimeError(f"MCP branch missing at call {index}")
    return result


def execute(thoughts, timeout=60, *, argv=None):
    steps = validate_thoughts(thoughts)
    if not math.isfinite(timeout) or not 0 < timeout <= 600:
        raise ValueError("timeout must be in (0, 600] seconds")
    deadline = time.monotonic() + timeout
    incoming, outgoing = queue.Queue(), queue.Queue()
    env = dict(os.environ, DISABLE_THOUGHT_LOGGING="true")
    proc = subprocess.Popen(argv or server_command(), stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True, encoding="utf-8", bufsize=1, env=env,
                            start_new_session=(os.name == "posix"))

    def read_stdout():
        try:
            for line in proc.stdout:
                incoming.put(line)
        finally:
            incoming.put(None)

    def write_stdin():
        try:
            while True:
                message = outgoing.get()
                if message is None:
                    break
                proc.stdin.write(message + "\n")
                proc.stdin.flush()
        except (OSError, ValueError):
            incoming.put(None)
        finally:
            proc.stdin.close()

    reader = threading.Thread(target=read_stdout, daemon=True)
    writer = threading.Thread(target=write_stdin, daemon=True)
    reader.start()
    writer.start()

    def send(method, params=None, request_id=None):
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        if request_id is not None:
            message["id"] = request_id
        outgoing.put(json.dumps(message))
        if request_id is None:
            return None
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"MCP response timed out: {method}")
            try:
                line = incoming.get(timeout=remaining)
            except queue.Empty as exc:
                raise TimeoutError(f"MCP response timed out: {method}") from exc
            if line is None:
                raise RuntimeError(f"MCP server closed transport during {method}")
            try:
                reply = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(reply, dict) or reply.get("id") != request_id:
                continue
            if reply.get("jsonrpc") != "2.0" or "error" in reply or not isinstance(reply.get("result"), dict):
                raise RuntimeError(f"MCP request failed: {method}")
            return reply["result"]

    try:
        init = send("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                   "clientInfo": {"name": "glaciereq-sequential-thinking", "version": "1.1.0"}}, 1)
        info = init.get("serverInfo", {})
        if not isinstance(info, dict) or any(info.get(k) != v for k, v in SERVER.items()):
            raise RuntimeError("configured MCP server identity/version does not match the pinned provider")
        send("notifications/initialized")
        tools = send("tools/list", {}, 2)
        if not any(isinstance(tool, dict) and tool.get("name") == TOOL for tool in tools.get("tools", [])):
            raise RuntimeError("configured MCP server does not advertise sequentialthinking")
        results = []
        for index, step in enumerate(steps, 1):
            response = send("tools/call", {"name": TOOL, "arguments": step}, index + 2)
            results.append(_tool_result(response, step, index))
        return {"skill": "sequential-thinking", "adapter": False, "capability_executed": True,
                "execution_attempted": True, "status": "completed", "transport": "mcp-stdio",
                "server": info, "tool": TOOL, "calls_completed": len(results),
                "sequence_finished": not steps[-1]["nextThoughtNeeded"], "results": results}
    finally:
        outgoing.put(None)
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass
        _terminate(proc)
        writer.join(timeout=1)
        reader.join(timeout=1)
        if not reader.is_alive():
            proc.stdout.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--execute", action="store_true", help="execute (default)")
    mode.add_argument("--describe", action="store_true", help="describe only; does not execute")
    parser.add_argument("--input", type=Path, help="JSON array; default stdin")
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument("--json", action="store_true", help="JSON output (default)")
    args = parser.parse_args(argv)
    if args.describe:
        print(json.dumps({"skill": "sequential-thinking", "adapter": False,
                          "capability_executed": False, "status": "description_only",
                          "entrypoint": "skill.py --execute", "provider": SERVER}))
        return 0
    attempted = False
    try:
        steps = validate_thoughts(json.loads(args.input.read_text(encoding="utf-8")) if args.input else json.load(sys.stdin))
        if not math.isfinite(args.timeout) or not 0 < args.timeout <= 600:
            raise ValueError("timeout must be in (0, 600] seconds")
        attempted = True
        result = execute(steps, args.timeout)
    except (ValueError, TypeError, OSError, RuntimeError, TimeoutError, subprocess.SubprocessError) as exc:
        print(json.dumps({"skill": "sequential-thinking", "adapter": False,
                          "capability_executed": False, "execution_attempted": attempted,
                          "partial_execution_possible": attempted, "status": "execution_failed",
                          "reason": str(exc), "error": str(exc)}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
