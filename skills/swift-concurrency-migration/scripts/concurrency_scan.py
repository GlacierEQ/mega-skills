#!/usr/bin/env python3
"""Static concurrency-migration scanner for Swift sources.

Reports the six migration blockers that matter when moving Swift code to
Swift 6 strict concurrency:

  main-actor-gap            UI / framework-bound type with no @MainActor owner
  sendable-capture-var      concurrent closure captures a mutable local
  sendable-capture-type     concurrent closure captures a non-Sendable class
  task-no-cancellation      unstructured Task with no handle and no cancel check
  dispatch-main-async       DispatchQueue.main.async inside an async context
  actor-isolation-mismatch  conflicting / unawaited actor isolation
  missing-await             call to an async member without `await`

Every finding carries the file, the 1-based line, a stable rule id, a human
message and a concrete fix. Output is deterministic: no timestamps, no
absolute paths, no randomness.

stdlib only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

RULES = {
    "main-actor-gap": "error",
    "sendable-capture-var": "error",
    "sendable-capture-type": "error",
    "task-no-cancellation": "warning",
    "dispatch-main-async": "error",
    "actor-isolation-mismatch": "error",
    "missing-await": "error",
}

TYPE_RE = re.compile(
    r"\b(class|struct|enum|actor|protocol|extension)\s+([A-Za-z_]\w*)"
)
FUNC_RE = re.compile(r"\b(func|init|deinit|subscript)\b\s*([A-Za-z_]\w*)?")
TASK_RE = re.compile(r"\bTask\s*(?:\.\s*detached)?\s*\{")
VAR_RE = re.compile(r"\bvar\s+([A-Za-z_]\w*)")
LET_RE = re.compile(r"\blet\s+([A-Za-z_]\w*)")
CALL_RE = re.compile(r"(?<![\w])([A-Za-z_]\w*)\s*\(")
AWAIT_BEFORE_RE = re.compile(r"\bawait\s*$")
UI_BASES = (
    "ObservableObject",
    "UIResponder",
    "UIView",
    "UIViewController",
    "UINavigationController",
    "UITableViewController",
    "UICollectionViewController",
    "UISplitViewController",
    "UIWindow",
    "UIWindowScene",
    "NSView",
    "NSViewController",
    "NSWindow",
    "NSWindowController",
    "NSObject",
)
KEYWORDS = {
    "if", "guard", "for", "while", "switch", "catch", "return", "func", "init",
    "deinit", "subscript", "class", "struct", "enum", "actor", "protocol",
    "extension", "var", "let", "in", "is", "as", "try", "await", "await",
    "Task", "self", "super", "init", "case", "default", "defer", "do",
    "repeat", "where", "throw", "throws", "rethrows", "async", "nonisolated",
    "override", "convenience", "required", "optional", "lazy", "weak",
    "unowned", "private", "fileprivate", "internal", "public", "open",
    "static", "final", "mutating", "nonmutating", "dynamic", "indirect",
}
SKIP_DIRS = {".build", ".git", ".swiftpm", "Pods", "DerivedData", ".venv"}


class Scope:
    __slots__ = ("kind", "name", "depth", "start", "end", "parent", "async_",
                 "isolation", "conform", "text")

    def __init__(self, kind, name, depth, start, parent):
        self.kind = kind
        self.name = name
        self.depth = depth
        self.start = start
        self.end = start
        self.parent = parent
        self.async_ = False
        self.isolation = ""
        self.conform = ""
        self.text = ""


def sanitize(lines):
    """Strip comments and string literals so brace/paren counting is safe."""
    out = []
    in_block = False
    for raw in lines:
        buf = []
        i = 0
        n = len(raw)
        while i < n:
            if in_block:
                j = raw.find("*/", i)
                if j == -1:
                    i = n
                else:
                    in_block = False
                    i = j + 2
                continue
            c = raw[i]
            if c == "/" and i + 1 < n and raw[i + 1] == "/":
                break
            if c == "/" and i + 1 < n and raw[i + 1] == "*":
                in_block = True
                i += 2
                continue
            if c == '"':
                if raw.startswith('"""', i):
                    j = raw.find('"""', i + 3)
                    buf.append('""')
                    i = n if j == -1 else j + 3
                    continue
                i += 1
                while i < n:
                    if raw[i] == "\\":
                        i += 2
                        continue
                    if raw[i] == '"':
                        i += 1
                        break
                    i += 1
                buf.append('""')
                continue
            buf.append(c)
            i += 1
        out.append("".join(buf))
    return out


def compute_depths(clean):
    before = []
    after = []
    d = 0
    for line in clean:
        before.append(d)
        d += line.count("{") - line.count("}")
        after.append(d)
    return before, after


def match_brace(clean, i, col):
    depth = 0
    started = False
    for j in range(i, len(clean)):
        s = clean[j]
        start = col if j == i else 0
        for k in range(start, len(s)):
            ch = s[k]
            if ch == "{":
                depth += 1
                started = True
            elif ch == "}":
                depth -= 1
                if started and depth == 0:
                    return j
    return len(clean) - 1


def attr_block(lines, i):
    """Collect the contiguous attribute/modifier block that precedes line i."""
    attrs = []
    j = i
    while j - 1 >= 0:
        prev = lines[j - 1].strip()
        if not prev:
            break
        if prev.startswith("@"):
            attrs.append(prev)
            j -= 1
            continue
        break
    return attrs


def decl_on_line(line):
    """Return (kind, name, is_type) for a declaration starting on this line."""
    m = TYPE_RE.search(line)
    if m:
        return m.group(1), m.group(2), True
    m = FUNC_RE.search(line)
    if m:
        return m.group(1), m.group(2) or m.group(1), False
    return None


def build_scopes(clean):
    stack = []
    scopes = []
    pending = None
    for i, line in enumerate(clean):
        if pending is not None and "{" in line:
            pending.end = match_brace(clean, i, line.index("{"))
            if pending.end > i or line.count("{") > line.count("}"):
                stack.append(pending)
            scopes.append(pending)
            pending = None
        decl = decl_on_line(line)
        if decl and "{" not in line:
            kind, name, is_type = decl
            pending = Scope(kind, name, 0, i, stack[-1] if stack else None)
            pending.text = line
            continue
        if decl and "{" in line:
            kind, name, is_type = decl
            s = Scope(kind, name, 0, i, stack[-1] if stack else None)
            s.text = line
            s.end = match_brace(clean, i, line.index("{"))
            scopes.append(s)
            if s.end > i or line.count("{") > line.count("}"):
                stack.append(s)
    # depth + isolation + async fixups
    for s in scopes:
        parent = s.parent
        s.depth = (parent.depth + 1) if parent is not None else 0
        head = " ".join(attr_block(clean, s.start)) + " " + clean[s.start]
        if "@MainActor" in head:
            s.isolation = "mainactor"
        if re.search(r"\bnonisolated\b", head):
            s.isolation = "nonisolated"
        if s.kind == "actor":
            s.isolation = "actor"
        if s.kind in ("func", "init", "deinit", "subscript") and re.search(
            r"\basync\b", head
        ):
            s.async_ = True
        if s.kind in ("class", "struct", "enum", "actor", "protocol", "extension"):
            m = re.search(r":\s*([^{]+)", clean[s.start])
            s.conform = m.group(1).strip() if m else ""
    for s in scopes:
        if s.end < s.start:
            s.end = s.start
    return scopes


def innermost(scopes, line_idx):
    best = None
    for s in scopes:
        if s.start <= line_idx <= s.end:
            if best is None or s.depth >= best.depth:
                best = s
    return best


def enclosing(scopes, scope, kinds):
    cur = scope
    while cur is not None:
        if cur.kind in kinds:
            return cur
        cur = cur.parent
    return None


def iter_swift(paths):
    for p in paths:
        if os.path.isdir(p):
            for root, dirs, files in os.walk(p):
                dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
                for f in sorted(files):
                    if f.endswith(".swift"):
                        yield os.path.join(root, f)
        elif os.path.isfile(p) and p.endswith(".swift"):
            yield p


def finding(path, line, rule, message, fix, extra=None):
    item = {
        "file": path,
        "line": line,
        "rule": rule,
        "severity": RULES[rule],
        "message": message,
        "fix": fix,
    }
    if extra:
        item.update(extra)
    return item


def scan_file(path, display):
    with open(path, encoding="utf-8", errors="replace") as fh:
        raw = fh.read().splitlines()
    clean = sanitize(raw)
    scopes = build_scopes(clean)
    findings = []

    types = [s for s in scopes if s.kind in ("class", "struct", "enum", "actor",
                                             "protocol", "extension")]
    funcs = [s for s in scopes if s.kind in ("func", "init", "deinit", "subscript")]
    async_names = {s.name for s in funcs if s.async_ and s.name}
    actor_methods = {}
    for s in funcs:
        act = enclosing(scopes, s, ("actor",))
        if act is not None and s.name:
            actor_methods.setdefault(s.name, []).append(s)

    # non-Sendable reference types declared in this file
    unsafe_classes = {}
    for t in types:
        if t.kind not in ("class", "actor"):
            continue
        if t.kind == "actor":
            continue
        if "Sendable" in t.conform:
            continue
        if t.isolation == "mainactor":
            continue
        unsafe_classes[t.name] = t

    for i, line in enumerate(clean):
        text = line.strip()
        if not text:
            continue
        scope = innermost(scopes, i)

        # --- main actor gap -------------------------------------------------
        for t in types:
            if t.start != i:
                continue
            bases = [b.strip() for b in t.conform.split(",") if b.strip()]
            ui = [b for b in bases if b in UI_BASES]
            if not ui:
                continue
            if t.isolation == "mainactor":
                continue
            findings.append(finding(
                display, i + 1, "main-actor-gap",
                "`%s %s` is bound to the UI framework (%s) but has no @MainActor "
                "owner" % (t.kind, t.name, ", ".join(ui)),
                "Isolate the type with `@MainActor %s %s` (or annotate only the "
                "UI-mutating members) so its state has exactly one executor."
                % (t.kind, t.name),
            ))

        # --- actor isolation mismatches -------------------------------------
        head = " ".join(attr_block(raw, i)) + " " + raw[i]
        if "@MainActor" in head and re.search(r"\bnonisolated\b", head):
            findings.append(finding(
                display, i + 1, "actor-isolation-mismatch",
                "declaration is both `@MainActor` and `nonisolated`",
                "Drop one attribute: keep `@MainActor` for UI ownership, or "
                "`nonisolated` for a genuinely concurrent entry point.",
            ))
        if re.search(r"\bnonisolated\s+(var|let)\b", line):
            if scope is not None and scope.kind == "actor":
                findings.append(finding(
                    display, i + 1, "actor-isolation-mismatch",
                    "stored property on `actor %s` is `nonisolated` without "
                    "`(unsafe)`" % scope.name,
                    "Make the property actor-isolated, or use "
                    "`nonisolated(unsafe)` with a documented safety argument.",
                ))
        if scope is not None and scope.isolation == "nonisolated":
            for m in CALL_RE.finditer(line):
                name = m.group(1)
                if name in KEYWORDS or name not in actor_methods:
                    continue
                if AWAIT_BEFORE_RE.search(line[: m.start()]):
                    continue
                if any(a.isolation == "nonisolated" for a in actor_methods[name]):
                    continue
                findings.append(finding(
                    display, i + 1, "actor-isolation-mismatch",
                    "actor-isolated `%s()` called from a nonisolated context "
                    "without `await`" % name,
                    "Mark the caller `async` and `await` the call, or hop with "
                    "`await MainActor.run { ... }` at the narrowest boundary.",
                ))

        # --- Task without cancellation --------------------------------------
        for m in TASK_RE.finditer(line):
            col = line.index("{", m.start())
            end = match_brace(clean, i, col)
            body = "\n".join(clean[i:end + 1])
            assigned = re.search(
                r"\b(?:let|var)\s+[A-Za-z_]\w*\s*(?::[^=]+)?=\s*Task\b", line
            )
            stored = re.search(r"=\s*Task\b", line) and not re.search(
                r"\b(?:let|var)\s+[A-Za-z_]\w*\s*(?::[^=]+)?=\s*Task\b", line
            )
            checks = ("checkCancellation" in body or "isCancelled" in body
                      or ".cancel()" in body)
            if assigned or stored:
                continue
            if checks:
                continue
            findings.append(finding(
                display, i + 1, "task-no-cancellation",
                "unstructured `Task` has no stored handle and never checks "
                "cancellation",
                "Store the handle (`private var work: Task<Void, Never>?`), "
                "cancel it during teardown, and call "
                "`try Task.checkCancellation()` between units of work.",
            ))

        # --- DispatchQueue.main.async in async context ----------------------
        if "DispatchQueue.main.async" in line:
            fn = enclosing(scopes, scope, ("func", "init", "deinit", "subscript"))
            if fn is not None and fn.async_:
                findings.append(finding(
                    display, i + 1, "dispatch-main-async",
                    "`DispatchQueue.main.async` inside async `%s`"
                    % (fn.name or "closure"),
                    "Replace the hop with `await MainActor.run { ... }`, or "
                    "isolate the caller with `@MainActor` and call directly.",
                ))

        # --- Sendable capture in concurrent closures ------------------------
        for m in TASK_RE.finditer(line):
            col = line.index("{", m.start())
            end = match_brace(clean, i, col)
            body_lines = clean[i:end + 1]
            body = "\n".join(body_lines)
            fn = enclosing(scopes, scope, ("func", "init", "deinit", "subscript"))
            mutable = {}
            if fn is not None:
                for j in range(fn.start, i):
                    for vm in VAR_RE.finditer(clean[j]):
                        mutable[vm.group(1)] = j + 1
            cap = re.search(r"\[([^\]]*)\]", line)
            cap_names = set()
            if cap:
                for part in cap.group(1).split(","):
                    part = part.strip()
                    if not part:
                        continue
                    part = re.sub(r"^(weak|unowned)\s+", "", part)
                    if "=" in part:
                        part = part.split("=", 1)[0].strip()
                    if part:
                        cap_names.add(part)
            for name in sorted(mutable):
                if re.search(r"\b%s\b" % re.escape(name), body) and (
                    name in cap_names
                    or re.search(r"\b%s\b" % re.escape(name), body)
                ):
                    findings.append(finding(
                        display, mutable[name], "sendable-capture-var",
                        "mutable local `%s` is captured by a concurrent "
                        "closure" % name,
                        "Snapshot it first: `let %s = %s` before the `Task`, "
                        "or move the mutation behind an actor." % (name, name),
                        {"symbol": name},
                    ))
            for name in sorted(cap_names):
                if name in unsafe_classes and not re.search(
                    r"\bawait\b", body
                ) is None:
                    pass
                if name in unsafe_classes:
                    findings.append(finding(
                        display, i + 1, "sendable-capture-type",
                        "concurrent closure captures non-Sendable class `%s`"
                        % name,
                        "Send an immutable `Sendable` snapshot (or an id) "
                        "instead of the reference, or keep `%s` inside its "
                        "owning actor." % name,
                        {"symbol": name},
                    ))

        # --- missing await ---------------------------------------------------
        for m in CALL_RE.finditer(line):
            name = m.group(1)
            if name in KEYWORDS:
                continue
            if re.search(r"\b(func|init|deinit|subscript)\s+%s\b" % re.escape(name), line):
                continue
            if AWAIT_BEFORE_RE.search(line[: m.start()]):
                continue
            if name in async_names:
                findings.append(finding(
                    display, i + 1, "missing-await",
                    "async `%s()` is called without `await`" % name,
                    "Add `await` (inside an `async` context) or make the "
                    "caller `async`; `async` alone does not move work off the "
                    "caller's executor.",
                    {"symbol": name},
                ))
                continue
            if name in actor_methods and not any(
                a.isolation == "nonisolated" for a in actor_methods[name]
            ):
                act = actor_methods[name][0].parent
                if scope is None or scope is not act:
                    if not (scope is not None and scope.isolation == "nonisolated"):
                        findings.append(finding(
                            display, i + 1, "actor-isolation-mismatch",
                            "actor-isolated `%s()` is called without `await`"
                            % name,
                            "Insert `await` before the call, or move the call "
                            "into the actor.",
                            {"symbol": name},
                        ))
        if re.search(r"\bTask\s*\.\s*sleep\s*\(", line) and not AWAIT_BEFORE_RE.search(
            line[: line.index("Task")]
        ):
            findings.append(finding(
                display, i + 1, "missing-await",
                "`Task.sleep` is called without `await`",
                "Write `try await Task.sleep(for: .seconds(n))` so the "
                "suspension is explicit.",
            ))

    findings.sort(key=lambda f: (f["file"], f["line"], f["rule"]))
    return findings


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="concurrency_scan.py",
        description="Scan Swift sources for Swift 6 concurrency-migration "
                    "blockers and emit file/line findings with fixes.",
    )
    ap.add_argument(
        "paths", nargs="*", default=["."],
        help="Swift files or directories to scan (default: current directory).",
    )
    ap.add_argument("--json", action="store_true",
                    help="Emit one JSON object on stdout.")
    ap.add_argument(
        "--fail-on", choices=("none", "warning", "error", "any"), default="none",
        help="Exit 3 when findings at or above this severity exist.",
    )
    a = ap.parse_args(argv)

    paths = a.paths or ["."]
    missing = [p for p in paths if not os.path.exists(p)]
    if missing:
        payload = {
            "tool": "concurrency_scan",
            "status": "error",
            "paths": paths,
            "files_scanned": 0,
            "findings": [],
            "counts": {},
            "errors": [{"path": p, "error": "no such file or directory"}
                       for p in missing],
        }
        if a.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            for e in payload["errors"]:
                print("error: %s: %s" % (e["path"], e["error"]))
        return 2

    files = sorted(iter_swift(paths))
    findings = []
    errors = []
    for f in files:
        rel = os.path.relpath(f)
        try:
            findings.extend(scan_file(f, rel))
        except OSError as exc:
            errors.append({"path": rel, "error": str(exc)})

    counts = {}
    for f in findings:
        counts[f["rule"]] = counts.get(f["rule"], 0) + 1
    counts = {k: counts[k] for k in sorted(counts)}
    worst = "none"
    if any(f["severity"] == "error" for f in findings):
        worst = "error"
    elif findings:
        worst = "warning"

    status = "error" if errors else ("clean" if not findings else "findings")
    payload = {
        "tool": "concurrency_scan",
        "status": status,
        "paths": paths,
        "files_scanned": len(files),
        "rules": sorted(RULES),
        "counts": counts,
        "findings": findings,
        "errors": errors,
        "worst_severity": worst,
        "fail_on": a.fail_on,
    }

    if a.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        for f in findings:
            print("%s:%d: %s: %s" % (f["file"], f["line"], f["rule"], f["message"]))
            print("    fix: %s" % f["fix"])
        for e in errors:
            print("error: %s: %s" % (e["path"], e["error"]))
        print("%d file(s) scanned, %d finding(s)%s"
              % (len(files), len(findings),
                 "" if not counts else " (%s)" % ", ".join(
                     "%s=%d" % (k, counts[k]) for k in sorted(counts))))

    if errors:
        return 2
    threshold = {"none": 3, "any": 0, "warning": 1, "error": 2}[a.fail_on]
    if worst != "none" and {"none": 3, "any": 0, "warning": 1, "error": 2}[worst] >= threshold and a.fail_on != "none":
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())