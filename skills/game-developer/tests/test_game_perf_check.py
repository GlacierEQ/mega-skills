"""Behavioural tests for game_perf_check.py (subprocess, JSON assertions)."""
import json
import os
import subprocess
import sys

import pytest

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "scripts", "game_perf_check.py")


def run(project, *extra):
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(project), "--json", *extra],
        capture_output=True, text=True,
    )


BAD_CS = """\
using UnityEngine;

public class PlayerController : MonoBehaviour
{
    private void Update()
    {
        var rb = GetComponent<Rigidbody>();
        var other = FindObjectOfType<Enemy>();
        var label = "hp: " + health;
        var arr = new float[8];
        var list = items.Where(x => x.active).ToList();
        transform.position += Vector3.forward * Time.deltaTime * speed;
        Object.Instantiate(bulletPrefab);
    }

    private void FixedUpdate()
    {
        transform.position += Vector3.forward * Time.fixedDeltaTime * speed;
    }
}
"""

GOOD_CS = """\
using UnityEngine;

public class PlayerController : MonoBehaviour
{
    private Rigidbody _rb;
    private readonly float _maxStep = 0.1f;

    private void Awake()
    {
        _rb = GetComponent<Rigidbody>();
    }

    private void Update()
    {
        float dt = Mathf.Clamp(Time.deltaTime, 0f, _maxStep);
        transform.position += Vector3.forward * dt * _speed;
        _label.text = _label.text; // cached component
    }

    private void FixedUpdate()
    {
        _rb.MovePosition(_rb.position + Vector3.forward * Time.fixedDeltaTime * _speed);
    }
}
"""


def write_project(tmp_path, files):
    for name, content in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return tmp_path


def rules(report):
    return {f["rule"] for f in report["findings"]}


def test_help_exits_zero():
    p = subprocess.run([sys.executable, str(SCRIPT), "--help"],
                       capture_output=True, text=True)
    assert p.returncode == 0
    assert "usage" in p.stdout.lower()
    assert "project" in p.stdout


def test_bad_project_reports_findings(tmp_path):
    proj = write_project(tmp_path, {"Assets/Scripts/PlayerController.cs": BAD_CS})
    p = run(proj)
    assert p.returncode == 1
    report = json.loads(p.stdout)
    assert report["clean"] is False
    assert report["finding_count"] > 0
    found = rules(report)
    assert "getcomponent_in_update" in found
    assert "find_in_update" in found
    assert "per_frame_allocation" in found
    assert "uncapped_deltatime" in found
    assert "spawn_without_pooling" in found
    assert "physics_timestep_mismatch" in found
    # every finding carries the required keys
    for f in report["findings"]:
        assert {"rule", "path", "line", "detail"} <= set(f)


def test_clean_project_has_no_findings(tmp_path):
    proj = write_project(tmp_path, {"Assets/Scripts/PlayerController.cs": GOOD_CS})
    p = run(proj)
    assert p.returncode == 0
    report = json.loads(p.stdout)
    assert report["finding_count"] == 0
    assert report["clean"] is True
    assert report["files_scanned"] == 1


def test_pooling_flag_suppresses_spawn_finding(tmp_path):
    proj = write_project(tmp_path, {"Assets/Scripts/Spawner.cs": BAD_CS})
    off = json.loads(run(proj).stdout)
    on = json.loads(run(proj, "--pooling").stdout)
    assert "spawn_without_pooling" in rules(off)
    assert "spawn_without_pooling" not in rules(on)


def test_negative_missing_directory():
    p = run("/definitely/not/a/real/project/xyz")
    assert p.returncode == 2
    payload = json.loads(p.stdout)
    assert payload["error"] == "not_a_directory"


def test_missing_path_argument_errors():
    p = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True)
    assert p.returncode != 0
    assert "usage" in (p.stdout + p.stderr).lower()


def test_generic_js_project_scanned(tmp_path):
    js = """\
class Enemy {
  update() {
    const body = this.physics.body; // plain property, no GetComponent
  }
}
"""
    proj = write_project(tmp_path, {"src/enemy.js": js})
    report = json.loads(run(proj).stdout)
    assert report["files_scanned"] == 1
    assert report["finding_count"] == 0