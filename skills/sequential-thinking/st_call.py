#!/usr/bin/env python3
"""Call the sequential-thinking MCP server over stdio.

Reads a JSON array of thought objects from stdin, feeds them sequentially
through one server process, prints each result as JSON lines.

Each thought: {"thought": "...", "thoughtNumber": N, "totalThoughts": M,
  "nextThoughtNeeded": true/false, optional "isRevision", "revisesThought",
  "branchFromThought", "branchId"}
"""
import json, subprocess, sys

def rpc(proc, method, params=None, req_id=1):
    msg = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        msg["params"] = params
    proc.stdin.write((json.dumps(msg) + "\n").encode())
    proc.stdin.flush()
    # read lines until we get the response with our id (skip notifications)
    while True:
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError("server closed stdout")
        try:
            obj = json.loads(line.decode())
        except Exception:
            continue
        if obj.get("id") == req_id:
            if "error" in obj:
                raise RuntimeError(f"RPC error: {obj['error']}")
            return obj.get("result")

def main():
    thoughts = json.load(sys.stdin)
    proc = subprocess.Popen(
        ["npx", "-y", "@modelcontextprotocol/server-sequential-thinking"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        rpc(proc, "initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "muse-st-client", "version": "1.0"}})
        # initialized notification (no id)
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n").encode())
        proc.stdin.flush()
        rid = 10
        for t in thoughts:
            rid += 1
            res = rpc(proc, "tools/call",
                      {"name": "sequentialthinking", "arguments": t}, req_id=rid)
            # unwrap content
            content = res.get("content", [])
            text = "\n".join(c.get("text", "") for c in content if isinstance(c, dict))
            print(json.dumps({"thoughtNumber": t.get("thoughtNumber"), "result": text}) )
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
        proc.wait(timeout=15)

main()

