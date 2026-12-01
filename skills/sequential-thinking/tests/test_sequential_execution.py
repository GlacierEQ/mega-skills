import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("sequential_skill", ROOT / "skill.py")
SKILL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SKILL)


def thoughts():
    return [{"thought": "Check the current task.", "thoughtNumber": 1,
             "totalThoughts": 2, "nextThoughtNeeded": True},
            {"thought": "Apply the decision and preserve the outcome.", "thoughtNumber": 2,
             "totalThoughts": 2, "nextThoughtNeeded": False}]


def responses(items):
    return "\n".join(json.dumps({"thoughtNumber": t["thoughtNumber"], "result": json.dumps({
        "thoughtNumber": t["thoughtNumber"], "totalThoughts": t["totalThoughts"],
        "nextThoughtNeeded": t["nextThoughtNeeded"], "thoughtHistoryLength": i,
    })}) for i, t in enumerate(items, 1))


class SequentialExecutionTests(unittest.TestCase):
    def test_actual_result_is_required_for_success(self):
        seen = []
        def runner(payload, timeout):
            seen.append(json.loads(payload))
            return responses(json.loads(payload))
        result = SKILL.execute(thoughts(), runner=runner)
        self.assertEqual(seen, [thoughts()])
        self.assertTrue(result["capability_executed"])
        self.assertEqual([r["thoughtHistoryLength"] for r in result["results"]], [1, 2])

    def test_invalid_input_never_starts_server(self):
        def forbidden(*_):
            self.fail("server must not run for invalid input")
        for payload in ([], {}, [{"thought": "incomplete"}]):
            with self.assertRaises(ValueError):
                SKILL.execute(payload, runner=forbidden)

    def test_empty_or_partial_output_is_not_execution(self):
        for output in ("", responses(thoughts()[:1])):
            with self.assertRaises(RuntimeError):
                SKILL.execute(thoughts(), runner=lambda *_: output)

    def test_mcp_error_or_wrong_history_is_not_success(self):
        for output in (json.dumps({"thoughtNumber": 1, "result": '{"error":"tool failed"}'}),
                       responses(thoughts()[1:] + thoughts()[:1])):
            with self.assertRaises(RuntimeError):
                SKILL.execute(thoughts(), runner=lambda *_: output)

    def test_process_failure_and_timeout_propagate(self):
        for error in (RuntimeError("server failed"), subprocess.TimeoutExpired("mcp", 1)):
            def failed(*_):
                raise error
            with self.assertRaises(type(error)):
                SKILL.execute(thoughts(), runner=failed)

    def test_all_entrypoints_execute_by_default_and_preserve_error_status(self):
        for path in ("skill.py", "scripts/run.py", "scripts/this_skill.py"):
            completed = subprocess.run([sys.executable, str(ROOT / path)], input="[]",
                                       capture_output=True, text=True, timeout=5)
            self.assertEqual(completed.returncode, 1)
            result = json.loads(completed.stdout)
            self.assertFalse(result["execution_attempted"])
            self.assertEqual(result["status"], "execution_failed")
            described = subprocess.run([sys.executable, str(ROOT / path), "--describe"],
                                      capture_output=True, text=True, timeout=5)
            self.assertEqual(described.returncode, 0)
            self.assertFalse(json.loads(described.stdout)["capability_executed"])


if __name__ == "__main__":
    unittest.main()
