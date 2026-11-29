#!/usr/bin/env python3
"""Static Flask app analyzer: detect patterns and anti-patterns without running the app."""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

RULES = [
    ("missing_create_app", "high", "No create_app factory found; use application factory pattern."),
    ("debug_true", "high", "debug=True in production code; set via env var."),
    ("app_run_prod", "medium", "app.run() outside __main__ guard; gate behind if __name__ == '__main__'."),
    ("no_csrf", "medium", "Flask-WTF not imported; add CSRFProtect."),
    ("no_login_manager", "low", "Flask-Login not imported; add LoginManager."),
    ("no_sqlalchemy", "low", "Flask-SQLAlchemy not imported; add SQLAlchemy."),
    ("hardcoded_secret", "high", "Hardcoded SECRET_KEY; load from env."),
    ("missing_error_handler", "medium", "No @app.errorhandler found; add 404/500 handlers."),
]


def scan_file(path: Path, text: str) -> list[dict]:
    findings = []
    lines = text.splitlines()
    has_create_app = any(re.search(r"def\s+create_app", l) for l in lines)
    has_csrf = any(re.search(r"CSRFProtect|FlaskWTF|csrf", l, re.I) for l in lines)
    has_login = any(re.search(r"LoginManager|flask_login", l, re.I) for l in lines)
    has_sqla = any(re.search(r"SQLAlchemy|flask_sqlalchemy", l, re.I) for l in lines)
    has_error = any(re.search(r"@.*errorhandler", l) for l in lines)

    for i, line in enumerate(lines, 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if re.search(r"debug\s*=\s*True", line):
            findings.append({"file": str(path), "line": i, "rule": "debug_true",
                             "severity": "high", "fix": "Set debug from env: app.debug = os.getenv('FLASK_DEBUG', '0') == '1'"})
        if re.search(r"SECRET_KEY[^=]*=\s*['\"]", line):
            findings.append({"file": str(path), "line": i, "rule": "hardcoded_secret",
                             "severity": "high", "fix": "Load from env: app.config['SECRET_KEY'] = os.environ['SECRET_KEY']"})
        if re.search(r"app\.run\(", line) and "__main__" not in "".join(lines[max(0, i-3):i]):
            findings.append({"file": str(path), "line": i, "rule": "app_run_prod",
                             "severity": "medium", "fix": "Guard with: if __name__ == '__main__': app.run()"})

    if not has_create_app and len(lines) > 20:
        findings.append({"file": str(path), "line": 1, "rule": "missing_create_app",
                         "severity": "high", "fix": "Wrap app in def create_app(config=None): return app"})
    if not has_csrf:
        findings.append({"file": str(path), "line": 1, "rule": "no_csrf",
                         "severity": "medium", "fix": "Add CSRFProtect(app) or WTF_CSRF_ENABLED=True"})
    if not has_login:
        findings.append({"file": str(path), "line": 1, "rule": "no_login_manager",
                         "severity": "low", "fix": "Add LoginManager and init_app(app)"})
    if not has_sqla:
        findings.append({"file": str(path), "line": 1, "rule": "no_sqlalchemy",
                         "severity": "low", "fix": "Add SQLAlchemy(app) for DB models"})
    if not has_error:
        findings.append({"file": str(path), "line": 1, "rule": "missing_error_handler",
                         "severity": "medium", "fix": "Add @app.errorhandler(404) and @app.errorhandler(500)"})

    return findings


def main() -> int:
    ap = argparse.ArgumentParser(description="Static Flask application analyzer.")
    ap.add_argument("path", nargs="?", default=".")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    root = Path(a.path)
    files = [root] if root.is_file() else sorted(root.rglob("*.py"))
    all_findings = []
    for f in files:
        if not f.is_file():
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        all_findings += scan_file(f, text)

    if a.json:
        print(json.dumps({"findings": all_findings, "total": len(all_findings)}, indent=2))
    else:
        for f in all_findings:
            print(f"{f['file']}:{f['line']} [{f['severity']}] {f['rule']}: {f['fix']}")
        print(f"total: {len(all_findings)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())