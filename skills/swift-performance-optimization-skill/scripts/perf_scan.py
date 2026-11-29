#!/usr/bin/env python3
"""Static performance scan for Swift sources.

Reports five evidence-backed Swift performance hazards:

  retain_cycle        strong ``self`` capture inside an escaping closure
  string_interp_loop  string interpolation/concatenation accumulated in a loop
  eager_heavy_property heavy image/data property built eagerly (no ``lazy``)
  image_decode_main   UIImage/NSImage/CIImage decode outside a background context
  quadratic_insert    ``Array.insert(_:at:)`` executed inside a loop

The scan is deterministic, stdlib-only, and performs no writes.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys

RULES = (
    "retain_cycle",
    "string_interp_loop",
    "eager_heavy_property",
    "image_decode_main",
    "quadratic_insert",
)

SEVERITY = {
    "retain_cycle": "high",
    "quadratic_insert": "high",
    "image_decode_main": "medium",
    "string_interp_loop": "medium",
    "eager_heavy_property": "low",
}

FIX = {
    "retain_cycle": "capture [weak self] (or [unowned self] only with a proven lifetime invariant) and guard let self before use",
    "string_interp_loop": "append each part to an array and join once after the loop, or hoist the invariant prefix out of the loop",
    "eager_heavy_property": "declare the property `lazy var` (or build it at first use) so the cost is paid only when the value is needed",
    "image_decode_main": "decode/downsample on a background queue (DispatchQueue.global or Task.detached) and assign the result on the main actor",
    "quadratic_insert": "append in iteration order and reverse once, or walk the source in reverse so each insert lands at the end",
}

_ESCAPING_MARKERS = (
    "@escaping",
    "Task {",
    "Task.detached",
    "DispatchQueue",
    ".async {",
    ".asyncAfter",
    "scheduledTimer",
    "addObserver",
    "NotificationCenter",
    "OperationQueue",
    "withContinuation",
    "withCheckedContinuation",
    "URLSession.shared.dataTask",
    "sink {",
)

_BACKGROUND_MARKERS = (
    "DispatchQueue.global",
    "Task.detached",
    "global(qos:",
    "global()",
)

_MAIN_MARKERS = (
    "@MainActor",
    "MainActor.run",
    "DispatchQueue.main",
)

_HEAVY_TYPES = ("UIImage", "NSImage", "CIImage", "Data")

_IMAGE_DECODE = (
    "UIImage(contentsOfFile:",
    "UIImage(data:",
    "UIImage(contentsOf:",
    "NSImage(contentsOf:",
    "NSImage(data:",
    "CIContext(",
    ".cgImage",
)

_LOOP_MARKERS = ("for ", "while ", "repeat {", "forEach")

_RETAIN_SELF = re.compile(r"\bself\b")
_WEAK_CAPTURE = re.compile(r"\[\s*(?:weak|unowned\s*\([^)]*\))\s+self\s*\]")
_STRONG_CAPTURE = re.compile(r"\[\s*self\s*\]")
_GUARD_SELF = re.compile(r"guard\s+let\s+self\b")
_PROPERTY = re.compile(
    r"^\s*(?:(?:private|fileprivate|internal|public|open|private\(set\)|fileprivate\(set\))\s+)*"
    r"(let|var)\s+\w+\s*:\s*([\w\.\[\]\?]+)"
)
_LOOP_START = re.compile(r"^\s*(?:\}\s*)?(?:for\s+.+\s+in\s+|while\s+.+|\s*repeat\s*\{|\S+\.forEach\s*\()")


def _strip_noise(line: str) -> str:
    """Remove comments and string literal bodies so brace counting is reliable."""
    out = []
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == '"':
            if line.startswith('"""', i):
                i += 3
                continue
            i += 1
            while i < n and line[i] != '"':
                if line[i] == "\\":
                    i += 1
                i += 1
            i += 1
            continue
        if ch == "/" and i + 1 < n and line[i + 1] == "/":
            break
        out.append(ch)
        i += 1
    return "".join(out)


def _brace_delta(line: str) -> int:
    clean = _strip_noise(line)
    return clean.count("{") - clean.count("}")


class _Frame:
    __slots__ = ("target", "line", "kind", "weak")

    def __init__(self, target: int, line: int, kind: str) -> None:
        self.target = target
        self.line = line
        self.kind = kind
        self.weak = False


def _scan_text(rel: str, text: str) -> list:
    findings = []
    depth = 0
    escaping = []   # frames of escaping closures
    loops = []      # frames of loop bodies
    contexts = []   # "main" / "background" frames
    string_accumulators = set(
        re.findall(r'^\s*var\s+(\w+)\s*(?::\s*String)?\s*=\s*""', text, re.M)
    )

    def context() -> str:
        return contexts[-1] if contexts else "main"

    for lineno, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.strip()
        if not stripped:
            continue

        opens_bg = any(m in raw for m in _BACKGROUND_MARKERS)
        opens_main = any(m in raw for m in _MAIN_MARKERS)
        if opens_bg:
            contexts.append("background")
        elif opens_main and "{" in raw:
            contexts.append("main")

        # retain cycles -----------------------------------------------------
        if "{" in raw and any(m in raw for m in _ESCAPING_MARKERS):
            escaping.append(_Frame(depth, lineno, "escape"))
        for frame in escaping:
            if _WEAK_CAPTURE.search(raw) or _GUARD_SELF.search(raw):
                frame.weak = True
            if _STRONG_CAPTURE.search(raw):
                frame.weak = False
            if not frame.weak and _RETAIN_SELF.search(raw):
                findings.append(
                    _finding(rel, lineno, "retain_cycle",
                             "escaping closure strongly captures self")
                )
                frame.weak = True  # report once per closure

        # loops -------------------------------------------------------------
        if "{" in raw and _LOOP_START.search(raw):
            loops.append(_Frame(depth, lineno, "loop"))
        for frame in loops:
            if frame.kind == "loop":
                accumulator = (
                    "+=" in raw
                    and any(re.match(r"\s*%s\s*\+" % name, raw)
                            for name in string_accumulators)
                ) or (
                    ".append(" in raw
                    and any(re.match(r"\s*%s\.append\(" % name, raw)
                            for name in string_accumulators)
                )
                if "\\(" in raw and accumulator:
                    findings.append(
                        _finding(rel, lineno, "string_interp_loop",
                                 "string interpolation accumulated inside a loop")
                    )
                if ".insert(" in raw and "at:" in raw:
                    findings.append(
                        _finding(rel, lineno, "quadratic_insert",
                                 "array insert(_:at:) inside a loop is O(n^2)")
                    )

        # heavy eager property ----------------------------------------------
        if "lazy" not in raw and "weak" not in raw and "static" not in raw:
            match = _PROPERTY.match(raw)
            inferred = re.match(
                r"^\s*(?:private|fileprivate|internal|public|open)?\s*"
                r"(?:var|let)\s+\w+\s*=\s*(UIImage|NSImage|CIImage|Data)\s*\(",
                raw,
            )
            if match:
                declared = match.group(2)
                head = stripped.split("=", 1)[0]
                if declared in _HEAVY_TYPES or any(
                    re.search(r"\b%s\b\s*\(" % t, head) for t in _HEAVY_TYPES
                ):
                    findings.append(
                        _finding(rel, lineno, "eager_heavy_property",
                                 "heavy %s property is built eagerly" % declared)
                    )
            elif inferred:
                findings.append(
                    _finding(rel, lineno, "eager_heavy_property",
                             "heavy %s value is built eagerly" % inferred.group(1))
                )

        # image decode on main: lazy properties defer the decode to first use
        if (
            context() != "background"
            and "lazy" not in raw
            and any(m in raw for m in _IMAGE_DECODE)
        ):
            findings.append(
                _finding(rel, lineno, "image_decode_main",
                         "image decode requested on the main context")
            )

        depth += _brace_delta(raw)
        while escaping and depth <= escaping[-1].target:
            escaping.pop()
        while loops and depth <= loops[-1].target:
            loops.pop()
        while contexts and depth <= 0 and len(contexts) > 1:
            contexts.pop()
        if depth <= 0:
            contexts.clear()

    return findings


def _finding(rel: str, line: int, rule: str, message: str) -> dict:
    return {
        "file": rel,
        "line": line,
        "rule": rule,
        "severity": SEVERITY[rule],
        "message": message,
        "fix": FIX[rule],
    }


def _iter_swift(paths):
    for path in paths:
        if os.path.isdir(path):
            for root, dirs, files in os.walk(path):
                dirs.sort()
                for name in sorted(files):
                    if name.endswith(".swift"):
                        full = os.path.join(root, name)
                        yield full, os.path.relpath(full, path)
        else:
            yield path, os.path.basename(path)


def scan(paths) -> dict:
    findings = []
    scanned = 0
    for full, rel in _iter_swift(paths):
        try:
            with open(full, "r", encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError as exc:
            raise SystemExit("perf_scan: cannot read %s: %s" % (full, exc))
        scanned += 1
        findings.extend(_scan_text(rel, text))
    findings.sort(key=lambda f: (f["file"], f["line"], f["rule"]))
    counts = {rule: 0 for rule in RULES}
    for finding in findings:
        counts[finding["rule"]] += 1
    return {"files_scanned": scanned, "finding_count": len(findings),
            "counts": counts, "findings": findings}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="perf_scan.py",
        description="Scan Swift sources for retain cycles, loop string churn, "
                    "eager heavy properties, main-thread image decodes, and "
                    "quadratic array inserts.",
    )
    parser.add_argument("paths", nargs="+", metavar="PATH",
                        help="Swift file or directory to scan (directories are walked recursively)")
    parser.add_argument("--json", action="store_true",
                        help="emit a single JSON object on stdout")
    args = parser.parse_args(argv)

    for path in args.paths:
        if not os.path.exists(path):
            print("perf_scan: no such path: %s" % path, file=sys.stderr)
            return 2

    result = scan(args.paths)

    if args.json:
        print(json.dumps(result, sort_keys=True))
        return 0

    print("scanned %d file(s), %d finding(s)" % (result["files_scanned"], result["finding_count"]))
    for finding in result["findings"]:
        print("%s:%d [%s/%s] %s" % (
            finding["file"], finding["line"], finding["rule"],
            finding["severity"], finding["message"]))
        print("    fix: %s" % finding["fix"])
    return 0


if __name__ == "__main__":
    sys.exit(main())