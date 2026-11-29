import os
import subprocess
import sys

import pytest

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "scripts", "perf_scan.py")
FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
SLOW = os.path.join(FIXTURES, "slow.swift")
FAST = os.path.join(FIXTURES, "fast.swift")


def run(*args):
    return subprocess.run(
        [sys.executable, SCRIPT, *args],
        capture_output=True, text=True,
    )


def scan_json(path):
    proc = run(path, "--json")
    assert proc.returncode == 0, proc.stderr
    return proc, __import__("json").loads(proc.stdout)


def test_help_exits_zero():
    proc = run("--help")
    assert proc.returncode == 0
    assert "usage" in proc.stdout.lower()


def test_slow_fixture_reports_every_rule():
    _, payload = scan_json(SLOW)
    assert payload["files_scanned"] == 1
    rules = {f["rule"] for f in payload["findings"]}
    assert rules == {
        "retain_cycle",
        "string_interp_loop",
        "eager_heavy_property",
        "image_decode_main",
        "quadratic_insert",
    }
    for finding in payload["findings"]:
        assert finding["file"] == "slow.swift"
        assert isinstance(finding["line"], int) and finding["line"] > 0
        assert finding["fix"]


def test_fast_fixture_is_clean():
    proc, payload = scan_json(FAST)
    assert proc.returncode == 0
    assert payload["findings"] == []
    assert payload["counts"] == {
        "retain_cycle": 0,
        "string_interp_loop": 0,
        "eager_heavy_property": 0,
        "image_decode_main": 0,
        "quadratic_insert": 0,
    }


def test_directory_scan_is_deterministic():
    first = run(FIXTURES, "--json")
    second = run(FIXTURES, "--json")
    assert first.returncode == 0
    assert first.stdout == second.stdout
    payload = __import__("json").loads(first.stdout)
    assert payload["files_scanned"] == 2


def test_missing_path_is_a_real_failure():
    proc = run("/nonexistent/does-not-exist.swift", "--json")
    assert proc.returncode != 0
    assert "no such path" in proc.stderr


def test_weak_self_closure_is_not_a_cycle():
    proc, payload = scan_json(FAST)
    assert proc.returncode == 0
    assert all(f["rule"] != "retain_cycle" for f in payload["findings"])


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))