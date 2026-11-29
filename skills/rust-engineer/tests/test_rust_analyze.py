"""Behavioural tests for rust_analyze.py via its documented CLI."""
import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "rust_analyze.py"


def run(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=60)


def test_help_exits_zero():
    p = run("--help")
    assert p.returncode == 0
    assert "usage:" in p.stdout


def test_unwrap_is_reported(tmp_path):
    src = tmp_path / "main.rs"
    src.write_text("fn main() { let x: Option<i32> = None; let _y = x.unwrap(); }\n", encoding="utf-8")
    p = run(str(tmp_path), "--json")
    payload = json.loads(p.stdout)
    assert payload["files_scanned"] == 1
    assert "unwrap_expect" in {f["rule"] for f in payload["findings"]}
    assert all({"rule", "file", "line", "severity", "message", "fix"} <= set(f) for f in payload["findings"])


def test_clean_source_has_no_findings(tmp_path):
    (tmp_path / "main.rs").write_text("fn main() { let _x = 1; }\n", encoding="utf-8")
    payload = json.loads(run(str(tmp_path), "--json").stdout)
    assert payload["findings"] == []


def test_empty_directory_reports_scan_error(tmp_path):
    payload = json.loads(run(str(tmp_path), "--json").stdout)
    assert payload["errors"]
    assert "no .rs files found" in payload["errors"][0]["error"]
