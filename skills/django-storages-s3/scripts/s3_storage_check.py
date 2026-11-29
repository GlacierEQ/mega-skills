#!/usr/bin/env python3
"""Audit Django settings for django-storages / S3 misconfiguration.

The target is a settings module or a directory of settings modules. Files are
parsed with :mod:`ast` -- Django is never imported and project code is never
executed -- and each module is checked for:

* ``STORAGES`` / ``DEFAULT_FILE_STORAGE`` wiring (Django 4.2+ dict, required
  ``default`` and ``staticfiles`` keys, real django-storages backend classes)
* media/static ``location`` prefixes colliding (collectstatic vs. uploads)
* a missing ``AWS_QUERYSTRING_AUTH`` / ``querystring_auth`` decision
* ``public-read`` object ACLs on buckets that must stay private
* a missing ``CacheControl`` object parameter
* ``MEDIA_URL`` and ``STATIC_URL`` resolving to the same URL

Output is deterministic: findings are sorted by file, line and code, and no
timestamps, environment values or absolute paths are embedded.
"""
from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2

#: Backend classes shipped by django-storages that are valid in ``STORAGES``.
KNOWN_S3_BACKENDS = frozenset(
    {
        "storages.backends.s3boto3.S3Boto3Storage",
        "storages.backends.s3boto3.S3StaticStorage",
        "storages.backends.s3.S3Storage",
        "storages.backends.s3.S3StaticStorage",
    }
)

#: Object ACLs that make every uploaded object world-readable.
PUBLIC_ACLS = frozenset({"public-read", "public-read-write"})

SEVERITY_RANK = {"error": 0, "warning": 1, "info": 2}

EPISODE = """examples:
  s3_storage_check.py settings/prod.py --json
  s3_storage_check.py settings/ --json
  s3_storage_check.py settings/prod.py --json --strict
"""


class _Missing:
    """Sentinel for a setting that is not defined at all."""

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "<missing>"


MISSING = _Missing()


class _Ref:
    """Marker for a value that cannot be resolved without executing code."""

    __slots__ = ("name",)

    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<ref:{self.name}>"


def _text(value: object) -> str:
    """Render a statically resolved value as text for comparisons/messages."""
    if isinstance(value, _Ref):
        return f"<{value.name}>"
    if isinstance(value, str):
        return value
    if value is None:
        return "None"
    if isinstance(value, bool):
        return "True" if value else "False"
    return str(value)


def resolve(node: ast.AST, env: dict[str, object], depth: int = 0) -> object:
    """Best-effort static evaluation of a settings expression.

    Handles literals, names bound earlier in the module, f-strings, string
    concatenation, dict/list literals, ``os.environ`` lookups and
    ``os.environ.get(key, default)`` calls. Anything else becomes a ``_Ref``
    so downstream checks can still compare it textually.
    """
    if depth > 16:
        return _Ref("recursion")
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in env:
            return env[node.id]
        return _Ref(node.id)
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant):
                parts.append(str(value.value))
            elif isinstance(value, ast.FormattedValue):
                parts.append(_text(resolve(value.value, env, depth + 1)))
            else:
                parts.append(_text(resolve(value, env, depth + 1)))
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = resolve(node.left, env, depth + 1)
        right = resolve(node.right, env, depth + 1)
        if isinstance(left, str) and isinstance(right, str):
            return left + right
        return _Ref("concat")
    if isinstance(node, ast.Dict):
        mapping: dict[str, object] = {}
        for key, value in zip(node.keys, node.values):
            if key is None:  # ``**other`` unpacking
                continue
            mapping[_text(resolve(key, env, depth + 1))] = resolve(value, env, depth + 1)
        return mapping
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return [resolve(element, env, depth + 1) for element in node.elts]
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "get" and len(node.args) == 2:
            return resolve(node.args[1], env, depth + 1)
        return _Ref("call")
    if isinstance(node, ast.Subscript):
        return _Ref(_text(resolve(node.slice, env, depth + 1)))
    if isinstance(node, ast.IfExp):
        return resolve(node.body, env, depth + 1)
    if isinstance(node, ast.BoolOp):
        for value in node.values:
            resolved = resolve(value, env, depth + 1)
            if resolved is not None and resolved is not False:
                return resolved
        return _Ref("boolop")
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return not resolve(node.operand, env, depth + 1)
    return _Ref("expr")


def _collect(
    statements: list[ast.stmt],
    env: dict[str, object],
    nodes: dict[str, ast.AST],
) -> None:
    """Bind top-level (and conditionally executed) assignments into ``env``."""
    for statement in statements:
        if isinstance(statement, ast.Assign):
            for target in statement.targets:
                if isinstance(target, ast.Name):
                    env[target.id] = resolve(statement.value, env)
                    nodes.setdefault(target.id, statement.value)
        elif isinstance(statement, ast.AnnAssign):
            if isinstance(statement.target, ast.Name) and statement.value is not None:
                env[statement.target.id] = resolve(statement.value, env)
                nodes.setdefault(statement.target.id, statement.value)
        elif isinstance(statement, (ast.If, ast.For, ast.AsyncFor, ast.While)):
            _collect(statement.body, env, nodes)
            _collect(getattr(statement, "orelse", []) or [], env, nodes)
        elif isinstance(statement, (ast.With, ast.AsyncWith)):
            _collect(statement.body, env, nodes)
        elif isinstance(statement, ast.Try):
            _collect(statement.body, env, nodes)
            for handler in statement.handlers:
                _collect(handler.body, env, nodes)
            _collect(statement.orelse, env, nodes)
            _collect(statement.finalbody, env, nodes)


def _normalise_url(value: object) -> str | None:
    """Normalise a URL-ish setting so ``/media`` and ``/media/`` compare equal."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    return text if text.endswith("/") else text + "/"


def _has_cache_control(parameters: object) -> bool:
    if not isinstance(parameters, dict):
        return False
    return any(str(key).lower() == "cachecontrol" for key in parameters)


def audit_source(source: str, display: str) -> tuple[dict[str, object], list[dict[str, object]]]:
    """Audit one settings module. Returns ``(facts, findings)``."""
    tree = ast.parse(source, filename=display)
    env: dict[str, object] = {}
    nodes: dict[str, ast.AST] = {}
    _collect(tree.body, env, nodes)

    findings: list[dict[str, object]] = []

    def add(code: str, severity: str, node: ast.AST | None, message: str) -> None:
        findings.append(
            {
                "code": code,
                "severity": severity,
                "file": display,
                "line": getattr(node, "lineno", 0) or 0,
                "message": message,
            }
        )

    def node_of(name: str) -> ast.AST | None:
        return nodes.get(name)

    storages = env.get("STORAGES", MISSING)
    legacy_default = env.get("DEFAULT_FILE_STORAGE", MISSING)
    legacy_static = env.get("STATICFILES_STORAGE", MISSING)

    if storages is MISSING and legacy_default is MISSING and legacy_static is MISSING:
        add(
            "storage_not_configured",
            "warning",
            tree,
            "Neither STORAGES nor DEFAULT_FILE_STORAGE/STATICFILES_STORAGE is defined; "
            "Django falls back to local FileSystemStorage.",
        )

    if legacy_default is not MISSING and storages is not MISSING:
        add(
            "legacy_and_storages_conflict",
            "warning",
            node_of("DEFAULT_FILE_STORAGE"),
            "DEFAULT_FILE_STORAGE is set alongside STORAGES; Django 5.1+ removed the "
            "legacy setting, so it is silently ignored while STORAGES wins.",
        )
    elif legacy_default is not MISSING or legacy_static is not MISSING:
        add(
            "legacy_storage_ignored",
            "warning",
            node_of("DEFAULT_FILE_STORAGE") or node_of("STATICFILES_STORAGE"),
            "DEFAULT_FILE_STORAGE/STATICFILES_STORAGE were removed in Django 5.1 and are "
            "ignored on 5.1/5.2/6.0; define the STORAGES dict instead.",
        )

    s3_used = False
    locations: dict[str, str | None] = {}
    acl_sites: list[tuple[str, object]] = []
    auth_sites: list[tuple[str, object]] = []
    domain_sites: list[tuple[str, object]] = []
    parameter_sites: list[tuple[str, object]] = []

    if env.get("AWS_DEFAULT_ACL", MISSING) is not MISSING:
        acl_sites.append(("AWS_DEFAULT_ACL", env["AWS_DEFAULT_ACL"]))
    if env.get("AWS_QUERYSTRING_AUTH", MISSING) is not MISSING:
        auth_sites.append(("AWS_QUERYSTRING_AUTH", env["AWS_QUERYSTRING_AUTH"]))
    if env.get("AWS_S3_CUSTOM_DOMAIN", MISSING) is not MISSING:
        domain_sites.append(("AWS_S3_CUSTOM_DOMAIN", env["AWS_S3_CUSTOM_DOMAIN"]))
    if env.get("AWS_S3_OBJECT_PARAMETERS", MISSING) is not MISSING:
        parameter_sites.append(("AWS_S3_OBJECT_PARAMETERS", env["AWS_S3_OBJECT_PARAMETERS"]))

    if storages is MISSING:
        storages_map: dict[str, object] = {}
    elif not isinstance(storages, dict):
        add(
            "storages_not_mapping",
            "error",
            node_of("STORAGES"),
            "STORAGES must be a dict of backend name -> {BACKEND, OPTIONS}; "
            f"found {_text(storages)}.",
        )
        storages_map = {}
    else:
        storages_map = storages

    if storages_map:
        for required in ("default", "staticfiles"):
            if required not in storages_map:
                add(
                    "storages_missing_key",
                    "error",
                    node_of("STORAGES"),
                    f"STORAGES has no {required!r} entry; Django uses the dict verbatim, "
                    f"so {required} storage lookups raise InvalidStorageError.",
                )
        for name in ("default", "staticfiles"):
            entry = storages_map.get(name, MISSING)
            if entry is MISSING:
                continue
            if not isinstance(entry, dict):
                add(
                    "storages_entry_not_mapping",
                    "error",
                    node_of("STORAGES"),
                    f"STORAGES[{name!r}] must be a mapping with BACKEND and OPTIONS; "
                    f"found {_text(entry)}.",
                )
                continue
            backend = entry.get("BACKEND", MISSING)
            label = f"STORAGES[{name!r}]"
            if backend is MISSING or backend is None:
                add(
                    "storage_backend_missing",
                    "error",
                    node_of("STORAGES"),
                    f"{label} has no BACKEND; Django cannot build the storage class.",
                )
            elif isinstance(backend, str):
                lowered = backend.lower()
                if "s3" in lowered:
                    s3_used = True
                    if backend not in KNOWN_S3_BACKENDS:
                        add(
                            "invalid_s3_backend_class",
                            "error",
                            node_of("STORAGES"),
                            f"{label} names {backend!r}, which django-storages does not "
                            "ship; use storages.backends.s3boto3.S3Boto3Storage for media "
                            "or S3StaticStorage for staticfiles.",
                        )
            options = entry.get("OPTIONS", MISSING)
            opts: dict[str, object] = options if isinstance(options, dict) else {}
            if options is not MISSING and not isinstance(options, dict):
                add(
                    "storages_options_not_mapping",
                    "error",
                    node_of("STORAGES"),
                    f"{label}['OPTIONS'] must be a mapping; found {_text(options)}.",
                )
            location = opts.get("location", MISSING)
            locations[name] = location if isinstance(location, str) else None
            if "default_acl" in opts:
                acl_sites.append((f"{label}.default_acl", opts["default_acl"]))
            elif "acl" in opts:
                acl_sites.append((f"{label}.acl", opts["acl"]))
            if "querystring_auth" in opts:
                auth_sites.append((f"{label}.querystring_auth", opts["querystring_auth"]))
            if "custom_domain" in opts:
                domain_sites.append((f"{label}.custom_domain", opts["custom_domain"]))
            if "object_parameters" in opts:
                parameter_sites.append((f"{label}.object_parameters", opts["object_parameters"]))

    if storages_map:
        for name in ("default", "staticfiles"):
            if locations.get(name) is None:
                add(
                    "storage_location_missing",
                    "warning",
                    node_of("STORAGES"),
                    f"STORAGES[{name!r}] has no OPTIONS['location']; media and static "
                    "objects share the bucket root and collectstatic can overwrite uploads.",
                )
        media_location = _normalise_url(locations.get("default"))
        static_location = _normalise_url(locations.get("staticfiles"))
        if media_location and static_location and media_location == static_location:
            add(
                "media_static_location_collision",
                "error",
                node_of("STORAGES"),
                f"STORAGES 'default' and 'staticfiles' share location {media_location!r}; "
                "collectstatic and user uploads collide in the same prefix.",
            )

    for site, value in acl_sites:
        if isinstance(value, str) and value.lower() in PUBLIC_ACLS:
            add(
                "public_read_acl",
                "error",
                node_of("AWS_DEFAULT_ACL") if site == "AWS_DEFAULT_ACL" else node_of("STORAGES"),
                f"{site} is {value!r}; buckets created after April 2023 reject object ACLs "
                "(AccessControlListNotSupported) and public access belongs in a bucket policy.",
            )

    if not auth_sites:
        add(
            "querystring_auth_missing",
            "warning",
            node_of("STORAGES") or tree,
            "Neither AWS_QUERYSTRING_AUTH nor a per-backend querystring_auth option is set; "
            "private media URLs will be unsigned and return 403.",
        )

    for site, value in auth_sites:
        if value is True:
            domains = [text for _, text in domain_sites if isinstance(text, str) and text]
            if domains:
                add(
                    "querystring_auth_custom_domain_conflict",
                    "error",
                    node_of("AWS_QUERYSTRING_AUTH") if site == "AWS_QUERYSTRING_AUTH" else node_of("STORAGES"),
                    f"{site} is True while a custom_domain is configured "
                    f"({', '.join(sorted(domains))}); presigning breaks and .url() returns "
                    "unsigned CDN links.",
                )

    if s3_used and not any(_has_cache_control(value) for _, value in parameter_sites):
        add(
            "cache_control_missing",
            "warning",
            node_of("AWS_S3_OBJECT_PARAMETERS") or node_of("STORAGES"),
            "No CacheControl object parameter is configured (AWS_S3_OBJECT_PARAMETERS or "
            "OPTIONS['object_parameters']); S3 objects are served with no cache headers.",
        )

    media_url = _normalise_url(env.get("MEDIA_URL", MISSING))
    static_url = _normalise_url(env.get("STATIC_URL", MISSING))
    if media_url and static_url and media_url == static_url:
        add(
            "media_static_url_collision",
            "error",
            node_of("STATIC_URL") or node_of("MEDIA_URL"),
            f"MEDIA_URL and STATIC_URL both resolve to {media_url!r}; uploaded media and "
            "collected static assets are served from one namespace.",
        )

    facts = {
        "storages_configured": storages is not MISSING,
        "storages_keys": sorted(storages_map) if isinstance(storages_map, dict) else [],
        "s3_backend_used": s3_used,
        "media_url": env.get("MEDIA_URL", MISSING) is not MISSING,
        "static_url": env.get("STATIC_URL", MISSING) is not MISSING,
        "assignments": len(nodes),
    }
    return facts, findings


def iter_settings_files(target: Path) -> list[Path]:
    """Return the settings modules to audit, in a stable order."""
    if target.is_dir():
        return [
            path
            for path in sorted(target.rglob("*.py"))
            if "__pycache__" not in path.parts
            and "migrations" not in path.parts
            and not path.name.startswith(".")
        ]
    return [target]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="s3_storage_check.py",
        description="Audit Django settings for django-storages/S3 misconfiguration.",
        epilog=EPISODE,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "target",
        type=Path,
        help="settings module (settings.py) or a directory of settings modules",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit a single JSON object on stdout instead of text",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit nonzero when any error-severity finding is reported",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    target: Path = args.target

    if not target.exists():
        payload = {
            "ok": False,
            "target": str(target),
            "error": f"target does not exist: {target}",
            "files": [],
            "findings": [],
            "summary": {"error": 0, "warning": 0, "info": 0, "total": 0},
        }
        _emit(payload, as_json=args.json)
        return EXIT_FAILURE

    if target.is_file() and target.suffix != ".py":
        payload = {
            "ok": False,
            "target": str(target),
            "error": f"not a Python settings module: {target}",
            "files": [],
            "findings": [],
            "summary": {"error": 0, "warning": 0, "info": 0, "total": 0},
        }
        _emit(payload, as_json=args.json)
        return EXIT_FAILURE

    files = iter_settings_files(target)
    if not files:
        payload = {
            "ok": False,
            "target": str(target),
            "error": f"no Python settings modules found under {target}",
            "files": [],
            "findings": [],
            "summary": {"error": 0, "warning": 0, "info": 0, "total": 0},
        }
        _emit(payload, as_json=args.json)
        return EXIT_FAILURE

    display_root = target if target.is_dir() else target.parent
    all_findings: list[dict[str, object]] = []
    file_rows: list[dict[str, object]] = []
    failure: str | None = None

    for path in files:
        try:
            display = path.relative_to(display_root).as_posix()
        except ValueError:  # pragma: no cover - defensive
            display = path.name
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            failure = f"cannot read {display}: {exc}"
            break
        try:
            facts, findings = audit_source(source, display)
        except SyntaxError as exc:
            message = f"syntax error in {display}: line {exc.lineno}: {exc.msg}"
            if target.is_dir():
                all_findings.append(
                    {
                        "code": "syntax_error",
                        "severity": "error",
                        "file": display,
                        "line": exc.lineno or 0,
                        "message": message,
                    }
                )
                file_rows.append({"path": display, "assignments": 0, "findings": 1})
                continue
            failure = message
            break
        all_findings.extend(findings)
        file_rows.append({"path": display, "assignments": facts["assignments"], "findings": len(findings)})

    if failure is not None:
        payload = {
            "ok": False,
            "target": str(target),
            "error": failure,
            "files": file_rows,
            "findings": all_findings,
            "summary": _summarise(all_findings),
        }
        _emit(payload, as_json=args.json)
        return EXIT_FAILURE

    all_findings.sort(key=lambda item: (str(item["file"]), int(item["line"]), str(item["code"])))
    summary = _summarise(all_findings)
    payload = {
        "ok": True,
        "target": target.as_posix() if target.is_dir() else target.name,
        "files": file_rows,
        "findings": all_findings,
        "summary": summary,
    }
    _emit(payload, as_json=args.json)

    if args.strict and summary["error"]:
        return EXIT_FAILURE
    return EXIT_OK


def _summarise(findings: list[dict[str, object]]) -> dict[str, int]:
    summary = {"error": 0, "warning": 0, "info": 0, "total": len(findings)}
    for finding in findings:
        severity = str(finding.get("severity", "info"))
        if severity in summary:
            summary[severity] += 1
    return summary


def _emit(payload: dict[str, object], as_json: bool) -> None:
    if as_json:
        sys.stdout.write(json.dumps(payload, sort_keys=True) + "\n")
        return
    if not payload.get("ok"):
        sys.stdout.write(f"error: {payload.get('error')}\n")
        return
    summary = payload["summary"]
    assert isinstance(summary, dict)
    sys.stdout.write(
        f"{payload['target']}: {summary['total']} finding(s) "
        f"({summary['error']} error, {summary['warning']} warning, {summary['info']} info)\n"
    )
    for finding in payload["findings"]:  # type: ignore[union-attr]
        assert isinstance(finding, dict)
        sys.stdout.write(
            f"  [{finding['severity']}] {finding['file']}:{finding['line']} "
            f"{finding['code']}: {finding['message']}\n"
        )


if __name__ == "__main__":
    sys.exit(main())