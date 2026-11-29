"""Behavioural tests for nuxt_analyze.py via its documented CLI."""
import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "nuxt_analyze.py"


def run(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=60)


def test_help_exits_zero():
    p = run("--help")
    assert p.returncode == 0
    assert "usage:" in p.stdout


def test_missing_config_is_reported(tmp_path):
    p = run("--root", str(tmp_path), "--json")
    assert p.returncode == 0
    payload = json.loads(p.stdout)
    assert payload["ok"] is False
    assert "config_missing" in {f["check"] for f in payload["findings"]}


def test_config_present_clears_config_missing(tmp_path):
    (tmp_path / "nuxt.config.ts").write_text(
        "export default defineNuxtConfig({ ssr: true, nitro: { preset: 'node-server' } })\n",
        encoding="utf-8")
    p = run("--root", str(tmp_path), "--json")
    payload = json.loads(p.stdout)
    assert "config_missing" not in {f["check"] for f in payload["findings"]}


def test_fail_on_error_exits_nonzero(tmp_path):
    p = run("--root", str(tmp_path), "--json", "--fail-on", "error")
    assert p.returncode != 0
