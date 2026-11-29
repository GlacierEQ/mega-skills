"""Behavioural tests for pipeline_check.py via its documented CLI."""
import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "pipeline_check.py"


def run(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=60)


def test_help_exits_zero():
    p = run("--help")
    assert p.returncode == 0
    assert "usage:" in p.stdout


def test_clean_pipeline_has_no_findings(tmp_path):
    p = run(str(tmp_path), "--json")
    assert p.returncode == 0
    payload = json.loads(p.stdout)
    assert payload["finding_count"] == 0
    assert payload["findings"] == []


def test_unpinned_requirement_and_unseeded_split(tmp_path):
    (tmp_path / "requirements.txt").write_text("numpy\n", encoding="utf-8")
    (tmp_path / "train.py").write_text(
        "from sklearn.model_selection import train_test_split\n"
        "train_test_split(X, y)\n", encoding="utf-8")
    p = run(str(tmp_path), "--json")
    payload = json.loads(p.stdout)
    checks = {f["check"] for f in payload["findings"]}
    assert "unpinned_dependency" in checks
    assert "unseeded_split" in checks


def test_nonexistent_root_fails_closed(tmp_path):
    p = run(str(tmp_path / "missing"), "--json")
    assert p.returncode != 0
    assert "no such directory" in (p.stdout + p.stderr).lower()
