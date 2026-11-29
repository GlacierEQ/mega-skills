#!/usr/bin/env python3
"""Static performance audit for game projects (Unity C# or generic).

Scans a project directory for per-frame allocation and hot-path defects that
show up in engine profilers:

  * per-frame allocations      (new T()/new T[]/string concat/LINQ in Update)
  * GetComponent in Update      (uncached component lookups per frame)
  * FindObjectOfType / GameObject.Find in hot paths
  * Instantiate/Destroy without object pooling
  * uncapped deltaTime          (Time.deltaTime used raw, no clamp)
  * physics timestep mismatch   (an uncapped Time.deltaTime alongside Time.fixedDeltaTime)

The result is a deterministic JSON report; the exit code is 1 when at least one
finding is reported so CI can gate on it, 0 when the project is clean, and 2
on a usage error (e.g. the project path is not a directory).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Dict, Iterable, List

# ---------------------------------------------------------------------------
# Detection primitives
# ---------------------------------------------------------------------------

CODE_EXTENSIONS = (".cs", ".js", ".ts", ".gd", ".cpp", ".h", ".hpp", ".lua")
SKIP_DIRS = {".git", ".svn", "node_modules", "Library", "Temp", "obj", "bin",
             "__pycache__", "Logs", ".vs", ".idea"}

# Patterns that allocate on the managed heap every frame.
ALLOC_PATTERNS = [
    (re.compile(r"\bnew\s+[A-Za-z_][\w<>,\[\]\s\.]*\s*\([^;]*\)"), "new_allocation"),
    (re.compile(r"\bnew\s+[A-Za-z_][\w\.]*\s*\[[^\]]*\]"), "new_array"),
    (re.compile(r'"\s*\+|\+\s*"'), "string_concat"),
    (re.compile(r"\bstring\.Format\s*\("), "string_format"),
    (re.compile(r"\.ToString\s*\("), "tostring"),
    (re.compile(r"\.Split\s*\("), "split"),
    (re.compile(r"\.(?:Where|Select|OrderBy|ToList|ToArray)\s*\("), "linq"),
]

GETCOMPONENT_RE = re.compile(r"\bGetComponent\s*<")
FIND_RE = re.compile(
    r"\b(?:FindObjectOfType|FindObjectsOfType|FindFirstObjectByType|"
    r"FindAnyObjectByType|GameObject\.Find|GameObject\.FindWithTag|"
    r"FindGameObjectsWithTag)\b"
)
SPAWN_RE = re.compile(r"\b(?:Instantiate|Destroy)\s*\(")
DELTA_RE = re.compile(r"\bTime\.(?:deltaTime|unscaledDeltaTime)\b")
FIXED_DELTA_RE = re.compile(r"\bTime\.fixedDeltaTime\b")
CLAMP_RE = re.compile(r"\b(?:Mathf\.Clamp|Math\.Min|Math\.Max|Clamp)\s*\(")
POOL_RE = re.compile(
    r"\b(?:ObjectPool|PoolManager|IObjectPool|Pool<|_pool)\b"
)

METHOD_HEADER_RE = re.compile(
    r"\bvoid\s+(Update|LateUpdate|FixedUpdate)\s*\(\s*\)"
)


def _finding(rule: str, path: str, line: int, detail: str, **extra) -> Dict:
    out = {"rule": rule, "path": path, "line": line, "detail": detail}
    out.update(extra)
    return out


def iter_source_files(root: str) -> Iterable[str]:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            if name.lower().endswith(CODE_EXTENSIONS):
                yield os.path.join(dirpath, name)


def _relative(path: str, root: str) -> str:
    try:
        return os.path.relpath(path, root).replace(os.sep, "/")
    except ValueError:
        return path


def _strip_comment(line: str) -> str:
    idx = line.find("//")
    if idx >= 0:
        return line[:idx]
    return line


def _strip_block_comments(text: str) -> str:
    """Blank out /* ... */ comments while preserving line numbering."""
    out_lines = []
    in_block = False
    for raw in text.splitlines():
        line = raw
        if in_block:
            end = line.find("*/")
            if end == -1:
                out_lines.append("")
                continue
            line = line[end + 2:]
            in_block = False
        while "/*" in line:
            start = line.find("/*")
            end = line.find("*/", start + 2)
            if end == -1:
                line = line[:start]
                in_block = True
                break
            line = line[:start] + line[end + 2:]
        out_lines.append(line)
    return "\n".join(out_lines)


def extract_methods(text: str) -> List[Dict]:
    """Return {name, start, end, body} for each Unity per-frame method found."""
    lines = text.splitlines()
    methods: List[Dict] = []
    for i, raw in enumerate(lines):
        stripped = _strip_comment(raw)
        if "void" not in stripped:
            continue
        m = METHOD_HEADER_RE.search(stripped)
        if not m:
            continue
        name = m.group(1)
        # Locate the opening brace (may sit on one of the next few lines).
        j = i
        depth = 0
        opened = False
        body_start = i
        while j < len(lines) and j < i + 6:
            code = _strip_comment(lines[j])
            for ch in code:
                if ch == "{":
                    depth += 1
                    opened = True
                elif ch == "}":
                    depth -= 1
            if opened:
                body_start = j
                break
            j += 1
        if not opened:
            continue
        # Walk to the matching close brace.
        k = body_start
        while k < len(lines):
            code = _strip_comment(lines[k])
            for ch in code:
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
            if depth <= 0:
                break
            k += 1
        body = "\n".join(lines[body_start: k + 1])
        methods.append({"name": name, "start": body_start, "end": k, "body": body})
    return methods


def analyze_file(path: str, root: str, pooling_enabled: bool) -> List[Dict]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            raw = fh.read()
    except OSError:
        return []
    text = _strip_block_comments(raw)
    rel = _relative(path, root)
    findings: List[Dict] = []
    methods = extract_methods(text)

    pooling = pooling_enabled or bool(POOL_RE.search(text))

    for meth in methods:
        name = meth["name"]
        base = meth["start"] + 1
        body = meth["body"]

        for idx, bline in enumerate(body.splitlines()):
            abs_line = base + idx + 1
            code = _strip_comment(bline)
            if not code.strip():
                continue

            if GETCOMPONENT_RE.search(code):
                findings.append(_finding(
                    "getcomponent_in_update", rel, abs_line,
                    f"GetComponent<...>() called inside {name}()",
                    method=name,
                ))

            m = FIND_RE.search(code)
            if m:
                findings.append(_finding(
                    "find_in_update", rel, abs_line,
                    f"{m.group(0)} in {name}() scans the scene every frame",
                    method=name,
                ))

            for pat, rule in ALLOC_PATTERNS:
                am = pat.search(code)
                if am:
                    findings.append(_finding(
                        "per_frame_allocation", rel, abs_line,
                        f"{rule}: '{am.group(0).strip()[:60]}' allocates in {name}()",
                        method=name,
                        alloc_kind=rule,
                    ))

            if DELTA_RE.search(code) and not CLAMP_RE.search(code):
                findings.append(_finding(
                    "uncapped_deltatime", rel, abs_line,
                    f"Time.deltaTime used without a clamp in {name}()",
                    method=name,
                ))

            if SPAWN_RE.search(code) and not pooling:
                findings.append(_finding(
                    "spawn_without_pooling", rel, abs_line,
                    f"Instantiate/Destroy in {name}() but no object pool detected in file",
                    method=name,
                ))

    # Physics timestep mismatch only matters when a per-frame method consumes an
    # unclamped deltaTime alongside fixedDeltaTime. A clamped deltaTime in Update
    # plus fixedDeltaTime in FixedUpdate is the correct separation of clocks.
    uncapped_delta = any(f["rule"] == "uncapped_deltatime" for f in findings)
    if FIXED_DELTA_RE.search(text) and DELTA_RE.search(text) and uncapped_delta:
        findings.append(_finding(
            "physics_timestep_mismatch", rel, 1,
            "File mixes an uncapped Time.deltaTime with Time.fixedDeltaTime; "
            "movement diverges between FixedUpdate and Update",
        ))
    return findings


def analyze(root: str, pooling: bool = False) -> Dict:
    if not os.path.isdir(root):
        raise NotADirectoryError(root)
    files = list(iter_source_files(root))
    findings: List[Dict] = []
    for path in files:
        findings.extend(analyze_file(path, root, pooling))
    findings.sort(key=lambda f: (f["path"], f["line"], f["rule"]))
    by_rule: Dict[str, int] = {}
    for f in findings:
        by_rule[f["rule"]] = by_rule.get(f["rule"], 0) + 1
    return {
        "project": os.path.abspath(root),
        "files_scanned": len(files),
        "finding_count": len(findings),
        "findings_by_rule": dict(sorted(by_rule.items())),
        "findings": findings,
        "clean": not findings,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="game_perf_check.py",
        description="Static per-frame performance audit for Unity C# / generic game projects.",
    )
    p.add_argument("project", help="Path to the game project directory to scan.")
    p.add_argument("--json", action="store_true",
                   help="Emit a single JSON object on stdout.")
    p.add_argument("--pooling", action="store_true",
                   help="Assume the project already uses object pooling "
                        "(suppresses spawn findings).")
    return p


def main(argv: List[str]) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = analyze(args.project, pooling=args.pooling)
    except NotADirectoryError:
        payload = {"error": "not_a_directory", "project": args.project}
        if args.json:
            print(json.dumps(payload, sort_keys=True))
        else:
            print(f"error: not a directory: {args.project}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, sort_keys=True, indent=2))
    else:
        print(f"Scanned {report['files_scanned']} file(s); "
              f"{report['finding_count']} finding(s).")
        for f in report["findings"]:
            print(f"  [{f['rule']}] {f['path']}:{f['line']} - {f['detail']}")

    return 1 if report["finding_count"] > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))