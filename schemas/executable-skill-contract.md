# Executable Skill Contract (estate-wide)

Every activated skill MUST ship a real entrypoint that does domain work and a
behavioural test suite that executes it. Prose-only skills are not activated.

## Required layout

```
skills/<name>/
  SKILL.md                  # frontmatter name == directory slug
  scripts/<tool>.py         # real work, stdlib-only where possible
  tests/test_<tool>.py      # behavioural: runs the script, asserts output
```

## Script rules

1. `argparse` CLI. `--help` MUST exit 0 and print usage.
2. `--json` MUST emit a single parseable object on stdout.
3. Exit 0 on success; nonzero on a real failure. Never exit 0 while claiming
   work that did not happen.
4. No network calls. No writes outside the paths the caller passes.
5. stdlib only. If a third-party import is unavoidable, the script MUST fail
   with a clear message naming the missing package, never a traceback.
6. Deterministic: same input, same output, no timestamps or randomness in
   the emitted payload.
7. Never print `capability_executed: false`, `adapter_ready`, or
   `execution_unavailable`. Those strings mark a stub and hollow_check fails
   the package.

## Test rules

1. `subprocess.run([sys.executable, str(SCRIPT), ...])` — never import the
   script and call internals.
2. Assert on parsed output, not on exit code alone.
3. At least one negative case: bad input MUST produce a nonzero exit or an
   explicit finding.
4. No `assertTrue(p.exists())` style presence checks.
5. Suite MUST pass with `python3 -m pytest tests/ -q` from the skill dir.

## Strength gate

`python3 scripts/strength_score.py` scores E/T/D/B/R/U out of 12. Minimum 6.
A skill with a real script and passing tests scores 9-11. Anything below 6 is
removed from `skills.includeSkills` until fixed.

## Definition of done

- `python3 scripts/hollow_check.py skills` reports 0 missing scripts,
  0 presence-only tests, 0 false capability claims.
- `python3 scripts/strength_score.py` exits 0 with zero skills below min.
- The skill's own suite passes in its new location.