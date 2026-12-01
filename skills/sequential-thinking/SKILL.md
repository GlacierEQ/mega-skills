---
name: "sequential-thinking"
description: "Invoke the actual Sequential Thinking MCP tool on EVERY TURN for Casey, including brief replies, follow-ups, and routine work. Pull context, use the real capability, take intelligent authorized action, and write meaningful continuity every turn."
---

# Sequential Thinking

Use on EVERY TURN for Casey, including brief replies, follow-ups, and routine
work. Pull current context and invoke the actual `sequentialthinking` MCP tool
before dependent task decisions and actions. Ordinary internal reasoning,
discovery, and prose descriptions do not satisfy this requirement. Complete
every turn with intelligent authorized mission action and context writeback.

Casey explicitly rejected “for substantive work.” Complexity determines how
deeply to use the capability, not whether to invoke it. A temporary invocation
failure is a concrete recovery task; it does not revoke the standing requirement
or stop independent authorized work.

## Use the actual MCP entrypoint

Resolve this skill's directory and run `skill.py --execute` (execution is also
the default). All compatibility entrypoints forward to this implementation.
Use `--describe` only for explicit discovery. The entrypoint validates input,
executes the bundled `st_call.py`, and checks the real MCP response history.
The wrapper reads a JSON array of thought objects from stdin and feeds them
through one actual MCP server process. The entrypoint returns that server's
results. Thought history stays in the process across the supplied steps.

```sh
python3 /path/to/sequential-thinking/skill.py --execute <<'JSON'
[{"thought":"Recover the current objective and source state.","thoughtNumber":1,"totalThoughts":2,"nextThoughtNeeded":true},
 {"thought":"Apply the decision, inspect the result, and save meaningful continuity.","thoughtNumber":2,"totalThoughts":2,"nextThoughtNeeded":false}]
JSON
```

Use task-level decision summaries. Report the outcome and useful rationale to
Casey without treating a tool receipt as independent proof of an external
effect. Inspect the actual execution result; a saved file or a discovery adapter
alone does not establish tool invocation.

Required fields are `thought` (string), `thoughtNumber`, `totalThoughts`, and
`nextThoughtNeeded` (boolean). Optional fields include `isRevision`,
`revisesThought`, `branchFromThought`, and `branchId`.

`st_call.py` is preserved byte-for-byte from GlacierEQ/connector-estate commit `e258d185063664b971f5d4c7b8bbba5c076d0d33`, path `skills/sequential-thinking/st_call.py` (SHA-256 `75ed386ccb38396a6d95daedb48308062354fae75fd17a08c3173de3fe38f839`). This replaces the prior three discovery-only adapters; no adapter success is counted as execution.

The existing server command is
`npx -y @modelcontextprotocol/server-sequential-thinking` over stdio.
The first run downloads the package. This is the actual implementation added
on 2026-10-02; its executable is retained. Casey's 2026-12-01 direct corrections
restore the every-turn trigger and context read/action/write foundation.

## Context and mission continuity

Read current original instructions, corrections, relevant prior work, and the
owning source state every turn. Use them to perform the authorized task. Write
meaningful resulting context to the existing appropriate record every turn and
read back the result. Preserve enough substance to continue intelligently; do
not wait for a separate remember request or a material-change threshold.
