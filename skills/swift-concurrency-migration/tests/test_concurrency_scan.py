"""Behavioural tests for concurrency_scan.py via its documented CLI."""
import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "concurrency_scan.py"


def run(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=60)


def test_help_exits_zero():
    p = run("--help")
    assert p.returncode == 0
    assert "usage:" in p.stdout


def test_empty_directory_is_clean(tmp_path):
    p = run(str(tmp_path), "--json")
    assert p.returncode == 0
    payload = json.loads(p.stdout)
    assert payload["status"] == "clean"
    assert payload["findings"] == []


def test_dispatch_main_async_in_async_func_is_reported(tmp_path):
    (tmp_path / "M.swift").write_text(
        "import Foundation\nfinal class M {\n"
        "    func go() async {\n"
        "        DispatchQueue.main.async { print(self) }\n"
        "    }\n}\n", encoding="utf-8")
    p = run(str(tmp_path), "--json")
    payload = json.loads(p.stdout)
    assert "dispatch-main-async" in {f["rule"] for f in payload["findings"]}
    assert all(f["fix"] for f in payload["findings"])


def test_fail_on_error_exits_nonzero(tmp_path):
    (tmp_path / "M.swift").write_text(
        "import Foundation\nfinal class M {\n"
        "    func go() async {\n"
        "        DispatchQueue.main.async { print(self) }\n"
        "    }\n}\n", encoding="utf-8")
    p = run(str(tmp_path), "--json", "--fail-on", "error")
    assert p.returncode != 0
