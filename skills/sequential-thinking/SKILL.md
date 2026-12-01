---
name: sequential-thinking
description: "Execute the actual Sequential Thinking MCP skill every turn; support iterative, independent problem solving and intelligent action."
---

# Sequential Thinking & Chunked Power

## Activation

Use the actual Sequential Thinking MCP on every turn, including routine replies, corrections, and resumptions. Pull relevant context first, apply the results to the user's objective, execute authorized work, and write meaningful continuity back. The complexity of a turn changes the depth of analysis, not the activation requirement.

## Execute

Use the existing configured `sequentialthinking` MCP tool or the package's executable entry point, which opens one MCP stdio session and checks each returned result:

```sh
python3 skill.py --input steps.json --json
```

The JSON input is a nonempty array of objects with `thought` (use a concise task-level reasoning summary, not private reasoning traces or sensitive data), `thoughtNumber`, `totalThoughts`, and `nextThoughtNeeded`. Revision and branching arguments may be included. `scripts/run.py` and `scripts/this_skill.py` delegate to the same implementation. The executor must provide an installed Sequential Thinking MCP server binary/package or a trusted, explicitly configured `SEQUENTIAL_THINKING_MCP_COMMAND` argv array. The default path does not install software.

Execution, discovery, and verification are distinct. A successful tool response demonstrates invocation, not correctness of the underlying analysis. A failed invocation must be reported as such and routed to recovery; do not invent a success receipt or abandon independent authorized work.

## Reasoning and action

Explore credible alternatives, challenge assumptions, test contradictions, revise conclusions, preserve the user's objective, and choose the strongest coherent authorized action. Do not constrain the investigation to a favored hypothesis or the smallest deliverable merely for convenience. Preserve the original APEX decomposition, logic mapping, execution, and verification principles; verification strengthens action and does not substitute for it.

Use source-backed facts, protect sensitive data, respect applicable permissions, and verify actual effects. Capture meaningful findings and the next executable continuation every turn.

## Verify the entry points

```sh
python3 -m unittest discover -s tests -v
```

These tests exercise the MCP protocol through an isolated fixture; they do not establish a live host invocation. Validate the actual installed provider separately.
