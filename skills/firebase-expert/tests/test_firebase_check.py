"""Behavioural tests for firebase_check.py via its documented CLI."""
import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "firebase_check.py"


def run(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=60)


def test_help_exits_zero():
    p = run("--help")
    assert p.returncode == 0
    assert "usage:" in p.stdout


def test_empty_project_reports_missing_rules(tmp_path):
    p = run("--project-dir", str(tmp_path), "--json")
    assert p.returncode == 1  # fail-closed: error-severity findings present
    payload = json.loads(p.stdout)
    checks = {f["check"] for f in payload["findings"]}
    assert "rules_file_missing" in checks
    assert payload["summary"]["errors"] >= 1


def test_rules_without_auth_are_flagged(tmp_path):
    (tmp_path / "firestore.rules").write_text(
        "rules_version = '2';\nservice cloud.firestore {\n"
        "  match /databases/{database}/documents {\n"
        "    match /{document=**} { allow read, write: if true; }\n"
        "  }\n}\n", encoding="utf-8")
    p = run("--project-dir", str(tmp_path), "--json")
    payload = json.loads(p.stdout)
    assert "rules_no_auth_reference" in {f["check"] for f in payload["findings"]}


def test_nonexistent_project_fails_closed(tmp_path):
    p = run("--project-dir", str(tmp_path / "missing"), "--json")
    assert p.returncode != 0
    assert "not found" in (p.stdout + p.stderr).lower()
