#!/usr/bin/env python3
"""Consolidation admission gate for the skillopt-sleep cycle.

Decides whether a proposed memory/skill edit may be consolidated into live
CLAUDE.md / SKILL.md. The edit is admitted only when all three hold:

  1. the edit's ``evidence_sha256`` matches the digest of the corpus the cycle
     actually consolidated (evidence provenance),
  2. the held-out validation gate passed (``heldout_pass`` is true), and
  3. the user adoption is recorded (``adopted`` is true).

Anything else -- a missing field, a non-boolean flag, a malformed payload or a
malformed corpus digest -- fails closed: the edit is rejected and the reasons
are reported. The script never writes to the corpus, the edit file or any live
memory/skill file; it only reads them and prints a decision.

Usage:
    consolidate_gate.py --edit edit.json --corpus corpus.jsonl [--json]
    consolidate_gate.py --edit edit.json --corpus-digest <sha256> [--json]

Exit codes:
    0  a decision was produced (admitted or rejected)
    2  the inputs could not be evaluated at all (unreadable/invalid JSON)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

REQUIRED_FIELDS = (
    "target",
    "find",
    "replace",
    "evidence_sha256",
    "heldout_pass",
    "adopted",
)

HEX_DIGITS = set("0123456789abcdef")


def sha256_file(path: Path) -> str:
    """Stream a file through sha256 so large corpora are never fully loaded."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_sha256_hex(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in HEX_DIGITS for ch in value)
    )


def load_edit(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError("edit payload must be a JSON object")
    return payload


def evaluate(edit: dict, corpus_digest: str | None) -> dict:
    """Return the admission decision for one candidate edit."""
    reasons: list[str] = []
    missing = [name for name in REQUIRED_FIELDS if name not in edit]

    if missing:
        reasons.append("missing required field(s): " + ", ".join(missing))

    # --- evidence provenance -------------------------------------------------
    evidence = edit.get("evidence_sha256")
    evidence_ok = False
    if "evidence_sha256" in edit:
        if not is_sha256_hex(evidence):
            reasons.append("evidence_sha256 is not a 64-character lowercase sha256 digest")
        elif corpus_digest is None:
            reasons.append("no corpus digest supplied; evidence cannot be verified")
        elif evidence != corpus_digest:
            reasons.append(
                "evidence_sha256 does not match the consolidated corpus digest"
            )
        else:
            evidence_ok = True

    # --- held-out gate -------------------------------------------------------
    heldout = edit.get("heldout_pass")
    heldout_ok = False
    if "heldout_pass" in edit:
        if not isinstance(heldout, bool):
            reasons.append("heldout_pass must be a JSON boolean")
        elif not heldout:
            reasons.append("held-out validation gate did not pass")
        else:
            heldout_ok = True

    # --- recorded adoption ---------------------------------------------------
    adopted = edit.get("adopted")
    adopted_ok = False
    if "adopted" in edit:
        if not isinstance(adopted, bool):
            reasons.append("adopted must be a JSON boolean")
        elif not adopted:
            reasons.append("adoption is not recorded for this edit")
        else:
            adopted_ok = True

    # --- edit shape (a bounded edit must actually say what changes) ----------
    target = edit.get("target")
    if "target" in edit and (not isinstance(target, str) or not target.strip()):
        reasons.append("target must be a non-empty string")

    find = edit.get("find")
    replace = edit.get("replace")
    if "find" in edit and not isinstance(find, str):
        reasons.append("find must be a string")
    if "replace" in edit and not isinstance(replace, str):
        reasons.append("replace must be a string")
    if (
        isinstance(find, str)
        and isinstance(replace, str)
        and find == replace
        and "find" in edit
        and "replace" in edit
    ):
        reasons.append("find and replace are identical; the edit changes nothing")

    admitted = not reasons and evidence_ok and heldout_ok and adopted_ok

    return {
        "status": "admitted" if admitted else "rejected",
        "admitted": admitted,
        "reasons": reasons,
        "missing_fields": missing,
        "target": target if isinstance(target, str) else None,
        "evidence_sha256": evidence if isinstance(evidence, str) else None,
        "corpus_digest": corpus_digest,
        "checks": {
            "evidence_matches": evidence_ok,
            "heldout_passed": heldout_ok,
            "adoption_recorded": adopted_ok,
        },
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="consolidate_gate.py",
        description=(
            "Admit a proposed memory/skill edit into the live CLAUDE.md/SKILL.md "
            "only when its evidence hash matches the consolidated corpus, the "
            "held-out gate passed, and adoption is recorded. Fails closed."
        ),
    )
    parser.add_argument(
        "--edit",
        required=True,
        metavar="PATH",
        help="JSON file holding the candidate edit "
        "({target, find, replace, evidence_sha256, heldout_pass, adopted})",
    )
    parser.add_argument(
        "--corpus",
        metavar="PATH",
        help="corpus file whose sha256 is the expected evidence digest",
    )
    parser.add_argument(
        "--corpus-digest",
        metavar="HEX",
        help="expected corpus sha256 digest (alternative to --corpus)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit a single machine-readable JSON object on stdout",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if not args.corpus and not args.corpus_digest:
        print(
            "consolidate_gate.py: error: one of --corpus or --corpus-digest is required",
            file=sys.stderr,
        )
        return 2

    corpus_digest: str | None = None
    if args.corpus_digest is not None:
        if not is_sha256_hex(args.corpus_digest):
            print(
                "consolidate_gate.py: error: --corpus-digest must be a 64-character "
                "lowercase sha256 digest",
                file=sys.stderr,
            )
            return 2
        corpus_digest = args.corpus_digest

    if args.corpus:
        corpus_path = Path(args.corpus)
        if not corpus_path.is_file():
            print(
                f"consolidate_gate.py: error: corpus not found: {corpus_path}",
                file=sys.stderr,
            )
            return 2
        file_digest = sha256_file(corpus_path)
        if corpus_digest is not None and file_digest != corpus_digest:
            print(
                "consolidate_gate.py: error: --corpus-digest disagrees with the "
                f"digest of {corpus_path}",
                file=sys.stderr,
            )
            return 2
        corpus_digest = file_digest

    edit_path = Path(args.edit)
    try:
        edit = load_edit(edit_path)
    except FileNotFoundError:
        print(
            f"consolidate_gate.py: error: edit file not found: {edit_path}",
            file=sys.stderr,
        )
        return 2
    except json.JSONDecodeError as exc:
        print(
            f"consolidate_gate.py: error: edit file is not valid JSON: {exc}",
            file=sys.stderr,
        )
        return 2
    except (OSError, ValueError) as exc:
        print(f"consolidate_gate.py: error: cannot read edit file: {exc}", file=sys.stderr)
        return 2

    decision = evaluate(edit, corpus_digest)

    if args.json:
        print(json.dumps(decision, sort_keys=True))
    else:
        print(f"decision: {decision['status']}")
        if decision["target"]:
            print(f"target:   {decision['target']}")
        print(f"corpus:   {decision['corpus_digest']}")
        for name, ok in decision["checks"].items():
            print(f"  {'PASS' if ok else 'FAIL'}  {name}")
        for reason in decision["reasons"]:
            print(f"  reason: {reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())