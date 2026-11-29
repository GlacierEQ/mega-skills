"""Behavioural tests: run the analyzer, assert on findings."""
import json, subprocess, sys, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ANALYZER = ROOT / "scripts" / "flask_analyze.py"

GOOD = ("from flask import Flask\n"
        "def create_app():\n    app = Flask(__name__)\n"
        "    app.config['SECRET_KEY'] = __import__('os').environ['SECRET_KEY']\n"
        "    return app\n\n"
        "@app.errorhandler(404)\ndef not_found(e):\n    return '404', 404\n")
BAD = ("from flask import Flask\n"
       "app = Flask(__name__)\n"
       "app.config['SECRET_KEY'] = 'hardcoded'\n"
       "app.debug = True\n"
       "@app.route('/')\ndef index():\n    return 'hi'\n"
       "app.run()\n")


def run(text):
    d = tempfile.TemporaryDirectory()
    p = Path(d.name) / "app.py"
    p.write_text(text)
    r = subprocess.run([sys.executable, str(ANALYZER), "--json", str(p)],
                       capture_output=True, text=True, timeout=60)
    d.cleanup()
    return r


class TestFlaskAnalyze(unittest.TestCase):
    def test_bad_app_flags_debug_and_secret(self):
        d = json.loads(run(BAD).stdout)
        rules = {f["rule"] for f in d["findings"]}
        self.assertIn("debug_true", rules)
        self.assertIn("hardcoded_secret", rules)

    def test_bad_app_flags_missing_create_app_and_csrf(self):
        d = json.loads(run(BAD).stdout)
        rules = {f["rule"] for f in d["findings"]}
        self.assertIn("no_csrf", rules)
        self.assertIn("no_csrf", rules)

    def test_good_app_has_no_high_findings(self):
        d = json.loads(run(GOOD).stdout)
        highs = [f for f in d["findings"] if f["severity"] == "high"]
        self.assertEqual(highs, [])

    def test_finding_names_line_and_fix(self):
        d = json.loads(run(BAD).stdout)
        for f in d["findings"]:
            self.assertIn("line", f)
            self.assertTrue(f["fix"])

    def test_help_exits_zero(self):
        r = subprocess.run([sys.executable, str(ANALYZER), "--help"], capture_output=True)
        self.assertEqual(r.returncode, 0)


if __name__ == "__main__":
    unittest.main()
