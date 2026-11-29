"""Behavioural tests for the skillopt-sleep consolidation admission gate.

Every test runs the documented CLI in a subprocess and asserts on the parsed
JSON decision, never on file presence.
"""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "consolidate_gate.py"

CORPUS_TEXT = (
    "# Project memory\n"
    "- prefers async/await\n"
    "- answers in boxed{}\n"
)
CORPUS_SHA = hashlib.sha256(CORPUS_TEXT.encode("utf-8")).hexdigest()


def run_gate(edit_obj, corpus_text=CORPUS_TEXT, extra=None, raw_edit=None):
    """Write the edit + corpus to a tmp dir, run the CLI, return (proc, json)."""
    import tempfile

    tmp = Path(tempfile.mkdtemp())
    edit_path = tmp / "edit.json"
    corpus_path = tmp / "corpus.md"
    corpus_path.write_text(corpus_text, encoding="utf-8")
    if raw_edit is not None:
        edit_path.write_text(raw_edit, encoding="utf-8")
    else:
        edit_path.write_text(json.dumps(edit_obj), encoding="utf-8")

    args = [sys.executable, str(SCRIPT), "--edit", str(edit_path), "--corpus", str(corpus_path), "--json"]
    if extra:
        args = [sys.executable, str(SCRIPT)] + extra
    proc = subprocess.run(args, capture_output=True, text=True, timeout=60)
    payload = json.loads(proc.stdout) if proc.stdout.strip() else None
    return proc, payload


def admitted_edit():
    return {
        "target": "SKILL.md",
        "find": "old guidance",
        "replace": "new guidance",
        "evidence_sha256": CORPUS_SHA,
        "heldout_pass": True,
        "adopted": True,
    }


def test_admitted_when_all_gates_hold():
    proc, data = run_gate(admitted_edit())
    assert proc.returncode == 0
    assert data["admitted"] is True
    assert data["status"] == "admitted"
    assert data["reasons"] == []
    assert data["checks"] == {
        "evidence_matches": True,
        "heldout_passed": True,
        "adoption_recorded": True,
    }
    assert data["target"] == "SKILL.md"


def test_rejected_on_bad_evidence_hash():
    edit = admitted_edit()
    edit["evidence_sha256"] = "0" * 64
    proc, data = run_gate(edit)
    assert proc.returncode == 0
    assert data["admitted"] is False
    assert data["status"] == "rejected"
    assert data["checks"]["evidence_matches"] is False
    assert any("evidence_sha256" in r for r in data["reasons"])
    assert data["checks"]["heldout_passed"] is True


def test_rejected_when_heldout_gate_failed():
    edit = admitted_edit()
    edit["heldout_pass"] = False
    proc, data = run_gate(edit)
    assert proc.returncode == 0
    assert data["admitted"] is False
    assert data["checks"]["heldout_passed"] is False
    assert any("held-out" in r for r in data["reasons"])


def test_rejected_when_adoption_not_recorded():
    edit = admitted_edit()
    edit["adopted"] = False
    proc, data = run_gate(edit)
    assert proc.returncode == 0
    assert data["admitted"] is False
    assert data["checks"]["adoption_recorded"] is False
    assert any("adoption" in r for r in data["reasons"])


def test_rejected_on_malformed_edit_payload():
    proc, data = run_gate(None, raw_edit="{not json at all")
    assert proc.returncode == 2
    assert data is None
    assert "not valid JSON" in proc.stderr


def test_rejected_when_required_field_missing():
    edit = admitted_edit()
    del edit["evidence_sha256"]
    proc, data = run_gate(edit)
    assert proc.returncode == 0
    assert data["admitted"] is False
    assert data["missing_fields"] == ["evidence_sha256"]
    assert data["checks"]["evidence_matches"] is False


def test_negative_missing_edit_file_fails_nonzero():
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--edit", "/nonexistent/edit.json",
         "--corpus-digest", CORPUS_SHA, "--json"],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 2
    assert "not found" in proc.stderr


def test_help_exits_zero():
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--help"], capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0
    assert "usage" in proc.stdout.lower()


def test_corpus_digest_flag_path_admits():
    edit = admitted_edit()
    import tempfile

    tmp = Path(tempfile.mkdtemp())
    edit_path = tmp / "edit.json"
    edit_path.write_text(json.dumps(edit), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--edit", str(edit_path),
         "--corpus-digest", CORPUS_SHA, "--json"],
        capture_output=True, text=True, timeout=60,
    )
    data = json.loads(proc.stdout)
    assert proc.returncode == 0
    assert data["admitted"] is True