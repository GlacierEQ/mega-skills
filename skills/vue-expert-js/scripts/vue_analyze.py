#!/usr/bin/env python3
"""Static Vue 3 single-file-component checks (textual, stdlib only).

Parses ``.vue`` SFCs without a compiler so the checks run anywhere:

* ``missing_key``      - ``v-for`` element has no ``:key`` / ``v-bind:key``
* ``v_if_with_v_for``  - ``v-if`` and ``v-for`` on the same element
* ``mutating_prop``    - assignment / update to a declared prop
* ``missing_emits``    - ``emit('x')`` with no ``defineEmits`` entry
* ``watch_without_cleanup`` - ``watch()`` with no ``onUnmounted`` / ``watchEffect``
* ``api_mix``          - Options API and Composition API in one component

Every finding carries ``file``, ``line``, ``rule``, ``severity`` and a
deterministic ``fix`` string.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

SEVERITY = {
    "missing_key": "high",
    "v_if_with_v_for": "high",
    "mutating_prop": "high",
    "missing_emits": "medium",
    "watch_without_cleanup": "medium",
    "api_mix": "low",
}

FIX = {
    "missing_key": "Bind a stable :key to the v-for element (e.g. :key=\"item.id\").",
    "v_if_with_v_for": "Move v-if to a wrapper/template or filter with computed.",
    "mutating_prop": "Emit an update event or copy the prop into local state.",
    "missing_emits": "Declare the event in defineEmits([...]) or emit('update:...').",
    "watch_without_cleanup": "Return a cleanup from the watcher or add onUnmounted().",
    "api_mix": "Pick one API style per component; use <script setup> for Composition API.",
}

# --------------------------------------------------------------------------
# block / tag helpers
# --------------------------------------------------------------------------

_BLOCK_RE = re.compile(r"<(script|template|style)\b([^>]*)>", re.I)
_TAG_RE = re.compile(r"<(/?)([A-Za-z][\w.-]*)((?:\"[^\"]*\"|'[^']*'|[^>\"'])*?)(/?)>", re.S)
_ATTR_RE = re.compile(
    r"""([@:#]?[A-Za-z_][\w:.\-\[\]]*)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?""",
    re.S,
)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)


def line_of(text: str, index: int) -> int:
    """1-based line number for a character offset."""
    return text.count("\n", 0, index) + 1


def blocks(text: str) -> list[tuple[str, str, int]]:
    """Return ``(kind, body, body_offset)`` for each top-level SFC block.

    ``body_offset`` is the index in ``text`` where the block body starts, so
    findings can be mapped back to real line numbers.
    """
    out: list[tuple[str, str, int]] = []
    for m in _BLOCK_RE.finditer(text):
        kind = m.group(1).lower()
        start = m.end()
        close = re.search(r"</%s\s*>" % kind, text[start:], re.I)
        end = start + close.start() if close else len(text)
        out.append((kind, text[start:end], start))
    return out


def tags(fragment: str, base: int) -> list[dict]:
    """Yield tag dicts with absolute line numbers for a fragment."""
    for m in _TAG_RE.finditer(fragment):
        yield {
            "closing": bool(m.group(1)),
            "name": m.group(2),
            "attrs": parse_attrs(m.group(3)),
            "self_closing": bool(m.group(4)),
            "line": line_of(fragment, base + m.start()),
        }


def parse_attrs(raw: str) -> list[tuple[str, str]]:
    """Parse an attribute string into ``(name, value)`` pairs."""
    out: list[tuple[str, str]] = []
    for m in _ATTR_RE.finditer(raw):
        name = m.group(1)
        if not name:
            continue
        value = m.group(2)
        if value is None:
            value = m.group(3)
        if value is None:
            value = m.group(4) or ""
        out.append((name, value))
    return out


def attr_map(attrs: list[tuple[str, str]]) -> dict[str, str]:
    return {name: value for name, value in attrs}


def has_key(attrs: dict[str, str]) -> bool:
    return any(k in attrs for k in (":key", "v-bind:key", "key"))


# --------------------------------------------------------------------------
# script analysis
# --------------------------------------------------------------------------

_DEFINE_PROPS_RE = re.compile(r"defineProps\s*(?:<[^>]*>)?\s*\(\s*\{", re.S)
_PROP_KEY_RE = re.compile(r"^\s*(['\"]?)([A-Za-z_$][\w$]*)\1\s*:", re.M)
_DEFINE_EMITS_RE = re.compile(r"defineEmits\s*(?:<[^>]*>)?\s*\(\s*\[", re.S)
_STRING_RE = re.compile(r"""['"]([^'"]+)['"]""")
_EMIT_CALL_RE = re.compile(r"""\bemit\s*\(\s*['"]([^'"]+)['"]""")
_OPTIONS_KEYS = ("data", "methods", "computed", "mounted", "created", "props", "watch")
_SCRIPT_SETUP_RE = re.compile(r"<script\b([^>]*)>", re.I)


def _brace_body(text: str, open_idx: int) -> str:
    """Return the text inside the ``{`` at ``open_idx`` (brace matched)."""
    depth = 0
    for i in range(open_idx, len(text)):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1 : i]
    return text[open_idx + 1 :]


def declared_props(script: str) -> set[str]:
    props: set[str] = set()
    for m in _DEFINE_PROPS_RE.finditer(script):
        body = _brace_body(script, m.end() - 1)
        props.update(_PROP_KEY_RE.findall(body) and [k for _, k in _PROP_KEY_RE.findall(body)])
    return props


def declared_emits(script: str) -> set[str]:
    emits: set[str] = set()
    for m in _DEFINE_EMITS_RE.finditer(script):
        close = script.find("]", m.end())
        body = script[m.end() : close if close != -1 else len(script)]
        emits.update(_STRING_RE.findall(body))
    # object syntax: defineEmits({ select: (id) => ... })
    for m in re.finditer(r"defineEmits\s*(?:<[^>]*>)?\s*\(\s*\{", script):
        body = _brace_body(script, m.end() - 1)
        emits.update(_PROP_KEY_RE.findall(body) and [k for _, k in _PROP_KEY_RE.findall(body)])
    return emits


def emitted_events(script: str) -> list[tuple[str, int]]:
    return [(m.group(1), m.start()) for m in _EMIT_CALL_RE.finditer(script)]


def has_watch_cleanup(script: str) -> bool:
    return bool(re.search(r"\bonUnmounted\s*\(", script)) or bool(
        re.search(r"\bwatchEffect\s*\(", script)
    )


def is_options_api(script: str) -> bool:
    """Options API markers: ``export default { data() {...} }`` etc."""
    if not re.search(r"\bexport\s+default\s*\{", script):
        return False
    body = _brace_body(script, re.search(r"\bexport\s+default\s*\{", script).end() - 1)
    return any(re.search(r"^\s*%s\s*[:(]" % k, body, re.M) for k in _OPTIONS_KEYS)


def script_has_composition(script: str) -> bool:
    return bool(
        re.search(r"\b(defineProps|defineEmits|ref|reactive|computed|watch|onMounted)\s*\(", script)
        or re.search(r"\b(import\s+.*\bfrom\s+['\"]vue['\"])", script)
    )


# --------------------------------------------------------------------------
# template analysis
# --------------------------------------------------------------------------


def analyze_template(template: str, base: int, props: set[str]) -> list[dict]:
    findings: list[dict] = []
    for tag in tags(template, base):
        if tag["closing"]:
            continue
        attrs = tag["attrs"]
        names = {n for n, _ in attrs}
        line = tag["line"]

        if "v-for" in names and not has_key(attr_map(attrs)):
            findings.append(_finding("missing_key", line, tag["name"]))

        if "v-if" in names and "v-for" in names:
            findings.append(_finding("v_if_with_v_for", line, tag["name"]))

        # mutation through a directive or handler: @click="count++", :class="obj.x = 1"
        for name, value in attrs:
            target = _directive_target(name)
            if target is None:
                continue
            if _mutates(value, props):
                findings.append(
                    _finding("mutating_prop", line, tag["name"], extra=target)
                )
                break
    return findings


def _directive_target(name: str) -> str | None:
    """Map an attribute name to the prop-ish target it can mutate."""
    m = re.match(r"^(?::|v-bind:|@|v-on:)([A-Za-z_$][\w$.\-]*)$", name)
    return m.group(1) if m else None


_PROP_WRITE_RE = re.compile(
    r"(?<![\w$.])([A-Za-z_$][\w$]*(?:\.[\w$]+)*)\s*(?:\+\+|--|[+\-*/]?=(?!=))"
)


def _mutates(value: str, props: set[str]) -> bool:
    if not value:
        return False
    for m in _PROP_WRITE_RE.finditer(value):
        root = m.group(1).split(".")[0]
        if root in props:
            return True
    return False


def _finding(rule: str, line: int, element: str, extra: str | None = None) -> dict:
    out = {
        "rule": rule,
        "severity": SEVERITY[rule],
        "line": line,
        "element": element,
        "fix": FIX[rule],
    }
    if extra:
        out["detail"] = extra
    return out


# --------------------------------------------------------------------------
# file analysis
# --------------------------------------------------------------------------


def analyze(text: str, filename: str = "<stdin>") -> dict:
    """Analyze one SFC's text and return ``{file, findings, summary}``."""
    cleaned = _COMMENT_RE.sub(lambda m: " " * len(m.group(0)), text)
    findings: list[dict] = []
    props: set[str] = set()
    scripts: list[tuple[str, int]] = []

    for kind, body, offset in blocks(cleaned):
        if kind == "script":
            scripts.append((body, offset))
        elif kind == "template":
            findings.extend(analyze_template(body, offset, props))

    # props may be declared in any script block; template already scanned with
    # the pre-pass below, so re-scan templates once props are known.
    for body, _ in scripts:
        props |= declared_props(body)

    if props:
        tmpl_findings: list[dict] = []
        for kind, body, offset in blocks(cleaned):
            if kind == "template":
                tmpl_findings.extend(analyze_template(body, offset, props))
        findings = [f for f in findings if f["rule"] not in ("mutating_prop",)]
        findings.extend(tmpl_findings)

    composition = any(_SCRIPT_SETUP_RE.search(text) and "setup" in m.group(1)
                      for m in _SCRIPT_SETUP_RE.finditer(text))
    for body, offset in scripts:
        emits = declared_emits(body)
        for event, pos in emitted_events(body):
            if emits and event not in emits:
                findings.append(
                    _attach(_finding("missing_emits", line_of(body, offset + pos), "<script>"),
                            event)
                )
        if re.search(r"\bwatch\s*\(", body) and not has_watch_cleanup(body):
            m = re.search(r"\bwatch\s*\(", body)
            findings.append(
                _finding("watch_without_cleanup", line_of(body, offset + m.start()), "<script>")
            )
        if is_options_api(body) and (composition or script_has_composition(body)):
            findings.append(
                _finding("api_mix", line_of(body, offset + 1), "<script>")
            )

    findings.sort(key=lambda f: (f["line"], f["rule"]))
    counts: dict[str, int] = {}
    for f in findings:
        counts[f["rule"]] = counts.get(f["rule"], 0) + 1
    return {
        "file": filename,
        "findings": findings,
        "summary": {
            "total": len(findings),
            "by_rule": dict(sorted(counts.items())),
        },
    }


def _attach(finding: dict, detail: str) -> dict:
    finding["detail"] = detail
    return finding


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def collect(paths: list[str]) -> list[Path]:
    targets: list[Path] = []
    for p in paths:
        path = Path(p)
        if path.is_dir():
            targets.extend(sorted(path.rglob("*.vue")))
        else:
            targets.append(path)
    return targets


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="vue_analyze.py",
        description="Static checks for Vue 3 single-file components.",
    )
    ap.add_argument("paths", nargs="*", help=".vue files or directories (default: stdin)")
    ap.add_argument("--json", action="store_true", help="emit one JSON object")
    ap.add_argument(
        "--fail-on-findings",
        action="store_true",
        help="exit 1 when any finding is reported",
    )
    args = ap.parse_args(argv)

    if args.paths:
        targets = collect(args.paths)
        if not targets:
            print("no .vue files found", file=sys.stderr)
            return 2
        reports = []
        for path in targets:
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                print(f"cannot read {path}: {exc}", file=sys.stderr)
                return 2
            reports.append(analyze(text, str(path)))
    else:
        reports = [analyze(sys.stdin.read(), "<stdin>")]

    total = sum(r["summary"]["total"] for r in reports)
    payload = {
        "files": [r for r in reports],
        "total_findings": total,
    }

    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=False))
    else:
        for r in reports:
            print(f"{r['file']}: {r['summary']['total']} finding(s)")
            for f in r["findings"]:
                extra = f.get("detail", "")
                print(f"  L{f['line']} [{f['severity']}] {f['rule']} <{f['element']}> {extra}")
                print(f"      fix: {f['fix']}")
        print(f"total: {total}")

    if args.fail_on_findings and total:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())