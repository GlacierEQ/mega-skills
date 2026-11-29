"""Behavioural tests for vue_analyze.py via its documented CLI."""
import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "vue_analyze.py"


def run(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=60)


def test_help_exits_zero():
    p = run("--help")
    assert p.returncode == 0
    assert "usage:" in p.stdout


def test_unkeyed_v_for_is_reported(tmp_path):
    (tmp_path / "List.vue").write_text(
        "<template><div v-for=\"i in items\">{{ i }}</div></template>\n", encoding="utf-8")
    p = run(str(tmp_path), "--json")
    payload = json.loads(p.stdout)
    assert payload["total_findings"] >= 1
    assert "missing_key" in {f["rule"] for r in payload["files"] for f in r["findings"]}


def test_keyed_v_for_is_clean(tmp_path):
    (tmp_path / "List.vue").write_text(
        "<template><div v-for=\"i in items\" :key=\"i\">{{ i }}</div></template>\n", encoding="utf-8")
    payload = json.loads(run(str(tmp_path), "--json").stdout)
    assert payload["total_findings"] == 0


def test_no_vue_files_fails_closed(tmp_path):
    p = run(str(tmp_path), "--json")
    assert p.returncode != 0
    assert "no .vue files found" in (p.stdout + p.stderr).lower()
