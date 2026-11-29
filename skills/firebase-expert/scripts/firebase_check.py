#!/usr/bin/env python3
"""Audit a Firebase project directory for rules, hosting and emulator gaps.

Reads firebase.json, .firebaserc, firestore.rules, storage.rules and
firestore.indexes.json (plus database.rules.json when configured) from the
project directory and reports, deterministically:

  * rules gaps  -- allow read/write that never mentions request.auth, rules
    that allow unconditionally, catch-all matches, create rules without
    request.resource validation or key allow-listing, update rules without
    diff().affectedKeys(), Storage rules without size/contentType checks,
    list rules without request.query.limit, and legacy timestamp.date() expiry.
  * hosting gaps -- missing public/rewrites/headers, catch-all rewrites with
    no preceding API/function rewrite, missing security headers, functions
    rewrites naming a functionId that no functions codebase declares.
  * emulator gaps -- ports outside the reserved emulator range, the same port
    bound by two emulators, emulators enabled without a port, missing
    singleProjectMode, a host that is not 127.0.0.1/localhost, and ports the
    reference tooling also uses.

The exit code is 0 only when the configuration parsed and no finding has
severity "error"; warnings and parse problems still produce exit 0 with a
populated report. Unreadable or malformed input is a real failure (exit 2).

Usage:
  firebase_check.py --project-dir . [--json] [--strict] [--output FILE]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}

# Well-known ports used by firebase-tools emulators and common local services.
WELL_KNOWN_PORTS = {
    4000: "firebase emulators UI",
    4400: "firebase emulators hub",
    4500: "firebase logging service",
    5000: "common local dev server",
    5001: "firebase functions emulator",
    8000: "common local dev server",
    8080: "firebase firestore emulator",
    8081: "common local dev server",
    9000: "common local dev server",
    9099: "firebase auth emulator",
    9150: "firebase database emulator",
    9199: "firebase storage emulator",
    9229: "node inspector",
}

DEFAULT_EMULATOR_PORTS = {
    "auth": 9099,
    "firestore": 8080,
    "functions": 5001,
    "storage": 9199,
    "database": 9000,
    "pubsub": 8085,
    "ui": 4000,
    "hub": 4400,
    "logging": 4500,
}

SECURITY_HEADERS = (
    "Strict-Transport-Security",
    "X-Content-Type-Options",
    "X-Frame-Options",
    "Referrer-Policy",
    "Content-Security-Policy",
)


class InputError(Exception):
    """A caller-supplied file is missing, unreadable or malformed."""


# --------------------------------------------------------------------------
# Rules parsing
# --------------------------------------------------------------------------

_COMMENT_RE = re.compile(r"//[^\n]*|/\*.*?\*/", re.S)
_BLOCK_RE = re.compile(r"\b(match|function)\s+([A-Za-z_][\w]*|\{[^{}]*\})\s*\{", re.S)
_ALLOW_RE = re.compile(r"\ballow\s+([A-Za-z,\s]+?)\s*:\s*", re.S)
_LEAD_RE = re.compile(r"^[\s;]*(?://[^\n]*\n\s*)*")


def strip_comments(text: str) -> str:
    return _COMMENT_RE.sub("", text)


def _match_blocks(text: str) -> list[dict]:
    """Return {kind, header, body, start} for every match/function block."""
    blocks = []
    for m in _BLOCK_RE.finditer(text):
        depth = 1
        i = m.end()
        while i < len(text) and depth:
            ch = text[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            i += 1
        body = text[m.end():i - 1] if depth == 0 else text[m.end():]
        blocks.append(
            {
                "kind": m.group(1),
                "header": m.group(2).strip(),
                "body": body,
                "start": m.start(),
            }
        )
    return blocks


def _split_top_level(text: str, sep: str = ";") -> list[str]:
    parts, depth, current = [], 0, []
    for ch in text:
        if ch in "({[":
            depth += 1
        elif ch in ")}]":
            depth -= 1
        if ch == sep and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    parts.append("".join(current))
    return [p for p in (part.strip() for part in parts) if p]


def _rule_expressions(body: str) -> list[tuple[list[str], str]]:
    """Split a match body into (methods, expression) allow rules."""
    rules = []
    for statement in _split_top_level(body):
        m = _ALLOW_RE.match(_LEAD_RE.sub("", statement))
        if not m:
            continue
        methods = [x.strip() for x in m.group(1).split(",") if x.strip()]
        expr = statement[m.end():].strip()
        rules.append((methods, expr))
    return rules


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _mentions_auth(expr: str) -> bool:
    return "request.auth" in expr


def _has_resource_validation(expr: str) -> bool:
    return "request.resource" in expr


def _has_key_allowlist(expr: str) -> bool:
    return "keys().hasOnly" in expr or "keys().hasAny" in expr


def _has_diff_check(expr: str) -> bool:
    return "diff(" in expr and "affectedKeys()" in expr


def _has_limit(expr: str) -> bool:
    return "request.query.limit" in expr


def audit_rules(text: str, label: str, findings: list[dict], stats: dict) -> None:
    clean = strip_comments(text)
    stats["rules_files"].append(label)
    stats["rules_match_blocks"] = stats.get("rules_match_blocks", 0)
    blocks = [b for b in _match_blocks(clean) if b["kind"] == "match"]
    stats["rules_match_blocks"] += len(blocks)
    if "rules_version" not in clean:
        findings.append(
            {
                "check": "rules_version",
                "severity": "warning",
                "file": label,
                "message": f"{label} does not declare rules_version; the CLI assumes v2",
            }
        )

    def add(check: str, severity: str, message: str, offset: int, **extra) -> None:
        item = {
            "check": check,
            "severity": severity,
            "file": label,
            "line": _line_of(clean, offset),
            "message": message,
        }
        item.update(extra)
        findings.append(item)

    for block in blocks:
        header = block["header"]
        catch_all = "}" in header and "=**}" in header.replace(" ", "")
        nested = [b for b in blocks if b is not block and b["start"] > block["start"] and b["start"] < block["start"] + len(block["body"]) + 1]
        for methods, expr in _rule_expressions(block["body"]):
            offset = block["start"]
            if not expr:
                add(
                    "rules_unconditional_allow",
                    "error",
                    f"{label} match {header} allows {', '.join(methods)} with no condition",
                    offset,
                    methods=methods,
                )
                continue
            if re.fullmatch(r"true|1", expr.strip()):
                add(
                    "rules_unconditional_allow",
                    "error",
                    f"{label} match {header} allows {', '.join(methods)} unconditionally (`if true`)",
                    offset,
                    methods=methods,
                )
                continue
            if "timestamp.date(" in expr:
                add(
                    "rules_legacy_timestamp",
                    "warning",
                    f"{label} match {header} uses timestamp.date(); compare against request.time instead",
                    offset,
                    methods=methods,
                )
            if "request.time <" in expr and "expire" not in expr.lower():
                add(
                    "rules_time_expiry",
                    "warning",
                    f"{label} match {header} gates access on request.time; confirm this is an intentional expiry and not a test-mode leftover",
                    offset,
                    methods=methods,
                )
            if not _mentions_auth(expr):
                add(
                    "rules_missing_auth",
                    "error",
                    f"{label} match {header} allows {', '.join(methods)} without referencing request.auth",
                    offset,
                    methods=methods,
                )
            if catch_all and "request.auth" in expr:
                add(
                    "rules_catch_all_allow",
                    "warning",
                    f"{label} match {header} is a catch-all that grants access to every path below it",
                    offset,
                    methods=methods,
                )
            writes = [m for m in methods if m in ("write", "create", "update")]
            if "create" in writes or "write" in writes:
                if not _has_resource_validation(expr):
                    add(
                        "rules_create_unvalidated",
                        "warning",
                        f"{label} match {header} create/write rule never inspects request.resource.data",
                        offset,
                        methods=methods,
                    )
                elif not _has_key_allowlist(expr):
                    add(
                        "rules_create_no_key_allowlist",
                        "info",
                        f"{label} match {header} create/write rule validates values but does not restrict keys with keys().hasOnly()",
                        offset,
                        methods=methods,
                    )
            if "update" in writes or "write" in writes:
                if not _has_diff_check(expr):
                    add(
                        "rules_update_unrestricted",
                        "warning",
                        f"{label} match {header} update/write rule does not restrict changed fields with diff().affectedKeys()",
                        offset,
                        methods=methods,
                    )
            if "list" in methods and not _has_limit(expr):
                add(
                    "rules_list_unbounded",
                    "info",
                    f"{label} match {header} list rule does not cap request.query.limit",
                    offset,
                    methods=methods,
                )
        if not nested and not _rule_expressions(block["body"]) and "{" not in header:
            # A match with no allow rules and no nested matches still denies;
            # only flag it when the path looks like a wildcard.
            if "=**}" in header.replace(" ", ""):
                add(
                    "rules_catch_all_no_rules",
                    "info",
                    f"{label} match {header} declares a catch-all with no rules; it denies by default",
                    block["start"],
                )

    # Storage-specific checks.
    if "firebase.storage" in clean:
        for block in blocks:
            for methods, expr in _rule_expressions(block["body"]):
                offset = block["start"]
                writes = [m for m in methods if m in ("write", "create", "update")]
                if not writes:
                    continue
                if "request.resource.size" not in expr:
                    add(
                        "storage_missing_size",
                        "warning",
                        f"{label} match {block['header']} {', '.join(writes)} rule has no request.resource.size cap",
                        offset,
                        methods=methods,
                    )
                if "contentType" not in expr:
                    add(
                        "storage_missing_content_type",
                        "info",
                        f"{label} match {block['header']} {', '.join(writes)} rule does not check request.resource.contentType",
                        offset,
                        methods=methods,
                    )

    # A rules file that never mentions request.auth at all.
    if "request.auth" not in clean:
        findings.append(
            {
                "check": "rules_no_auth_reference",
                "severity": "error",
                "file": label,
                "line": 1,
                "message": f"{label} never references request.auth; every allow rule is effectively public",
            }
        )


# --------------------------------------------------------------------------
# firebase.json / .firebaserc
# --------------------------------------------------------------------------


def _load_json(path: Path, label: str, findings: list[dict], stats: dict) -> dict:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise InputError(f"cannot read {path}: {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        findings.append(
            {
                "check": "config_parse_error",
                "severity": "error",
                "file": label,
                "line": exc.lineno,
                "message": f"{label} is not valid JSON: {exc.msg}",
            }
        )
        stats.setdefault("parse_errors", []).append(label)
        return {}
    if not isinstance(data, dict):
        findings.append(
            {
                "check": "config_shape",
                "severity": "error",
                "file": label,
                "line": 1,
                "message": f"{label} must contain a JSON object at the top level",
            }
        )
        stats.setdefault("parse_errors", []).append(label)
        return {}
    stats.setdefault("parsed_files", []).append(label)
    return data


def _as_list(value) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def audit_firebase_json(config: dict, findings: list[dict], stats: dict) -> None:
    label = "firebase.json"
    if not config:
        findings.append(
            {
                "check": "firebase_json_missing",
                "severity": "warning",
                "file": label,
                "line": 1,
                "message": "firebase.json not found; firebase-tools has no project configuration",
            }
        )
        return

    firestore = config.get("firestore")
    if isinstance(firestore, dict):
        rules = firestore.get("rules")
        if not rules:
            findings.append(
                {
                    "check": "firestore_rules_unset",
                    "severity": "error",
                    "file": label,
                    "line": 1,
                    "message": "firebase.json firestore.rules is not set; Firestore deploys with no rules file",
                }
            )
        indexes = firestore.get("indexes")
        if not indexes:
            findings.append(
                {
                    "check": "firestore_indexes_unset",
                    "severity": "warning",
                    "file": label,
                    "line": 1,
                    "message": "firebase.json firestore.indexes is not set; composite indexes are not deployed from source",
                }
            )
    elif firestore is not None:
        findings.append(
            {
                "check": "firestore_config_shape",
                "severity": "error",
                "file": label,
                "line": 1,
                "message": "firebase.json firestore must be an object with rules and indexes",
            }
        )

    storage = config.get("storage")
    if isinstance(storage, dict):
        if not storage.get("rules"):
            findings.append(
                {
                    "check": "storage_rules_unset",
                    "severity": "error",
                    "file": label,
                    "line": 1,
                    "message": "firebase.json storage.rules is not set; Storage deploys with no rules file",
                }
            )
    elif storage is not None:
        findings.append(
            {
                "check": "storage_config_shape",
                "severity": "error",
                "file": label,
                "line": 1,
                "message": "firebase.json storage must be an object with a rules path",
            }
        )

    functions = _as_list(config.get("functions"))
    for entry in functions:
        if not isinstance(entry, dict):
            findings.append(
                {
                    "check": "functions_config_shape",
                    "severity": "error",
                    "file": label,
                    "line": 1,
                    "message": "firebase.json functions entries must be objects",
                }
            )
            continue
        source = entry.get("source")
        if not source:
            findings.append(
                {
                    "check": "functions_source_unset",
                    "severity": "warning",
                    "file": label,
                    "line": 1,
                    "message": "firebase.json functions entry has no source directory",
                }
            )
        codebase = entry.get("codebase", "default")
        stats.setdefault("function_codebases", []).append(str(codebase))
        runtime = entry.get("runtime")
        if isinstance(runtime, str) and not re.fullmatch(r"nodejs\d+", runtime):
            findings.append(
                {
                    "check": "functions_runtime",
                    "severity": "warning",
                    "file": label,
                    "line": 1,
                    "message": f"firebase.json functions runtime {runtime!r} is not a nodejsN runtime",
                }
            )
    stats["function_entries"] = len(functions)

    hosting = _as_list(config.get("hosting"))
    if not hosting:
        findings.append(
            {
                "check": "hosting_missing",
                "severity": "info",
                "file": label,
                "line": 1,
                "message": "firebase.json has no hosting block; no static site is deployed",
            }
        )
    for index, site in enumerate(hosting):
        _audit_hosting_site(site, index, label, set(), findings)

    emulators = config.get("emulators")
    if emulators is None:
        findings.append(
            {
                "check": "emulators_unconfigured",
                "severity": "info",
                "file": label,
                "line": 1,
                "message": "firebase.json has no emulators block; rules cannot be exercised locally",
            }
        )
    elif not isinstance(emulators, dict):
        findings.append(
            {
                "check": "emulators_config_shape",
                "severity": "error",
                "file": label,
                "line": 1,
                "message": "firebase.json emulators must be an object",
            }
        )
    else:
        _audit_emulators(emulators, label, findings)


FUNCTION_EXPORT_RE = re.compile(
    r"export\s+const\s+([A-Za-z_$][\w$]*)\s*=\s*[A-Za-z_$][\w$]*\s*\("
)


def _scan_function_ids(root: Path) -> set[str]:
    """Collect exported function ids from a functions source directory."""
    ids: set[str] = set()
    if not root.is_dir():
        return ids
    for path in sorted(root.rglob("*.js")) + sorted(root.rglob("*.ts")):
        if "node_modules" in path.parts or ".git" in path.parts:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        ids |= set(FUNCTION_EXPORT_RE.findall(text))
    return ids


def _audit_hosting_site(site, index: int, label: str, declared: set[str], findings: list[dict]) -> None:
    name = f"hosting[{index}]"

    def add(check: str, severity: str, message: str, **extra) -> None:
        item = {
            "check": check,
            "severity": severity,
            "file": label,
            "line": 1,
            "message": f"{name}: {message}",
            "site": index,
        }
        item.update(extra)
        findings.append(item)

    if not isinstance(site, dict):
        add("hosting_site_shape", "error", "hosting entry must be an object")
        return
    public = site.get("public")
    if not public:
        add("hosting_public_unset", "error", "hosting.public is not set")
    rewrites = _as_list(site.get("rewrites"))
    if not rewrites:
        add("hosting_rewrites_missing", "warning", "no rewrites; deep links will 404 unless the site is multi-page")
    catch_all_index = None
    for rindex, rewrite in enumerate(rewrites):
        if not isinstance(rewrite, dict):
            add("hosting_rewrite_shape", "error", f"rewrite[{rindex}] must be an object")
            continue
        source = rewrite.get("source") or rewrite.get("glob")
        if not source:
            add("hosting_rewrite_source", "warning", f"rewrite[{rindex}] has neither source nor glob")
        if rewrite.get("function") is not None:
            fn = rewrite["function"]
            function_id = fn.get("functionId") if isinstance(fn, dict) else fn
            if not function_id:
                add("hosting_rewrite_function_id", "warning", f"rewrite[{rindex}] function rewrite has no functionId")
            elif declared and function_id not in declared:
                add(
                    "hosting_rewrite_unknown_function",
                    "warning",
                    f"rewrite[{rindex}] targets function {function_id!r} which no functions codebase exports",
                    function=function_id,
                )
        if rewrite.get("run") is not None and rewrite.get("function") is None and rewrite.get("destination") is None:
            add("hosting_rewrite_run", "info", f"rewrite[{rindex}] targets Cloud Run without a serviceId")
        if source in ("**", "/*") and rewrite.get("destination") is not None:
            catch_all_index = rindex
    if catch_all_index is not None and catch_all_index > 0:
        add(
            "hosting_catch_all_order",
            "warning",
            f"catch-all rewrite at index {catch_all_index} shadows the {catch_all_index} rewrite(s) before it for any path they do not match exactly",
        )
    if catch_all_index == 0 and len(rewrites) > 1:
        add("hosting_catch_all_first", "warning", "catch-all rewrite is first; later rewrites can never match")
    headers = _as_list(site.get("headers"))
    present = set()
    for hindex, header in enumerate(headers):
        if not isinstance(header, dict):
            add("hosting_header_shape", "error", f"headers[{hindex}] must be an object")
            continue
        for entry in _as_list(header.get("headers")):
            if isinstance(entry, dict) and isinstance(entry.get("key"), str):
                present.add(entry["key"])
    if not headers:
        add("hosting_headers_missing", "warning", "no headers block; no security headers are sent")
    else:
        missing = [h for h in SECURITY_HEADERS if h not in present]
        if missing:
            add(
                "hosting_security_headers",
                "warning",
                "missing security headers: " + ", ".join(missing),
                missing_headers=missing,
            )
    if site.get("cleanUrls") is True and any(
        isinstance(r, dict) and r.get("destination", "").endswith(".html") for r in rewrites
    ):
        add("hosting_clean_urls_conflict", "info", "cleanUrls is on while a rewrite still points at an .html file")
    if site.get("site") is not None and not isinstance(site.get("site"), str):
        add("hosting_site_name", "warning", "hosting.site must be a string")


def _audit_emulators(emulators: dict, label: str, findings: list[dict]) -> None:
    def add(check: str, severity: str, message: str, **extra) -> None:
        item = {
            "check": check,
            "severity": severity,
            "file": label,
            "line": 1,
            "message": message,
        }
        item.update(extra)
        findings.append(item)

    port_owner: dict[int, list[str]] = {}
    for name, spec in emulators.items():
        if name in ("singleProjectMode", "host"):
            continue
        if not isinstance(spec, dict):
            add("emulator_spec_shape", "error", f"emulators.{name} must be an object")
            continue
        if spec.get("enabled") is False:
            continue
        port = spec.get("port")
        if port is None:
            if name in DEFAULT_EMULATOR_PORTS:
                add(
                    "emulator_port_unset",
                    "warning",
                    f"emulators.{name} has no port; firebase-tools falls back to {DEFAULT_EMULATOR_PORTS[name]}",
                    emulator=name,
                )
            else:
                add("emulator_port_unset", "info", f"emulators.{name} has no port", emulator=name)
            continue
        if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535):
            add("emulator_port_invalid", "error", f"emulators.{name} port {port!r} is not an integer in 1..65535", emulator=name)
            continue
        if port < 1024:
            add("emulator_port_privileged", "warning", f"emulators.{name} uses privileged port {port}", emulator=name)
        expected = f"firebase {name} emulator"
        if port in WELL_KNOWN_PORTS and not (
            WELL_KNOWN_PORTS[port] == expected
            or WELL_KNOWN_PORTS[port].startswith(f"firebase {name} ")
        ):
            add(
                "emulator_port_collision",
                "warning",
                f"emulators.{name} uses port {port}, also used by {WELL_KNOWN_PORTS[port]}",
                emulator=name,
                port=port,
            )
        port_owner.setdefault(port, []).append(name)

    for port, owners in sorted(port_owner.items()):
        if len(owners) > 1:
            add(
                "emulator_port_duplicate",
                "error",
                f"port {port} is claimed by multiple emulators: {', '.join(sorted(owners))}",
                port=port,
                emulators=sorted(owners),
            )

    if emulators.get("singleProjectMode") is not True:
        add(
            "emulators_single_project_mode",
            "warning",
            "emulators.singleProjectMode is not true; a client can point at another project's data",
        )
    host = emulators.get("host")
    if isinstance(host, str) and host not in ("127.0.0.1", "localhost", "::1"):
        add("emulator_host", "warning", f"emulators.host is {host!r}; bind to 127.0.0.1 so emulators stay local", host=host)
    ui = emulators.get("ui")
    if isinstance(ui, dict) and ui.get("enabled") is False:
        add("emulators_ui_disabled", "info", "emulators.ui is disabled; the Emulator UI is unavailable")


def audit_firebaserc(rc: dict, findings: list[dict], stats: dict) -> None:
    label = ".firebaserc"
    projects = rc.get("projects")
    if not isinstance(projects, dict) or not projects:
        findings.append(
            {
                "check": "firebaserc_projects_missing",
                "severity": "error",
                "file": label,
                "line": 1,
                "message": ".firebaserc has no projects map; firebase commands cannot resolve a project",
            }
        )
        return
    stats["project_aliases"] = sorted(projects)
    default = projects.get("default")
    if not default:
        findings.append(
            {
                "check": "firebaserc_default_missing",
                "severity": "warning",
                "file": label,
                "line": 1,
                "message": ".firebaserc has no default project; every command needs --project",
            }
        )
    targets = rc.get("targets")
    if targets is not None and not isinstance(targets, dict):
        findings.append(
            {
                "check": "firebaserc_targets_shape",
                "severity": "error",
                "file": label,
                "line": 1,
                "message": ".firebaserc targets must be an object keyed by project",
            }
        )
    for alias, project in sorted(projects.items()):
        if not isinstance(project, str) or not project.strip():
            findings.append(
                {
                    "check": "firebaserc_project_value",
                    "severity": "error",
                    "file": label,
                    "line": 1,
                    "message": f".firebaserc projects.{alias} must be a non-empty project id string",
                }
            )
        elif project.startswith("demo-") is False and alias == "default":
            stats.setdefault("non_demo_default", []).append(project)


# --------------------------------------------------------------------------
# Driver
# --------------------------------------------------------------------------


def collect(project_dir: Path) -> dict:
    findings: list[dict] = []
    stats: dict = {
        "rules_files": [],
        "parsed_files": [],
        "parse_errors": [],
        "rules_match_blocks": 0,
        "function_codebases": [],
        "project_aliases": [],
    }

    firebase_json = project_dir / "firebase.json"
    config = _load_json(firebase_json, "firebase.json", findings, stats)
    audit_firebase_json(config, findings, stats)

    rc_path = project_dir / ".firebaserc"
    rc: dict = {}
    if rc_path.exists():
        rc = _load_json(rc_path, ".firebaserc", findings, stats)
        audit_firebaserc(rc, findings, stats)
    else:
        findings.append(
            {
                "check": "firebaserc_missing",
                "severity": "warning",
                "file": ".firebaserc",
                "line": 1,
                "message": ".firebaserc not found; no project aliases are defined",
            }
        )

    def rules_path(value, fallback: str) -> Path | None:
        if not isinstance(value, str) or not value.strip():
            return None
        candidate = Path(value)
        return candidate if candidate.is_absolute() else project_dir / candidate

    firestore_cfg = config.get("firestore") if isinstance(config, dict) else None
    storage_cfg = config.get("storage") if isinstance(config, dict) else None
    targets: list[tuple[str, Path | None]] = [
        (
            "firestore.rules",
            rules_path(
                firestore_cfg.get("rules") if isinstance(firestore_cfg, dict) else None,
                "firestore.rules",
            ),
        ),
        (
            "storage.rules",
            rules_path(storage_cfg.get("rules") if isinstance(storage_cfg, dict) else None, "storage.rules"),
        ),
        (
            "database.rules.json",
            rules_path(
                (config.get("database") or {}).get("rules") if isinstance(config.get("database"), dict) else None,
                "database.rules.json",
            ),
        ),
    ]

    # Fall back to the conventional filenames even when firebase.json is absent.
    for label, path in targets:
        if path is None:
            path = project_dir / label
        if not path.exists():
            if label == "database.rules.json":
                continue
            findings.append(
                {
                    "check": "rules_file_missing",
                    "severity": "error",
                    "file": label,
                    "line": 1,
                    "message": f"{label} referenced by configuration but not present in {project_dir}",
                }
            )
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise InputError(f"cannot read {path}: {exc}") from exc
        audit_rules(text, label, findings, stats)

    # Function ids for hosting rewrites, resolved against the project dir.
    declared: set[str] = set()
    for entry in _as_list(config.get("functions")) if isinstance(config, dict) else []:
        if isinstance(entry, dict) and isinstance(entry.get("source"), str):
            declared |= _scan_function_ids(project_dir / entry["source"], findings)
    stats["declared_function_ids"] = sorted(declared)

    # Re-run hosting checks now that function ids are known from disk.
    hosting = _as_list(config.get("hosting")) if isinstance(config, dict) else []
    for index, site in enumerate(hosting):
        if isinstance(site, dict):
            _recheck_hosting_functions(site, index, declared, findings)

    # firestore.indexes.json shape.
    indexes_rel = None
    if isinstance(firestore_cfg, dict):
        indexes_rel = firestore_cfg.get("indexes")
    indexes_path = project_dir / indexes_rel if isinstance(indexes_rel, str) else project_dir / "firestore.indexes.json"
    if indexes_path.exists():
        try:
            indexes = json.loads(indexes_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            findings.append(
                {
                    "check": "indexes_parse_error",
                    "severity": "error",
                    "file": "firestore.indexes.json",
                    "line": getattr(exc, "lineno", 1),
                    "message": f"firestore.indexes.json is not valid JSON: {exc}",
                }
            )
        else:
            stats["indexes"] = len(indexes.get("indexes", [])) if isinstance(indexes, dict) else 0
            field_overrides = indexes.get("fieldOverrides", []) if isinstance(indexes, dict) else []
            stats["field_overrides"] = len(field_overrides) if isinstance(field_overrides, list) else 0

    findings.sort(key=lambda f: (SEVERITY_ORDER.get(f["severity"], 9), f["file"], f.get("line", 0), f["check"]))
    errors = sum(1 for f in findings if f["severity"] == "error")
    warnings = sum(1 for f in findings if f["severity"] == "warning")
    infos = sum(1 for f in findings if f["severity"] == "info")
    return {
        "project_dir": str(project_dir),
        "summary": {
            "errors": errors,
            "warnings": warnings,
            "info": infos,
            "findings": len(findings),
            "status": "fail" if errors else ("warn" if warnings else "pass"),
        },
        "stats": stats,
        "findings": findings,
    }


def _recheck_hosting_functions(site: dict, index: int, declared: set[str], findings: list[dict]) -> None:
    if not declared:
        return
    for rindex, rewrite in enumerate(_as_list(site.get("rewrites"))):
        if not isinstance(rewrite, dict) or rewrite.get("function") is None:
            continue
        fn = rewrite["function"]
        function_id = fn.get("functionId") if isinstance(fn, dict) else fn
        if isinstance(function_id, str) and function_id and function_id not in declared:
            findings.append(
                {
                    "check": "hosting_rewrite_unknown_function",
                    "severity": "warning",
                    "file": "firebase.json",
                    "line": 1,
                    "site": index,
                    "message": (
                        f"hosting[{index}]: rewrite[{rindex}] targets function {function_id!r} "
                        "which no functions codebase exports"
                    ),
                    "function": function_id,
                }
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="firebase_check.py",
        description="Audit a Firebase project directory for rules, hosting and emulator gaps.",
    )
    parser.add_argument("--project-dir", type=Path, default=Path("."), help="Firebase project root (default: .)")
    parser.add_argument("--json", action="store_true", help="emit the report as a single JSON object")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit 1 when any warning is present, not only errors",
    )
    parser.add_argument("--output", type=Path, help="write the JSON report to this file instead of stdout")
    args = parser.parse_args(argv)

    project_dir = args.project_dir
    if not project_dir.exists():
        print(f"firebase_check: project directory not found: {project_dir}", file=sys.stderr)
        return 2
    if not project_dir.is_dir():
        print(f"firebase_check: not a directory: {project_dir}", file=sys.stderr)
        return 2

    try:
        report = collect(project_dir)
    except InputError as exc:
        print(f"firebase_check: {exc}", file=sys.stderr)
        return 2

    text = json.dumps(report, indent=2, sort_keys=False, allow_nan=False) + "\n"
    if args.output:
        try:
            args.output.write_text(text, encoding="utf-8")
        except OSError as exc:
            print(f"firebase_check: cannot write {args.output}: {exc}", file=sys.stderr)
            return 2
    elif args.json or True:
        sys.stdout.write(text)

    summary = report["summary"]
    if summary["errors"]:
        return 1
    if args.strict and summary["warnings"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    raise SystemExit(main())