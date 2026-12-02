---
name: sequential-thinking
description: "Execute the actual Sequential Thinking MCP tool every turn, including brief replies, follow-ups, and routine work. Pull context, use the real capability, advance intelligent authorized action, and write meaningful continuity every turn."
---

# Sequential Thinking

Read current context every turn. Invoke the actual Sequential Thinking MCP before dependent decisions and actions. Complexity changes the depth of reasoning, not the activation requirement. Explore alternatives, challenge assumptions, revise conclusions, and carry authorized work through implementation and verification. Write back meaningful context and read the result back every turn. Discovery or prose alone is not execution. Localize actual failures and continue independent authorized work.

## Execution

The normal entry point is `skill.py`; `scripts/run.py` and `scripts/this_skill.py` delegate to it. All three execute by default and accept `--execute`, `--json`, `--input FILE` and `--timeout SECONDS`. `--describe` explicitly returns a description, not an invocation. `st_call.py` preserves the earlier JSONL output interface while delegating to the same implementation.

```sh
python3 skill.py --execute <<'JSON'
[{"thought":"Recover the current objective and source state.","thoughtNumber":1,"totalThoughts":2,"nextThoughtNeeded":true},
 {"thought":"Apply the decision, inspect the result, and save meaningful continuity.","thoughtNumber":2,"totalThoughts":2,"nextThoughtNeeded":false}]
JSON
```

Supply task-level summaries, not private reasoning traces or sensitive data. Required fields: `thought`, `thoughtNumber`, `totalThoughts`, `nextThoughtNeeded`. Revision and branch fields are forwarded to the actual MCP tool; the server can adjust the total estimate. One invocation keeps all supplied steps in one process. The receipt verifies returned tool identity/version, actual response count and sequential history; it does not certify the underlying analysis or an external action. A returned `sequence_finished: false` records an incomplete requested reasoning sequence, not a live session that survives process exit. The caller preserves meaningful continuity outside the MCP process.

## Provider and provenance

Use the installed `@modelcontextprotocol/server-sequential-thinking@2.2.0` provider (Node.js >=24 according to its package metadata). An authorized supervisor may set `SEQUENTIAL_THINKING_MCP_COMMAND` to a JSON argv array for the installed or relocated provider. Otherwise the entry point resolves the installed server binary or uses `npx --no-install` with the exact package version. It does not implicitly install software. A missing provider, transport error, tool error, or mismatched response is reported explicitly and does not claim successful execution. Thought logging is disabled. The host supplies a trusted executable, not a command copied from imported evidence. Server self-identification alone is not executable provenance.

This consolidates GlacierEQ/mega-skills PRs #74 and #75. The original connector-estate wrapper is preserved at commit `e258d185063664b971f5d4c7b8bbba5c076d0d33`, `skills/sequential-thinking/st_call.py`, SHA-256 `75ed386ccb38396a6d95daedb48308062354fae75fd17a08c3173de3fe38f839`. Its active JSONL route now delegates to the shared session code instead of starting an unpinned, automatically installed server and discarding tool-error metadata.

## Verification

```sh
python3 -m unittest discover -s tests -v
```

The regression suite uses an isolated protocol fixture. Separately run the installed genuine provider through each entry point with a variable-length sequence, revision and branch. Retain provider and runtime versions, exact source identity and the observed results. No fixture run establishes hosted or account-wide activation.
