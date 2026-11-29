"""Behavioural tests: run loop_lint.py on loop fixtures and assert findings."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LINTER = ROOT / "scripts" / "loop_lint.py"

VALID = {
    "name": "Docs Freshness Loop",
    "trigger": "nightly schedule at 02:00",
    "actions": [
        "scan docs for stale pages",
        "update one page with the latest API reference",
    ],
    "verification": "run the docs build and confirm zero broken links",
    "stopping": {
        "max_iterations": 10,
        "terminal_states": ["done", "blocked", "no_progress"],
    },
    "guardrails": [
        "re-read the docs tree before each edit",
        "ask for approval before publishing to production",
    ],
    "handoff": "summarize remaining stale pages for the next run",
    "authority": ["edit docs files"],
}

UNBOUNDED = dict(VALID)
UNBOUNDED["stopping"] = {"terminal_states": ["done"]}

NO_VERIFICATION = dict(VALID)
del NO_VERIFICATION["verification"]

UNAUTH_GUARDRAIL = dict(VALID)
UNAUTH_GUARDRAIL["authority"] = ["deploy to production"]
UNAUTH_GUARDRAIL["guardrails"] = ["record the action in the log"]

STALE = dict(VALID)
STALE["actions"] = ["scan docs for stale pages", "update one page"]
STALE["guardrails"] = ["keep a changelog"]

UNCLEAR_STOP = dict(VALID)
UNCLEAR_STOP["stopping"] = "until happy"


def run(path, *extra):
    return subprocess.run(
        [sys.executable, str(LINTER), str(path), *extra],
        capture_output=True, text=True, timeout=60,
    )


def rules(payload):
    return {f["rule"] for f in payload["findings"]}


class LoopLintTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, obj):
        p = Path(self.tmp.name) / name
        p.write_text(json.dumps(obj), encoding="utf-8")
        return p

    def test_valid_loop_passes(self):
        proc = run(self.write("valid.json", VALID), "--json")
        self.assertEqual(proc.returncode, 0)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["verdict"], "pass")
        self.assertEqual(payload["findings"], [])
        self.assertEqual(payload["summary"]["total"], 0)
        self.assertTrue(all(v == "pass" for v in payload["rule_results"].values()))

    def test_unbounded_repetition_fails(self):
        proc = run(self.write("unbounded.json", UNBOUNDED), "--json")
        self.assertNotEqual(proc.returncode, 0)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["verdict"], "fail")
        self.assertIn("unbounded_repetition", rules(payload))
        self.assertEqual(payload["rule_results"]["unbounded_repetition"], "fail")

    def test_missing_verification_fails(self):
        proc = run(self.write("noverif.json", NO_VERIFICATION), "--json")
        self.assertNotEqual(proc.returncode, 0)
        payload = json.loads(proc.stdout)
        self.assertIn("missing_verification", rules(payload))
        self.assertEqual(payload["rule_results"]["missing_verification"], "fail")

    def test_authority_without_guardrail_fails(self):
        proc = run(self.write("auth.json", UNAUTH_GUARDRAIL), "--json")
        self.assertNotEqual(proc.returncode, 0)
        payload = json.loads(proc.stdout)
        self.assertIn("authority_without_guardrail", rules(payload))
        self.assertEqual(
            payload["rule_results"]["authority_without_guardrail"], "fail")

    def test_stale_state_risk_fails(self):
        proc = run(self.write("stale.json", STALE), "--json")
        self.assertNotEqual(proc.returncode, 0)
        payload = json.loads(proc.stdout)
        self.assertIn("stale_state_risk", rules(payload))
        self.assertEqual(payload["rule_results"]["stale_state_risk"], "fail")

    def test_unclear_stop_fails(self):
        proc = run(self.write("unclear.json", UNCLEAR_STOP), "--json")
        self.assertNotEqual(proc.returncode, 0)
        payload = json.loads(proc.stdout)
        self.assertIn("unclear_stop", rules(payload))
        self.assertEqual(payload["rule_results"]["unclear_stop"], "fail")

    def test_yaml_valid_loop_passes(self):
        yaml_text = (
            "trigger: nightly schedule\n"
            "actions:\n"
            "  - scan docs for stale pages\n"
            "  - update one page\n"
            "verification: run the docs build\n"
            "stopping:\n"
            "  max_iterations: 5\n"
            "  terminal_states: [done, blocked]\n"
            "guardrails:\n"
            "  - re-read the docs tree before each edit\n"
            "handoff: summarize remaining pages\n"
        )
        p = Path(self.tmp.name) / "yaml_loop.yaml"
        p.write_text(yaml_text, encoding="utf-8")
        proc = run(p, "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["verdict"], "pass")

    def test_negative_missing_file_errors(self):
        missing = Path(self.tmp.name) / "nope.json"
        proc = run(missing, "--json")
        self.assertNotEqual(proc.returncode, 0)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["verdict"], "error")
        self.assertTrue(payload["findings"])

    def test_negative_malformed_json_errors(self):
        p = Path(self.tmp.name) / "broken.json"
        p.write_text("{not json", encoding="utf-8")
        proc = run(p, "--json")
        self.assertNotEqual(proc.returncode, 0)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["verdict"], "error")

    def test_help_exits_zero(self):
        proc = subprocess.run(
            [sys.executable, str(LINTER), "--help"],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("usage", proc.stdout.lower())


if __name__ == "__main__":
    unittest.main()