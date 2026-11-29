#!/usr/bin/env python3
"""Static Rust risk analyzer for the rust-engineer skill.

Scans .rs sources and reports actionable risks that `cargo clippy` does not
catch reliably: `unwrap()`/`expect()` in non-test code, `unsafe` blocks that
lack a SAFETY comment, blocking calls inside `async fn`, oversized stack
arrays, `clone()` inside hot loops, and error propagation without context.

The analyzer is lexical and deterministic: no network, no third-party
imports, no writes outside the paths the caller passes.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DEFAULT_MAX_ARRAY = 4096
MAX_SCAN_BYTES = 4 * 1024 * 1024

CODE_MAP = {
    "unwrap_expect": "Use `?`, `ok_or`/`ok_or_else`, or return a typed Result instead of panicking in non-test code.",
    "unsafe_without_safety": "Add a `// SAFETY:` comment above the unsafe block stating the invariant that makes it sound.",
    "blocking_in_async": "Move the blocking call to `tokio::task::spawn_blocking` or use the async equivalent (.await).",
    "large_stack_array": "Heap-allocate the buffer (`vec![0u8; N]`, `Box<[T]>`) or stream it in chunks to avoid stack overflow.",
    "clone_in_hot_loop": "Borrow (`&T`) instead of cloning inside the loop, or hoist the clone out of the loop body.",
    "missing_error_context": "Attach context with `.context(..)`/`with_context(..)` (anyhow) or map to a domain error variant.",
}

BLOCKING_CALLS = (
    "std::thread::sleep",
    "thread::sleep",
    "std::fs::read_to_string",
    "std::fs::read",
    "std::fs::write",
    "std::fs::File::open",
    "std::net::TcpStream::connect",
    "std::process::Command::output",
    "std::process::Command::status",
    "reqwest::blocking",
    "std::sync::Mutex::lock",
    "std::sync::RwLock::read",
    "std::sync::RwLock::write",
)

HOT_LOOP_RE = re.compile(r"\b(for|while|loop)\b")

# ---------------------------------------------------------------------------
# Lexer
# ---------------------------------------------------------------------------


def _consume_line_comment(src, i):
    n = len(src)
    while i < n and src[i] != "\n":
        i += 1
    return i


def _consume_block_comment(src, i):
    n = len(src)
    depth = 1
    i += 2
    while i < n and depth:
        if src.startswith("/*", i):
            depth += 1
            i += 2
        elif src.startswith("*/", i):
            depth -= 1
            i += 2
        else:
            i += 1
    return i


_STRING_PREFIXES = ("b'", 'b"', "br", 'br#', "r", "r#", "c", "c#")


def _consume_string(src, i):
    """Consume a string/char literal starting at src[i]; return end index."""
    n = len(src)
    # raw strings: r"..", r#".."#, br#".."#, c"..", cr#".."# (any prefix order)
    m = re.match(r"(?:b|c)?r(#*)", src[i:])
    if m:
        hashes = m.group(1)
        j = i + m.end()
        terminator = '"' + hashes
        end = src.find(terminator, j)
        return n if end < 0 else end + len(terminator)
    # byte/char/string prefixes
    m = re.match(r"(?:b|c)", src[i:])
    if m and i + 1 < n and src[i + 1] in "\"'":
        i += 1
    if i < n and src[i] == '"':
        i += 1
        while i < n:
            c = src[i]
            if c == "\\":
                i += 2
                continue
            if c == '"':
                return i + 1
            i += 1
        return n
    if i < n and src[i] == "'":
        j = i + 1
        while j < n:
            c = src[j]
            if c == "\\":
                j += 2
                continue
            if c == "'":
                return j + 1
            if c == "\n":
                # not a char literal; treat as lifetime/label and stop
                return i + 1
            j += 1
        return n
    return i


def strip_comments_and_strings(src: str) -> str:
    """Blank out comments and literals while preserving offsets and newlines.

    Macro bodies (`macro_rules!`) are preserved verbatim so that tokens such as
    `expr` in a fragment matcher are never mistaken for real expressions.
    """
    out = []
    i = 0
    n = len(src)
    while i < n:
        if src.startswith("//", i):
            j = _consume_line_comment(src, i)
            out.append("".join("\n" if c == "\n" else " " for c in src[i:j]))
            i = j
        elif src.startswith("/*", i):
            j = _consume_block_comment(src, i)
            out.append("".join("\n" if c == "\n" else " " for c in src[i:j]))
            i = j
        else:
            m = re.match(r"(?:(?:pub(?:\([^)]*\))?|default|const|async|unsafe|extern)\s+)*macro_rules\s*!", src[i:])
            if m:
                j = i + m.end()
                out.append(src[i:j])
                i = j
                # copy the macro body verbatim (balanced delimiters)
                depth = 0
                start = i
                while i < n:
                    c = src[i]
                    if c in "([{":
                        depth += 1
                    elif c in ")]}":
                        depth -= 1
                        if depth == 0:
                            i += 1
                            break
                    i += 1
                out.append(src[start:i])
                continue
            if src[i] in "\"'":
                j = _consume_string(src, i)
                if j > i:
                    out.append("".join("\n" if c == "\n" else " " for c in src[i:j]))
                    i = j
                    continue
                out.append(src[i])
                i += 1
            else:
                out.append(src[i])
                i += 1
    return "".join(out)


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _line_start(text: str, pos: int) -> int:
    return text.rfind("\n", 0, pos) + 1


def _line_end(text: str, pos: int) -> int:
    end = text.find("\n", pos)
    return len(text) if end < 0 else end


def _line_text(raw: str, line: int) -> str:
    lines = raw.split("\n")
    if 1 <= line <= len(lines):
        return lines[line - 1].strip()
    return ""


def _line_is_comment(raw_line: str) -> bool:
    stripped = raw_line.strip()
    return stripped.startswith("//") or stripped.startswith("/*") or stripped.startswith("*")


# ---------------------------------------------------------------------------
# Structural helpers
# ---------------------------------------------------------------------------


def _match_brace(clean: str, open_pos: int) -> int:
    depth = 0
    i = open_pos
    n = len(clean)
    while i < n:
        c = clean[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return n - 1


def _function_spans(clean: str):
    """Yield dicts describing fn definitions: name, async flag, body span, header."""
    spans = []
    pattern = re.compile(r"\bfn\s+([A-Za-z_][A-Za-z0-9_]*)")
    for m in pattern.finditer(clean):
        # locate the opening brace of the body, skipping the return type
        i = m.end()
        n = len(clean)
        # advance to first '{' or ';' at depth 0 (parens/brackets may nest)
        paren = 0
        bracket = 0
        while i < n:
            c = clean[i]
            if c == "(":
                paren += 1
            elif c == ")":
                paren -= 1
            elif c == "[":
                bracket += 1
            elif c == "]":
                bracket -= 1
            elif c == "{" and paren == 0 and bracket == 0:
                break
            elif c == ";" and paren == 0 and bracket == 0:
                break
            i += 1
        if i >= n or clean[i] != "{":
            continue  # trait/extern declaration without body
        header_start = m.start()
        # find the start of the line containing the fn to detect `async`
        ls = _line_start(clean, header_start)
        header = clean[ls:i]
        # an `async` may sit on a preceding attribute/continuation line
        prev = clean[max(0, ls - 200):ls]
        is_async = bool(re.search(r"\basync\b", header)) or bool(
            re.search(r"\basync\b\s*$", prev)
        )
        close = _match_brace(clean, i)
        spans.append(
            {
                "name": m.group(1),
                "pos": m.start(),
                "line": _line_of(clean, m.start()),
                "open": i,
                "close": close,
                "header": header.strip(),
                "async": is_async,
            }
        )
    return spans


def _enclosing(spans, pos):
    best = None
    for span in spans:
        if span["open"] <= pos <= span["close"]:
            if best is None or span["open"] > best["open"]:
                best = span
    return best


def _is_test_code(clean: str, pos: int, spans) -> bool:
    span = _enclosing(spans, pos)
    if span is None:
        return False
    if re.search(r"#\[(?:tokio::)?test\]", span["header"]) or re.search(
        r"#\[cfg\(test\)\]", span["header"]
    ):
        return True
    if span["name"] == "main" and "test" not in span["name"]:
        # binary entry points are production code
        return False
    # #[cfg(test)] mod tests { ... }
    for m in re.finditer(r"#\[cfg\(test\)\]\s*(?:pub\s+)?mod\s+([A-Za-z_][A-Za-z0-9_]*)", clean):
        brace = clean.find("{", m.end())
        if brace < 0:
            continue
        close = _match_brace(clean, brace)
        if brace <= pos <= close:
            return True
    if span["name"] == "main":
        return False
    return False


def _in_test_module_region(clean: str, pos: int) -> bool:
    for m in re.finditer(r"#\[cfg\(test\)\]", clean):
        brace = clean.find("{", m.end())
        if brace < 0:
            continue
        close = _match_brace(clean, brace)
        if brace <= pos <= close:
            return True
    return False


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


@dataclass
class Finding:
    rule: str
    file: str
    line: int
    severity: str
    message: str
    fix: str
    symbol: str = ""

    def as_dict(self):
        return {
            "rule": self.rule,
            "file": self.file,
            "line": self.line,
            "severity": self.severity,
            "message": self.message,
            "fix": self.fix,
            "symbol": self.symbol,
        }


def check_unwrap_expect(clean, raw, rel, spans):
    findings = []
    for m in re.finditer(r"\.(unwrap|expect)\s*\(", clean):
        pos = m.start()
        if _is_test_code(clean, pos, spans) or _in_test_module_region(clean, pos):
            continue
        line = _line_of(clean, pos)
        text = _line_text(raw, line)
        if _line_is_comment(text):
            continue
        method = m.group(1)
        findings.append(
            Finding(
                rule="unwrap_expect",
                file=rel,
                line=line,
                severity="warning",
                message=f"`.{method}()` can panic in non-test code",
                fix=CODE_MAP["unwrap_expect"],
                symbol=f".{method}()",
            )
        )
    return findings


def _has_safety_comment(raw: str, pos: int) -> bool:
    """True when a `SAFETY:` comment sits immediately above `pos`."""
    ls = _line_start(raw, pos)
    above = raw[:ls]
    stripped = above.rstrip("\n")
    if not stripped:
        return False
    prev_line = stripped[stripped.rfind("\n") + 1:].strip()
    if prev_line.startswith("//"):
        return bool(re.search(r"SAFETY\s*:", prev_line, re.IGNORECASE))
    if prev_line.endswith("*/"):
        block_start = stripped.rfind("/*")
        if block_start >= 0:
            block = stripped[block_start:]
            return bool(re.search(r"SAFETY\s*:", block, re.IGNORECASE))
        return False
    same = raw[ls:pos]
    return bool(re.search(r"SAFETY\s*:", same, re.IGNORECASE))


def check_unsafe(clean, raw, rel):
    findings = []
    for m in re.finditer(r"\bunsafe\b", clean):
        pos = m.start()
        rest = clean[m.end():]
        # `unsafe fn`, `unsafe impl`, `unsafe trait` are declarations, not blocks
        if re.match(r"\s+(fn|impl|trait)\b", rest):
            continue
        # find the block opening brace that belongs to this unsafe
        j = m.end()
        n = len(clean)
        while j < n and clean[j] not in "{":
            if clean[j] == ";":
                break
            j += 1
        if j >= n or clean[j] != "{":
            continue
        line = _line_of(clean, pos)
        if _has_safety_comment(raw, pos):
            continue
        findings.append(
            Finding(
                rule="unsafe_without_safety",
                file=rel,
                line=line,
                severity="error",
                message="`unsafe` block has no SAFETY comment above it",
                fix=CODE_MAP["unsafe_without_safety"],
                symbol="unsafe",
            )
        )
    return findings


def check_blocking_async(clean, raw, rel, spans):
    findings = []
    async_spans = [s for s in spans if s["async"]]
    if not async_spans:
        return findings
    for m in re.finditer(r"\b(?:std::thread::sleep|thread::sleep)\s*\(", clean):
        pos = m.start()
        span = _enclosing(async_spans, pos)
        if span is None:
            continue
        if re.search(r"\bspawn_blocking\b", clean[max(0, pos - 200):pos]):
            continue
        line = _line_of(clean, pos)
        findings.append(
            Finding(
                rule="blocking_in_async",
                file=rel,
                line=line,
                severity="error",
                message="`thread::sleep` blocks the async executor inside `async fn`",
                fix=CODE_MAP["blocking_in_async"],
                symbol="thread::sleep",
            )
        )
    for call in BLOCKING_CALLS:
        if call in ("std::thread::sleep", "thread::sleep"):
            continue
        pattern = re.compile(r"(?<![\w:])" + re.escape(call) + r"\s*\(")
        for m in pattern.finditer(clean):
            pos = m.start()
            span = _enclosing(async_spans, pos)
            if span is None:
                continue
            if re.search(r"\bspawn_blocking\b", clean[max(0, pos - 200):pos]):
                continue
            line = _line_of(clean, pos)
            findings.append(
                Finding(
                    rule="blocking_in_async",
                    file=rel,
                    line=line,
                    severity="error",
                    message=f"`{call}` is a blocking call inside `async fn {span['name']}`",
                    fix=CODE_MAP["blocking_in_async"],
                    symbol=call,
                )
            )
    return findings


def check_large_arrays(clean, raw, rel, spans, max_array):
    findings = []
    patterns = (
        re.compile(r"\[\s*([A-Za-z_][A-Za-z0-9_]*)\s*;\s*(\d+)\s*\]"),
        re.compile(r"\[\s*(\d+)\s*;\s*([A-Za-z_][A-Za-z0-9_]*)\s*\]"),
    )
    for m in re.finditer(r"\b(?:let|static|const)\b", clean):
        # declaration runs to the terminating semicolon (arrays may span lines)
        end = clean.find(";", m.end())
        if end < 0:
            end = min(len(clean), _line_end(clean, m.end()))
        decl = clean[m.start():end]
        for pat in patterns:
            for pm in pat.finditer(decl):
                count = int(pm.group(2) if pm.re is patterns[0] else pm.group(1))
                if count < max_array:
                    continue
                pos = m.start() + pm.start()
                if _in_test_module_region(clean, pos):
                    continue
                line = _line_of(clean, pos)
                findings.append(
                    Finding(
                        rule="large_stack_array",
                        file=rel,
                        line=line,
                        severity="warning",
                        message=f"stack array of {count} elements may overflow the stack",
                        fix=CODE_MAP["large_stack_array"],
                        symbol=f"[{count}]",
                    )
                )
    return findings


def check_clone_in_loop(clean, raw, rel, spans):
    findings = []
    loop_re = re.compile(r"\b(for|while|loop)\b")
    for lm in loop_re.finditer(clean):
        pos = lm.start()
        # find loop body brace
        j = lm.end()
        n = len(clean)
        paren = 0
        while j < n:
            c = clean[j]
            if c == "(":
                paren += 1
            elif c == ")":
                paren -= 1
            elif c == "{" and paren <= 0:
                break
            elif c == ";" and paren <= 0:
                # `for x in y;` is not valid; bail
                break
            j += 1
        if j >= n or clean[j] != "{":
            continue
        close = _match_brace(clean, j)
        body = clean[j:close + 1]
        for cm in re.finditer(r"\.clone\s*\(\s*\)", body):
            cpos = j + cm.start()
            if _in_test_module_region(clean, cpos):
                continue
            line = _line_of(clean, cpos)
            findings.append(
                Finding(
                    rule="clone_in_hot_loop",
                    file=rel,
                    line=line,
                    severity="warning",
                    message="`.clone()` inside a loop allocates on every iteration",
                    fix=CODE_MAP["clone_in_hot_loop"],
                    symbol=".clone()",
                )
            )
    return findings


def _has_context(clean, stmt_start, stmt_end):
    segment = clean[stmt_start:stmt_end]
    return bool(
        re.search(r"\.(context|with_context)\s*\(", segment)
        or re.search(r"\.map_err\s*\(", segment)
        or re.search(r"\b(?:map_err|context|with_context)\b", segment)
    )


def _statement_bounds(clean, pos):
    start = clean.rfind(";", 0, pos)
    start = 0 if start < 0 else start + 1
    # also stop at a brace boundary
    brace = max(clean.rfind("{", 0, pos), clean.rfind("}", 0, pos))
    if brace > start:
        start = brace + 1
    end = clean.find(";", pos)
    end = len(clean) if end < 0 else end + 1
    return start, end


def check_missing_context(clean, raw, rel, spans):
    findings = []
    for m in re.finditer(r"\.unwrap_or_else\s*\(\s*\|", clean):
        pos = m.start()
        if _is_test_code(clean, pos, spans) or _in_test_module_region(clean, pos):
            continue
        start, end = _statement_bounds(clean, pos)
        if _has_context(clean, start, end):
            continue
        line = _line_of(clean, pos)
        findings.append(
            Finding(
                rule="missing_error_context",
                file=rel,
                line=line,
                severity="warning",
                message="`unwrap_or_else` swallows the error without context",
                fix=CODE_MAP["missing_error_context"],
                symbol="unwrap_or_else",
            )
        )
    for m in re.finditer(r"\bErr\s*\(\s*[A-Za-z_][A-Za-z0-9_]*\s*::", clean):
        pos = m.start()
        if _is_test_code(clean, pos, spans) or _in_test_module_region(clean, pos):
            continue
        start, end = _statement_bounds(clean, pos)
        segment = clean[start:end]
        # a bare `return Err(Type::Variant(...))` with no source attached
        if not re.search(r"#\[(?:from|source)\]", segment):
            line = _line_of(clean, pos)
            findings.append(
                Finding(
                    rule="missing_error_context",
                    file=rel,
                    line=line,
                    severity="info",
                    message="`Err(..)` is returned without an attached source error",
                    fix=CODE_MAP["missing_error_context"],
                    symbol="Err(..)",
                )
            )
    return findings


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------


def iter_rs_files(targets):
    for target in targets:
        path = Path(target)
        if path.is_dir():
            for child in sorted(path.rglob("*.rs")):
                yield child
        elif path.is_file() and path.suffix == ".rs":
            yield path


def analyze_file(path: Path, max_array: int, rel: str | None = None):
    rel = rel or str(path)
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return [], {"file": rel, "error": str(exc)}
    if len(raw) > MAX_SCAN_BYTES:
        return [], {"file": rel, "error": "file exceeds 4 MiB scan limit"}
    clean = strip_comments_and_strings(raw)
    spans = _function_spans(clean)
    findings = []
    findings += check_unwrap_expect(clean, raw, rel, spans)
    findings += check_unsafe(clean, raw, rel)
    findings += check_blocking_async(clean, raw, rel, spans)
    findings += check_large_arrays(clean, raw, rel, spans, max_array)
    findings += check_clone_in_loop(clean, raw, rel, spans)
    findings += check_missing_context(clean, raw, rel, spans)
    findings.sort(key=lambda f: (f.file, f.line, f.rule))
    return [f.as_dict() for f in findings], None


def build_parser():
    parser = argparse.ArgumentParser(
        prog="rust_analyze.py",
        description="Static risk analysis for Rust sources: panics, undocumented unsafe, blocking async, stack arrays, loop clones, error context.",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        default=["."],
        help="Files or directories to scan (default: current directory).",
    )
    parser.add_argument("--json", action="store_true", help="Emit a single JSON object on stdout.")
    parser.add_argument(
        "--max-array",
        type=int,
        default=DEFAULT_MAX_ARRAY,
        help=f"Report stack arrays with at least N elements (default: {DEFAULT_MAX_ARRAY}).",
    )
    parser.add_argument(
        "--fail-on",
        default="error",
        help="Exit nonzero when a finding of this severity is present: error|warning|info|none (default: error).",
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    targets = args.paths or ["."]
    findings = []
    errors = []
    files_scanned = 0
    for path in iter_rs_files(targets):
        files_scanned += 1
        file_findings, error = analyze_file(path, args.max_array)
        if error:
            errors.append(error)
            continue
        findings.extend(file_findings)

    if files_scanned == 0:
        print(
            json.dumps(
                {
                    "tool": "rust_analyze",
                    "files_scanned": 0,
                    "findings": [],
                    "errors": [{"file": ".", "error": "no .rs files found"}],
                    "summary": {},
                }
            )
            if args.json
            else "no .rs files found\n",
            file=sys.stdout,
        )
        return 2

    by_rule = {}
    by_severity = {}
    for f in findings:
        by_rule[f["rule"]] = by_rule.get(f["rule"], 0) + 1
        by_severity[f["severity"]] = by_severity.get(f["severity"], 0) + 1

    payload = {
        "tool": "rust_analyze",
        "files_scanned": files_scanned,
        "findings": findings,
        "errors": errors,
        "summary": {
            "total": len(findings),
            "by_rule": dict(sorted(by_rule.items())),
            "by_severity": dict(sorted(by_severity.items())),
        },
    }

    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=False))
    else:
        print(f"scanned {files_scanned} file(s), {len(findings)} finding(s)")
        for f in findings:
            print(f"  [{f['severity']}] {f['file']}:{f['line']} {f['rule']}: {f['message']}")
            print(f"      fix: {f['fix']}")
        for e in errors:
            print(f"  [error] {e['file']}: {e['error']}")

    threshold = args.fail_on
    if threshold != "none" and by_severity.get(threshold, 0) > 0:
        return 1
    if errors:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())