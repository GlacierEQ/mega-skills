#!/usr/bin/env python3
"""Fail-closed linter for agent loop definitions (JSON or YAML).

A loop definition declares its trigger, actions, verification, stopping
condition, guardrails, and handoff. This tool statically validates that
declaration and refuses to pass a loop that could run without a bound,
without an observable check, with unguarded authority, on stale state, or
with an unclear stop.

Static analysis only: the file is read, never executed. The same input
always produces the same verdict. Standard library only.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

# --- Minimal YAML subset parser (block maps, block sequences, flow lists) ---

VAGUE = re.compile(
    r"\b(until happy|until done|until it works|when finished|when done|"
    r"looks good|seems fine|seems okay|good enough|eventually|"
    r"as needed|as appropriate|till it works|when ready)\b",
    re.IGNORECASE,
)

CONSEQUENTIAL = re.compile(
    r"\b(delete|destroy|drop|truncate|force|overwrite|production|prod\b|"
    r"deploy|publish|release|send|email|message|external|post|payment|"
    r"pay|refund|financial|charge|privacy|pii|secret|credential|token|"
    r"migrat\w*|irreversible|rm\s+-rf|git\s+push|rotate|revoke)\b",
    re.IGNORECASE,
)

FRESH_STATE = re.compile(
    r"\b(fresh|re-?read|reread|re-?observe|reobserve|current state|"
    r"latest|up[- ]to[- ]date|re-?check|recheck|refresh)\b",
    re.IGNORECASE,
)

APPROVAL = re.compile(
    r"\b(approv\w*|confirm\w*|consent|permission|authoriz\w*|sign[- ]?off|"
    r"explicit ok|ask first|human[- ]in[- ]the[- ]loop)\b",
    re.IGNORECASE,
)

NO_PROGRESS = re.compile(
    r"\b(no[- ]?progress|no progress|stagnat\w*|stuck|plateau\w*|"
    r"same result|unchanged|no improvement)\b",
    re.IGNORECASE,
)

MAX_KEYS = (
    "max_iterations",
    "max_cycles",
    "max_passes",
    "max_attempts",
    "max_retries",
    "iteration_limit",
    "cycle_limit",
    "budget",
)

REQUIRED_SECTIONS = (
    "trigger",
    "actions",
    "verification",
    "stopping",
    "guardrails",
    "handoff",
)

RULE_ORDER = (
    "required_sections",
    "unbounded_repetition",
    "missing_verification",
    "authority_without_guardrail",
    "stale_state_risk",
    "unclear_stop",
)


class YamlError(ValueError):
    """Raised when the input is not parseable as the supported YAML subset."""


def _strip_comment(line: str) -> str:
    out = []
    quote = None
    for ch in line:
        if quote:
            out.append(ch)
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
            out.append(ch)
        elif ch == "#":
            break
        else:
            out.append(ch)
    return "".join(out).rstrip()


def _split_flow(text: str) -> list[str]:
    parts, buf, quote = [], [], None
    for ch in text:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
            buf.append(ch)
        elif ch == ",":
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip() != ""]


def _scalar(token: str):
    t = token.strip()
    if t == "":
        return None
    if len(t) >= 2 and t[0] == t[-1] and t[0] in "'\"":
        return t[1:-1]
    if t.startswith("[") and t.endswith("]"):
        return [_scalar(p) for p in _split_flow(t[1:-1])]
    low = t.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    if low in ("null", "~"):
        return None
    try:
        return int(t)
    except ValueError:
        pass
    try:
        return float(t)
    except ValueError:
        pass
    return t


def _is_kv(text: str) -> bool:
    if text.startswith(("[", "'", '"')):
        return False
    idx = text.find(":")
    if idx <= 0:
        return False
    return idx == len(text) - 1 or text[idx + 1] == " "


def _parse_map(lines, i, indent):
    result = {}
    while i < len(lines):
        ind, text = lines[i]
        if ind < indent or (ind == indent and text.startswith("-")):
            break
        if ind > indent:
            raise YamlError("unexpected indentation at line %d" % (i + 1))
        if not _is_kv(text):
            raise YamlError("expected 'key: value' at line %d" % (i + 1))
        key, _, rest = text.partition(":")
        key = key.strip()
        rest = rest.strip()
        i += 1
        if rest:
            result[key] = _scalar(rest)
        elif i < len(lines) and lines[i][0] > indent:
            result[key], i = _parse_block(lines, i, lines[i][0])
        else:
            result[key] = None
    return result, i


def _parse_seq(lines, i, indent):
    items = []
    while i < len(lines):
        ind, text = lines[i]
        if ind != indent or not text.startswith("-"):
            break
        content = text[1:].strip()
        i += 1
        if content == "":
            if i < len(lines) and lines[i][0] > indent:
                val, i = _parse_block(lines, i, lines[i][0])
                items.append(val)
            else:
                items.append(None)
            continue
        if _is_kv(content):
            item = {}
            key, _, rest = content.partition(":")
            key = key.strip()
            rest = rest.strip()
            if rest:
                item[key] = _scalar(rest)
            elif i < len(lines) and lines[i][0] > indent:
                item[key], i = _parse_block(lines, i, lines[i][0])
            else:
                item[key] = None
            if i < len(lines) and lines[i][0] > indent:
                more, i = _parse_map(lines, i, lines[i][0])
                item.update(more)
            items.append(item)
        else:
            items.append(_scalar(content))
    return items, i


def _parse_block(lines, i, indent):
    if i >= len(lines):
        return None, i
    if lines[i][1].startswith("-"):
        return _parse_seq(lines, i, indent)
    return _parse_map(lines, i, indent)


def parse_yaml(text: str):
    lines = []
    for raw in text.splitlines():
        stripped = _strip_comment(raw)
        if stripped.strip() == "":
            continue
        indent = len(stripped) - len(stripped.lstrip(" "))
        lines.append((indent, stripped.strip()))
    if not lines:
        raise YamlError("empty document")
    value, i = _parse_block(lines, 0, lines[0][0])
    if i != len(lines):
        raise YamlError("could not parse document near line %d" % (i + 1))
    return value


def load_definition(path: Path):
    text = path.read_text(encoding="utf-8")
    suffix = path.suffix.lower()
    if suffix == ".json":
        return json.loads(text)
    if suffix in (".yaml", ".yml"):
        return parse_yaml(text)
    # Unknown suffix: try JSON first, then the YAML subset.
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return parse_yaml(text)


# --- Helpers ---------------------------------------------------------------

def _as_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return " ".join(_text(v) for v in value)
    if isinstance(value, dict):
        return " ".join(_text(v) for v in value.values())
    return str(value)


def _blank(value) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    if isinstance(value, (list, dict)):
        return len(value) == 0
    return False


def _positive_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


# --- Rules -----------------------------------------------------------------

def rule_required_sections(defn: dict) -> list[dict]:
    out = []
    for field in REQUIRED_SECTIONS:
        if field not in defn:
            out.append(_f("required_sections", "high", field,
                          "Loop is missing the required '%s' section." % field))
        elif _blank(defn.get(field)):
            out.append(_f("required_sections", "high", field,
                          "Required section '%s' is empty." % field))
    return out


def _max_bound(stopping) -> bool:
    if not isinstance(stopping, dict):
        return False
    for key in MAX_KEYS:
        if _positive_int(stopping.get(key)):
            return True
    return False


def _no_progress_stop(stopping) -> bool:
    if isinstance(stopping, dict):
        for key in ("no_progress_stop", "stop_on_no_progress", "stagnation_stop"):
            if stopping.get(key) is True:
                return True
        if NO_PROGRESS.search(_text(stopping.get("no_progress"))):
            return True
    return NO_PROGRESS.search(_text(stopping))


def rule_unbounded_repetition(defn: dict) -> list[dict]:
    stopping = defn.get("stopping")
    if _max_bound(stopping) or _no_progress_stop(stopping):
        return []
    return [_f("unbounded_repetition", "high", "stopping",
               "No max-iteration bound and no no-progress stop; repetition is "
               "unbounded. Add stopping.max_iterations or a no-progress stop.")]


def rule_missing_verification(defn: dict) -> list[dict]:
    verification = defn.get("verification")
    entries = [e for e in _as_list(verification) if not _blank(e)]
    if not entries:
        return [_f("missing_verification", "high", "verification",
                   "No verification step; the loop cannot tell whether an "
                   "action helped.")]
    if all(VAGUE.search(_text(e)) for e in entries):
        return [_f("missing_verification", "high", "verification",
                   "Verification is subjective and irreproducible; replace "
                   "vague wording with an observable, repeatable check.")]
    return []


def rule_authority_without_guardrail(defn: dict) -> list[dict]:
    authority = [a for a in _as_list(defn.get("authority")) if not _blank(a)]
    if not authority:
        return []
    guardrails = [g for g in _as_list(defn.get("guardrails")) if not _blank(g)]
    guard_text = _text(guardrails)
    if not guardrails:
        return [_f("authority_without_guardrail", "high", "guardrails",
                   "Loop declares authority (%s) but no guardrails." %
                   ", ".join(_text(a) for a in authority))]
    if not APPROVAL.search(guard_text):
        consequential = [a for a in authority if CONSEQUENTIAL.search(_text(a))]
        if consequential:
            return [_f("authority_without_guardrail", "high", "guardrails",
                       "Consequential authority (%s) has no approval or "
                       "confirmation guardrail." %
                       ", ".join(_text(a) for a in consequential))]
    return []


def rule_stale_state_risk(defn: dict) -> list[dict]:
    actions = [a for a in _as_list(defn.get("actions")) if not _blank(a)]
    if not actions:
        return []
    guardrails = [g for g in _as_list(defn.get("guardrails")) if not _blank(g)]
    if FRESH_STATE.search(_text(guardrails)):
        return []
    if FRESH_STATE.search(_text(actions)):
        return []
    return [_f("stale_state_risk", "medium", "guardrails",
               "No fresh-state or re-read guardrail; actions may run on stale "
               "state carried from an earlier cycle.")]


def rule_unclear_stop(defn: dict) -> list[dict]:
    stopping = defn.get("stopping")
    if _blank(stopping):
        return [_f("unclear_stop", "high", "stopping",
                   "Stopping condition is missing; the loop has no terminal "
                   "state.")]
    text = _text(stopping)
    terminal = []
    if isinstance(stopping, dict):
        terminal = _as_list(stopping.get("terminal_states"))
    terminal = [t for t in terminal if not _blank(t)]
    vague = bool(VAGUE.search(text))
    if vague and not terminal and not _max_bound(stopping):
        return [_f("unclear_stop", "high", "stopping",
                   "Stop condition is vague ('%s') with no terminal states or "
                   "bound; the finish line is unclear." % VAGUE.search(text).group(0))]
    if not terminal and not _max_bound(stopping) and not _no_progress_stop(stopping):
        return [_f("unclear_stop", "medium", "stopping",
                   "No named terminal states, iteration bound, or no-progress "
                   "stop; it is unclear when the loop ends.")]
    return []


def _f(rule, severity, field, message) -> dict:
    return {"rule": rule, "severity": severity, "field": field,
            "message": message}


RULES = {
    "required_sections": rule_required_sections,
    "unbounded_repetition": rule_unbounded_repetition,
    "missing_verification": rule_missing_verification,
    "authority_without_guardrail": rule_authority_without_guardrail,
    "stale_state_risk": rule_stale_state_risk,
    "unclear_stop": rule_unclear_stop,
}


def lint(defn) -> dict:
    if not isinstance(defn, dict):
        return {
            "verdict": "error",
            "findings": [_f("required_sections", "high", "<root>",
                            "Loop definition must be a mapping at the top level.")],
            "rule_results": {r: "error" for r in RULE_ORDER},
            "summary": {"total": 1, "high": 1, "medium": 0, "low": 0},
        }
    findings = []
    rule_results = {}
    for rule in RULE_ORDER:
        produced = RULES[rule](defn)
        rule_results[rule] = "fail" if produced else "pass"
        findings.extend(produced)
    summary = {"total": len(findings), "high": 0, "medium": 0, "low": 0}
    for item in findings:
        summary[item["severity"]] = summary.get(item["severity"], 0) + 1
    return {
        "verdict": "pass" if not findings else "fail",
        "findings": findings,
        "rule_results": rule_results,
        "summary": summary,
    }


def _print_human(result: dict, name: str) -> None:
    print("Loop: %s" % name)
    print("Verdict: %s" % result["verdict"].upper())
    if not result["findings"]:
        print("All rules passed.")
        return
    for item in result["findings"]:
        print("- [%s] %s (%s): %s" % (
            item["severity"].upper(), item["rule"], item["field"],
            item["message"]))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="loop_lint.py",
        description="Fail-closed validator for agent loop definitions "
                    "(JSON or YAML). Exits 0 only when every rule passes.",
    )
    ap.add_argument("loop", help="Path to the loop definition (.json/.yaml)")
    ap.add_argument("--json", action="store_true",
                    help="Emit a single JSON verdict object on stdout")
    args = ap.parse_args(argv)

    path = Path(args.loop)
    name = path.stem
    try:
        defn = load_definition(path)
    except FileNotFoundError:
        result = {
            "verdict": "error",
            "findings": [_f("required_sections", "high", "<file>",
                            "Loop definition not found: %s" % path)],
            "rule_results": {r: "error" for r in RULE_ORDER},
            "summary": {"total": 1, "high": 1, "medium": 0, "low": 0},
        }
        if args.json:
            print(json.dumps({"loop": name, **result}, sort_keys=True))
        else:
            _print_human(result, name)
        return 2
    except (json.JSONDecodeError, YamlError, UnicodeDecodeError) as exc:
        result = {
            "verdict": "error",
            "findings": [_f("required_sections", "high", "<file>",
                            "Could not parse loop definition: %s" % exc)],
            "rule_results": {r: "error" for r in RULE_ORDER},
            "summary": {"total": 1, "high": 1, "medium": 0, "low": 0},
        }
        if args.json:
            print(json.dumps({"loop": name, **result}, sort_keys=True))
        else:
            _print_human(result, name)
        return 2

    result = lint(defn)
    payload = {"loop": name, **result}
    if args.json:
        print(json.dumps(payload, sort_keys=True))
    else:
        _print_human(result, name)
    return 0 if result["verdict"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())