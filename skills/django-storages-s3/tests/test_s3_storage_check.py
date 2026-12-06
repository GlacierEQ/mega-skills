"""Behavioral tests for skills/django-storages-s3/scripts/s3_storage_check.py.

Every test invokes the documented CLI through subprocess and asserts on the
parsed JSON payload -- never on a presence check or the exit code alone.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "s3_storage_check.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures"

GOOD = FIXTURES / "good_settings.py"
BAD = FIXTURES / "bad_settings.py"
NEGATIVE = FIXTURES / "negative_settings.py"


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=120,
    )


def run_json(*args: str) -> tuple[subprocess.CompletedProcess[str], dict]:
    result = run_cli(*args, "--json")
    payload = json.loads(result.stdout)
    return result, payload


def codes(payload: dict) -> list[str]:
    return [str(item["code"]) for item in payload["findings"]]


def test_help_exits_zero_and_documents_usage():
    result = run_cli("--help")
    assert result.returncode == 0
    assert "usage:" in result.stdout
    assert "target" in result.stdout


def test_good_settings_reports_no_findings():
    result, payload = run_cli_or_skip(GOOD)
    assert result.returncode == 0
    assert payload["ok"] is True
    assert payload["findings"] == []
    assert payload["summary"] == {"error": 0, "warning": 0, "info": 0, "total": 0}


def test_good_settings_uses_both_backends():
    _, payload = run_json(str(GOOD))
    assert payload["ok"] is True
    # No finding claims the good fixture is misconfigured.
    assert "storages_missing_key" not in codes(payload)


def test_bad_settings_reports_every_expected_finding():
    result, payload = run_json(str(BAD))
    assert result.returncode == 0, "findings are reported, not an exit failure"
    assert payload["ok"] is True
    found = codes(payload)
    for expected in (
        "legacy_and_storages_conflict",
        "public_read_acl",
        "querystring_auth_custom_domain_conflict",
        "media_static_location_collision",
        "media_static_url_collision",
        "invalid_s3_backend_class",
        "cache_control_missing",
    ):
        assert expected in found, f"missing finding {expected}: {found}"
    assert payload["summary"]["error"] >= 1
    assert payload["summary"]["total"] == len(payload["findings"])


def test_bad_settings_strict_exits_nonzero():
    result, payload = run_json(str(BAD), "--strict")
    assert result.returncode != 0
    assert payload["summary"]["error"] >= 1


def test_bad_settings_findings_carry_file_and_line():
    _, payload = run_json(str(BAD))
    for finding in payload["findings"]:
        assert finding["file"] == "bad_settings.py"
        assert isinstance(finding["line"], int) and finding["line"] > 0
        assert finding["message"]
        assert finding["severity"] in {"error", "warning", "info"}


def test_negative_settings_is_not_claimed_healthy():
    result, payload = run_json(str(NEGATIVE))
    assert result.returncode == 0
    assert payload["ok"] is True
    assert codes(payload) == ["querystring_auth_missing"]


def test_missing_target_fails_with_parseable_json():
    result = run_cli(str(FIXTURES / "does_not_exist.py"), "--json")
    assert result.returncode != 0
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert "does not exist" in payload["error"]
    assert payload["findings"] == []


def test_non_python_target_fails_cleanly():
    stray = FIXTURES / "notes.txt"
    result = run_cli(str(stray), "--json")
    assert result.returncode != 0
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert "not a Python settings module" in payload["error"]


def test_syntax_error_is_reported_not_raised(tmp_path):
    broken_source = (FIXTURES / "broken_settings.py.txt").read_text(encoding="utf-8")
    broken = tmp_path / "broken_settings.py"
    broken.write_text(broken_source, encoding="utf-8")
    result = run_cli(str(broken), "--json")
    assert result.returncode != 0
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert "syntax error" in payload["error"]


def test_directory_target_audits_each_module():
    result, payload = run_json(str(FIXTURES))
    assert result.returncode == 0
    assert payload["ok"] is True
    audited = {row["path"] for row in payload["files"]}
    assert {"good_settings.py", "bad_settings.py", "negative_settings.py"} <= audited
    assert "notes.txt" not in audited


def test_output_is_deterministic():
    first = run_cli(str(FIXTURES), "--json").stdout
    second = run_cli(str(FIXTURES), "--json").stdout
    assert first == second


def run_cli_or_skip(target: Path):
    result, payload = run_json(str(target))
    return result, payload