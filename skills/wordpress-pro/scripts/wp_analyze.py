#!/usr/bin/env python3
"""Static security/quality analyzer for WordPress themes and plugins.

Scans a theme or plugin directory for PHP files and reports common
WordPress defects: direct database queries that bypass $wpdb->prepare(),
request handlers without nonce verification, unescaped output, enqueued
assets without a version string, deprecated functions/hooks, and
translation calls that omit a text domain.

The scan is deterministic, stdlib-only, performs no network access and
writes nothing outside the paths the caller supplies.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys

# ---------------------------------------------------------------------------
# Rule metadata
# ---------------------------------------------------------------------------

DB_METHODS = ("get_results", "get_var", "get_row", "get_col", "query")

NONCE_VERIFIERS = ("wp_verify_nonce", "check_ajax_referer", "check_admin_referer")

ESCAPERS = (
    "esc_html", "esc_attr", "esc_url", "esc_js", "esc_textarea", "esc_sql",
    "wp_kses", "wp_kses_post", "absint", "intval", "floatval",
    "sanitize_text_field", "sanitize_key", "sanitize_email",
    "number_format_i18n", "esc_html__", "esc_attr__", "esc_url__",
    "esc_html_e", "esc_attr_e", "esc_url_e", "esc_html_x", "esc_attr_x",
)

# Deprecated WordPress/PHP functions and the version that retired them.
DEPRECATED_FUNCS = {
    "create_function": "removed in PHP 8 (use anonymous functions)",
    "each": "removed in PHP 8 (use foreach)",
    "get_currentuserinfo": "deprecated since WP 4.5 (use wp_get_current_user())",
    "screen_icon": "deprecated since WP 3.8",
    "get_screen_icon": "deprecated since WP 3.8",
    "attribute_escape": "deprecated since WP 2.8 (use esc_attr())",
    "clean_url": "deprecated since WP 3.0 (use esc_url())",
    "js_escape": "deprecated since WP 2.8 (use esc_js())",
    "wp_get_http": "deprecated since WP 4.4 (use WP_Http)",
    "wp_get_sites": "deprecated since WP 4.6 (use get_sites())",
    "get_usermeta": "deprecated since WP 3.0 (use get_user_meta())",
    "update_usermeta": "deprecated since WP 3.0 (use update_user_meta())",
    "delete_usermeta": "deprecated since WP 3.0 (use delete_user_meta())",
    "sanitize_url": "deprecated since WP 2.8 (use esc_url_raw())",
    "like_escape": "deprecated since WP 4.0 (use $wpdb->esc_like())",
}

# Deprecated action/filter hooks.
DEPRECATED_HOOKS = {
    "wpmu_options": "deprecated since WP 3.0",
    "wpmu_update_options": "deprecated since WP 3.0",
    "delete_user": "deprecated since WP 5.5 (use wp_delete_user)",
    "make_spam_user": "deprecated since WP 3.0",
    "make_ham_user": "deprecated since WP 3.0",
    "default_content": "deprecated since WP 3.0",
}

# Translation functions and their required positional argument counts
# (the final argument is the text domain).
TRANSLATION_ARGS = {
    "__": 2, "_e": 2,
    "esc_html__": 2, "esc_attr__": 2, "esc_url__": 2,
    "esc_html_e": 2, "esc_attr_e": 2, "esc_url_e": 2,
    "_x": 3, "esc_html_x": 3, "esc_attr_x": 3,
    "_n": 4, "_nx": 5,
}


# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------

def strip_comments(text: str) -> str:
    """Remove // # and /* */ comments while preserving string literals.

    Newlines are kept so that line numbers stay aligned with the source.
    """
    out = []
    i, n = 0, len(text)
    quote = None
    while i < n:
        ch = text[i]
        if quote:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "#":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                if text[i] == "\n":
                    out.append("\n")
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def line_of(text: str, index: int) -> int:
    return text.count("\n", 0, index) + 1


def extract_call(clean: str, open_idx: int) -> tuple[str, int]:
    """Return (argument_text, index_after_closing_paren) for a call whose
    opening paren sits at open_idx. Unbalanced input yields the remainder."""
    depth = 0
    i, n = open_idx, len(clean)
    quote = None
    start = open_idx + 1
    while i < n:
        ch = clean[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return clean[start:i], i + 1
        i += 1
    return clean[start:], n


def split_args(arg_text: str) -> list[str]:
    """Split a PHP argument list on top-level commas."""
    args, depth, quote, cur = [], 0, None, []
    i, n = 0, len(arg_text)
    while i < n:
        ch = arg_text[i]
        if quote:
            cur.append(ch)
            if ch == "\\" and i + 1 < n:
                cur.append(arg_text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            cur.append(ch)
        elif ch in "([{":
            depth += 1
            cur.append(ch)
        elif ch in ")]}":
            depth -= 1
            cur.append(ch)
        elif ch == "," and depth == 0:
            args.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail or args:
        args.append(tail)
    return args


def truthy_version(token: str) -> bool:
    """True when the version argument is a usable non-empty literal."""
    tok = token.strip()
    if tok in ("", "false", "null", "''", '""', "0"):
        return False
    return True


# ---------------------------------------------------------------------------
# Rule detectors
# ---------------------------------------------------------------------------

def detect_db_queries(clean: str, rel: str) -> list[dict]:
    findings = []
    for method in DB_METHODS:
        pattern = re.compile(r"\$wpdb\s*->\s*" + method + r"\s*\(")
        for match in pattern.finditer(clean):
            open_idx = clean.index("(", match.start())
            args, _ = extract_call(clean, open_idx)
            if "prepare" in args:
                continue
            findings.append({
                "file": rel,
                "line": line_of(clean, match.start()),
                "rule": "db_query_without_prepare",
                "severity": "high",
                "message": (
                    f"$wpdb->{method}() called without $wpdb->prepare(); "
                    "use a prepared statement for interpolated values."
                ),
            })
    return findings


def detect_missing_nonce(clean: str, rel: str) -> list[dict]:
    findings = []
    reads_request = re.search(r"\$_(POST|REQUEST|GET)\s*\[", clean) is not None
    has_verifier = any(name in clean for name in NONCE_VERIFIERS)
    if reads_request and not has_verifier:
        match = re.search(r"\$_(POST|REQUEST|GET)\s*\[", clean)
        findings.append({
            "file": rel,
            "line": line_of(clean, match.start()),
            "rule": "missing_nonce_check",
            "severity": "high",
            "message": (
                "Request input is read but no nonce verification "
                "(wp_verify_nonce/check_ajax_referer/check_admin_referer) is present."
            ),
        })
    return findings


def detect_unescaped_output(clean: str, rel: str) -> list[dict]:
    findings = []
    for lineno, raw in enumerate(clean.splitlines(), start=1):
        stripped = raw.strip()
        if not stripped or stripped.startswith(("//", "#", "*", "/*")):
            continue
        if not re.search(r"(^|[^a-zA-Z0-9_])(echo|print)\b", raw) and "<?=" not in raw:
            continue
        # Only consider the code after the output construct.
        if "<?=" in raw:
            code = raw.split("<?=", 1)[1]
        else:
            code = re.split(r"(^|[^a-zA-Z0-9_])(echo|print)\b", raw, maxsplit=1)[-1]
        if "$" not in code:
            continue
        if any(fn in code for fn in ESCAPERS):
            continue
        findings.append({
            "file": rel,
            "line": lineno,
            "rule": "unescaped_output",
            "severity": "high",
            "message": "Variable output without an escaping function (esc_html/esc_attr/esc_url/...).",
        })
    return findings


def detect_enqueue_version(clean: str, rel: str) -> list[dict]:
    findings = []
    for func in ("wp_enqueue_script", "wp_enqueue_style"):
        pattern = re.compile(func + r"\s*\(")
        for match in pattern.finditer(clean):
            open_idx = clean.index("(", match.start())
            args, _ = extract_call(clean, open_idx)
            parts = split_args(args)
            version = parts[3] if len(parts) >= 4 else None
            if version is None or not truthy_version(version):
                findings.append({
                    "file": rel,
                    "line": line_of(clean, match.start()),
                    "rule": "enqueue_without_version",
                    "severity": "medium",
                    "message": (
                        f"{func}() is missing a version string (4th argument); "
                        "pass a version to control cache busting."
                    ),
                })
    return findings


def detect_deprecated(clean: str, rel: str) -> list[dict]:
    findings = []
    for lineno, raw in enumerate(clean.splitlines(), start=1):
        stripped = raw.strip()
        if stripped.startswith(("//", "#", "*", "/*")):
            continue
        for name, reason in DEPRECATED_FUNCS.items():
            if re.search(r"(?<![a-zA-Z0-9_>$])" + re.escape(name) + r"\s*\(", raw):
                findings.append({
                    "file": rel,
                    "line": lineno,
                    "rule": "deprecated_function",
                    "severity": "medium",
                    "message": f"{name}() is deprecated: {reason}.",
                })
        for hook in DEPRECATED_HOOKS:
            if re.search(r"['\"]" + re.escape(hook) + r"['\"]", raw):
                findings.append({
                    "file": rel,
                    "line": lineno,
                    "rule": "deprecated_hook",
                    "severity": "medium",
                    "message": f"Hunk '{hook}' is deprecated: {DEPRECATED_HOOKS[hook]}.",
                })
    return findings


def detect_text_domain(clean: str, rel: str) -> list[dict]:
    findings = []
    for func, needed in TRANSLATION_ARGS.items():
        pattern = re.compile(r"(?<![a-zA-Z0-9_>$])" + re.escape(func) + r"\s*\(")
        for match in pattern.finditer(clean):
            open_idx = clean.index("(", match.start())
            args, _ = extract_call(clean, open_idx)
            parts = split_args(args)
            # Trailing empty arg from a missing domain still counts as present;
            # require the positional slot to exist and be non-empty.
            domain = parts[needed - 1] if len(parts) >= needed else ""
            if not domain.strip():
                findings.append({
                    "file": rel,
                    "line": line_of(clean, match.start()),
                    "rule": "missing_text_domain",
                    "severity": "low",
                    "message": (
                        f"{func}() called without a text domain; pass the domain "
                        "as the final argument for translations to load."
                    ),
                })
    return findings


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------

def iter_php_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for name in sorted(filenames):
            if name.endswith(".php"):
                yield Path(dirpath) / name


def analyze(root: Path) -> dict:
    findings: list[dict] = []
    scanned = 0
    for path in iter_php_files(root):
        scanned += 1
        rel = str(path.relative_to(root))
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            findings.append({
                "file": rel, "line": 0, "rule": "read_error",
                "severity": "high", "message": f"Could not read file: {exc}",
            })
            continue
        clean = strip_comments(raw)
        findings.extend(detect_db_queries(clean, rel))
        findings.extend(detect_missing_nonce(clean, rel))
        findings.extend(detect_unescaped_output(clean, rel))
        findings.extend(detect_enqueue_version(clean, rel))
        findings.extend(detect_deprecated(clean, rel))
        findings.extend(detect_text_domain(clean, rel))

    findings.sort(key=lambda f: (f["file"], f["line"], f["rule"]))
    summary: dict[str, int] = {}
    for finding in findings:
        summary[finding["rule"]] = summary.get(finding["rule"], 0) + 1

    return {
        "skill": "wordpress-pro",
        "root": str(root),
        "files_scanned": scanned,
        "findings": findings,
        "summary": dict(sorted(summary.items())),
        "status": "ok" if scanned else "no_php_files",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Scan a WordPress theme/plugin directory for security and quality defects.",
    )
    parser.add_argument("path", help="Theme or plugin directory to scan")
    parser.add_argument("--json", action="store_true", help="Emit a single JSON object")
    args = parser.parse_args(argv)

    root = Path(args.path)
    if not root.exists():
        print(f"wp_analyze: path does not exist: {root}", file=sys.stderr)
        return 2
    if not root.is_dir():
        print(f"wp_analyze: not a directory: {root}", file=sys.stderr)
        return 2

    result = analyze(root)
    text = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.json:
        sys.stdout.write(text)
    else:
        print(f"Scanned {result['files_scanned']} PHP file(s) under {result['root']}")
        if not result["findings"]:
            print("No findings.")
        for finding in result["findings"]:
            print(
                f"[{finding['severity']}] {finding['file']}:{finding['line']} "
                f"{finding['rule']}: {finding['message']}"
            )
        print(f"Total findings: {len(result['findings'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())