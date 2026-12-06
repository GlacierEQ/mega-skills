#!/usr/bin/env python3
"""Synchronize canonical Skills, Combos, and Megas into runtime targets.

Atomic Skills remain directory symlinks. Combo and Mega sources remain canonical
COMBO.md/MEGA.md documents; runtimes receive generated SKILL.md adapters outside
the repository so compatibility packaging cannot recreate committed layer copies.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"
COMBOS_DIR = ROOT / "combo-skills"
MEGAS_DIR = ROOT / "mega-skills"
REGISTRY_DIR = ROOT / "registry"
HOME = Path.home()
RUNTIMES = {
    "Antigravity": HOME / ".gemini" / "config" / "skills",
    "Kilo Code": HOME / ".kilo" / "skills",
    "OpenCode Zen": HOME / ".config" / "kilo" / "skills",
    "KiloCode": HOME / ".kilocode" / "skills",
}


def remove_target(target: Path) -> None:
    try:
        if target.is_symlink() or target.is_file():
            target.unlink()
        elif target.exists():
            shutil.rmtree(target)
    except Exception:
        pass


def reset_target_dir(target: Path) -> None:
    remove_target(target)
    target.mkdir(parents=True, exist_ok=True)


def create_symlink(source: Path, target: Path) -> str:
    try:
        if target.is_symlink() and target.resolve() == source.resolve():
            return "exists"
    except Exception:
        pass
    remove_target(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        target.symlink_to(source, target_is_directory=True)
        return "created"
    except Exception as e:
        # Fallback to copy if symlink fails
        if not target.exists():
            shutil.copytree(source, target)
        return "copied"


def render_adapter(document: Path, name: str, kind: str) -> str:
    body = document.read_text(encoding="utf-8").strip()
    return (
        "---\n"
        f"name: {name}\n"
        f"description: {kind} compatibility adapter for the canonical {document.name} contract.\n"
        "---\n\n" + body + "\n"
    )


def install_contract_package(source: Path, runtime_root: Path, name: str, document_name: str, kind: str) -> None:
    target = _runtime_target(runtime_root, name)
    reset_target_dir(target)
    document = source / document_name
    try:
        (target / document_name).symlink_to(document)
    except Exception:
        shutil.copy2(document, target / document_name)
    (target / "SKILL.md").write_text(render_adapter(document, name, kind), encoding="utf-8")


def _path_within(base: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(base.resolve())
    except ValueError:
        return False
    return True




_ID_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

def _runtime_target(runtime_root: Path, name: str) -> Path:
    """Resolve a canonical package ID beneath the runtime root, never outside it."""
    if not isinstance(name, str) or not _ID_PATTERN.fullmatch(name):
        raise ValueError(f"rejected runtime skill ID: {name!r}")
    root = Path(runtime_root).expanduser().resolve()
    target = root / name
    if not _path_within(root, target.parent):
        raise ValueError(f"runtime target escapes its root: {name!r}")
    return target


def _load_layer_registry(filename: str) -> dict[str, dict]:
    path = REGISTRY_DIR / filename
    data = json.loads(path.read_text(encoding="utf-8"))
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise ValueError(f"registry/{filename}: entries must be a list")
    indexed: dict[str, dict] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        skill_id = entry.get("id")
        if not isinstance(skill_id, str) or not _ID_PATTERN.fullmatch(skill_id):
            raise ValueError(f"registry/{filename}: invalid canonical skill ID: {skill_id!r}")
        if skill_id in indexed:
            raise ValueError(f"registry/{filename}: duplicate skill ID: {skill_id}")
        indexed[skill_id] = entry
    return indexed


def _resolve_registered_entry(entry: dict | None, layer_root: Path, document_name: str):
    if not isinstance(entry, dict):
        return None
    path_ref = entry.get("path")
    entrypoint_ref = entry.get("entrypoint")
    if not isinstance(path_ref, str) or not isinstance(entrypoint_ref, str):
        return None
    relative_path = Path(path_ref)
    relative_entrypoint = Path(entrypoint_ref)
    if (
        relative_path.is_absolute() or relative_entrypoint.is_absolute()
        or ".." in relative_path.parts or ".." in relative_entrypoint.parts
    ):
        return None
    source = ROOT / relative_path
    document = ROOT / relative_entrypoint
    if (
        not source.is_dir()
        or not document.is_file()
        or document.name != document_name
        or not _path_within(layer_root, source)
        or not _path_within(source, document)
    ):
        return None
    return source, document


def _path_without_archive_component(path: Path, layer_root: Path) -> Path | None:
    try:
        relative = Path(path).resolve(strict=False).relative_to(Path(layer_root).resolve(strict=False))
    except ValueError:
        return None
    parts = list(relative.parts)
    if "_arc" in parts:
        parts.remove("_arc")
    return Path(layer_root) / Path(*parts)


def remove_managed_atomic_link(runtime_root: Path, name: str, source: Path, layer_root: Path) -> str:
    """Remove only a synchronizer-owned Atomic link to this or its archived source path."""
    target = _runtime_target(runtime_root, name)
    if not target.exists() and not target.is_symlink():
        return "absent"
    if not target.is_symlink():
        return "preserved_conflict"
    expected = {source.resolve(strict=False)}
    prior = _path_without_archive_component(source, layer_root)
    if prior is not None:
        expected.add(prior.resolve(strict=False))
    try:
        if target.resolve(strict=False) not in expected:
            return "preserved_conflict"
        target.unlink()
        return "removed_managed_link"
    except OSError:
        return "preserved_conflict"


def remove_generated_contract_adapter(
    runtime_root: Path, name: str, document: Path, kind: str,
    prior_document: Path | None = None,
) -> str:
    """Remove only an exact generated two-file Combo/Mega adapter; preserve edits."""
    target = _runtime_target(runtime_root, name)
    if not target.exists() and not target.is_symlink():
        return "absent"
    if target.is_symlink() or not target.is_dir():
        return "preserved_conflict"
    try:
        if {child.name for child in target.iterdir()} != {document.name, "SKILL.md"}:
            return "preserved_conflict"
        contract = target / document.name
        wrapper = target / "SKILL.md"
        if not wrapper.is_file() or wrapper.is_symlink():
            return "preserved_conflict"
        if wrapper.read_text(encoding="utf-8") != render_adapter(document, name, kind):
            return "preserved_conflict"
        if contract.is_symlink():
            allowed = {document.resolve(strict=False)}
            if prior_document is not None:
                allowed.add(prior_document.resolve(strict=False))
            if contract.resolve(strict=False) not in allowed:
                return "preserved_conflict"
        elif contract.is_file():
            if contract.read_bytes() != document.read_bytes():
                return "preserved_conflict"
        else:
            return "preserved_conflict"
        contract.unlink()
        wrapper.unlink()
        target.rmdir()
        return "removed_generated_adapter"
    except (OSError, UnicodeError):
        return "preserved_conflict"


def remove_generated_archived_adapter(runtime_root: Path, name: str, document: Path) -> str:
    """Backward-compatible Combo wrapper for exact archived adapter cleanup."""
    return remove_generated_contract_adapter(
        runtime_root, name, document, "Combo Skill",
        _path_without_archive_component(document, COMBOS_DIR),
    )


def _validate_combo_registry_ids(active_entries: list, archived_entries: list) -> None:
    """Reject invalid or ambiguous Combo IDs before any runtime is touched."""
    seen: dict[str, str] = {}
    for collection_name, collection in (("entries", active_entries), ("archived_entries", archived_entries)):
        for entry in collection:
            if not isinstance(entry, dict):
                continue
            skill_id = entry.get("id")
            if not isinstance(skill_id, str) or not _ID_PATTERN.fullmatch(skill_id):
                raise ValueError(f"registry/combo-skills.json: invalid {collection_name} skill ID: {skill_id!r}")
            previous = seen.get(skill_id)
            if previous is not None:
                raise ValueError(
                    f"registry/combo-skills.json: duplicate skill ID across {previous} and "
                    f"{collection_name}: {skill_id}"
                )
            seen[skill_id] = collection_name


def sync_all() -> None:
    skill_entries = _load_layer_registry("skills.json")
    combo_registry = json.loads((REGISTRY_DIR / "combo-skills.json").read_text(encoding="utf-8"))
    active_combo_entries = combo_registry.get("entries") if isinstance(combo_registry, dict) else None
    archived_combo_entries = combo_registry.get("archived_entries", []) if isinstance(combo_registry, dict) else None
    mega_entries = _load_layer_registry("mega-skills.json")
    if not isinstance(active_combo_entries, list) or not isinstance(archived_combo_entries, list):
        raise ValueError("registry/combo-skills.json: entries and archived_entries must be lists")
    _validate_combo_registry_ids(active_combo_entries, archived_combo_entries)

    print(f"Canonical Source: {ROOT}")
    for runtime_name, runtime_root in RUNTIMES.items():
        runtime_root.mkdir(parents=True, exist_ok=True)
        print(f"Syncing runtime: {runtime_name} -> {runtime_root}")

        # Only readiness-promoted, registry-backed Atomic Skills are routable.
        # Remove only exact synchronizer-owned links for entries excluded by readiness.
        for entry in skill_entries.values():
            name = entry["id"]
            resolved = _resolve_registered_entry(entry, SKILLS_DIR, "SKILL.md")
            routable = entry.get("maturity") == "active" and "_arc" not in Path(entry.get("path", "")).parts
            if not routable:
                if resolved is not None:
                    source, _document = resolved
                    status = remove_managed_atomic_link(runtime_root, name, source, SKILLS_DIR)
                    if status != "absent":
                        print(f"Excluded Atomic Skill {name}: {status}")
                continue
            if resolved is None:
                print(f"Skipping invalid or missing active Atomic Skill: {name}")
                continue
            source, _document = resolved
            create_symlink(source, _runtime_target(runtime_root, name))

        # Combo Skills: reconcile previously installed exact adapters before skipping candidates.
        for entry in active_combo_entries:
            if not isinstance(entry, dict):
                continue
            name = entry.get("id")
            resolved = _resolve_registered_entry(entry, COMBOS_DIR, "COMBO.md")
            routable = entry.get("maturity") == "active" and "_arc" not in Path(entry.get("path", "")).parts
            if not routable:
                if isinstance(name, str) and resolved is not None:
                    _source, document = resolved
                    prior_document = _path_without_archive_component(document, COMBOS_DIR)
                    status = remove_generated_contract_adapter(
                        runtime_root, name, document, "Combo Skill", prior_document
                    )
                    if status != "absent":
                        print(f"Excluded Combo Skill {name}: {status}")
                continue
            if not isinstance(name, str) or resolved is None:
                print(f"Skipping invalid or missing registered Combo Skill: {name}")
                continue
            source, _document = resolved
            install_contract_package(source, runtime_root, name, "COMBO.md", "Combo Skill")

        # Archived adapters are removed only when their generated contents are exact.
        for archived in archived_combo_entries:
            if not isinstance(archived, dict):
                continue
            name = archived.get("id")
            resolved = _resolve_registered_entry(archived, COMBOS_DIR, "COMBO.md")
            if not isinstance(name, str) or resolved is None:
                continue
            _source, document = resolved
            status = remove_generated_archived_adapter(runtime_root, name, document)
            if status != "absent":
                print(f"Archived Combo Skill {name}: {status}")

        # Mega Skills: reconcile excluded adapters, preserving any modified target.
        for entry in mega_entries.values():
            name = entry["id"]
            resolved = _resolve_registered_entry(entry, MEGAS_DIR, "MEGA.md")
            routable = entry.get("maturity") == "active" and "_arc" not in Path(entry.get("path", "")).parts
            if not routable:
                if resolved is not None:
                    _source, document = resolved
                    prior_document = _path_without_archive_component(document, MEGAS_DIR)
                    status = remove_generated_contract_adapter(
                        runtime_root, name, document, "Mega Skill", prior_document
                    )
                    if status != "absent":
                        print(f"Excluded Mega Skill {name}: {status}")
                continue
            if resolved is None:
                print(f"Skipping invalid or missing active Mega Skill: {name}")
                continue
            source, _document = resolved
            install_contract_package(source, runtime_root, name, "MEGA.md", "Mega Skill")



# Native OMP is an additive target.  Its skill selection is a mission-starting
# coalition, NOT a cap: the full canonical hierarchy remains available for
# further mission-specific composition.
OMP_POWER_SELECTION = {
    "atomic": (
        "power-skill", "skill-connector-router", "casey-operator-execution-kernel",
        "genius-mastery", "codemaster", "capability-admission",
        "strong-smart-routing-kernel", "apex-aspen-grove-bootup",
        "unified-memory-connect", "agent-memory-systems", "apex-meta-skill-kernel",
        "systematic-debugging", "test-driven-development",
        "verification-before-completion", "spiral-promotion-gate",
        "progressive-pyramid", "computer-user-core",
        "apex-universal-mcp-powerhouse", "make-it-heavy", "mcp-architect",
        # Apple/macOS/iOS: additive source-linked specialists, never a skill cap.
        "desktop-commander-overview", "re-apple-bundles",
        "swiftui-patterns", "swift-concurrency-6-2",
        "xcode-project-setup", "mobile-design",
        "foundation-models-on-device", "ios-icon-gen",
    ),
    "compound": (
        "genius-epistemic-engineering", "apex-mesh-dispatch",
        "strong-smart-execution-stack", "cross-cloud-memory-synthesis",
    ),
    "mega": (
        "apex-genius-mastery", "apex-strong-smart-execution-engine",
        "apex-dev-fork-orchestrator", "apex-orchestrator-mesh",
        "far-away-party", "apex-self-healing-forge",
    ),
}


def has_native_omp_description(document: Path) -> bool:
    """Match the top-level description field required by OMP's native loader."""
    import re

    content = document.read_text(encoding="utf-8")
    if not content.startswith("---\n"):
        return False
    frontmatter, separator, _ = content[4:].partition("\n---\n")
    return bool(separator and re.search(r"(?m)^description:[ \t]*\S[^\r\n]*$", frontmatter))


def sync_omp_skills(runtime_root: Path, *, selection=None, apply: bool = False) -> dict:
    """Preview or add source-bound native OMP Skills without replacing profile state.

    Atomic Skills are direct directory symlinks. Compound/Mega Skills receive
    compatible SKILL.md adapters while their source contract stays linked.
    Existing targets, including different symlinks, are NEVER silently replaced.
    """
    import hashlib
    import re
    from collections import Counter

    layers = {
        "atomic": (SKILLS_DIR, "SKILL.md", None, "skills.json"),
        "compound": (COMBOS_DIR, "COMBO.md", "Combo Skill", "combo-skills.json"),
        "mega": (MEGAS_DIR, "MEGA.md", "Mega Skill", "mega-skills.json"),
    }
    registry_entries = {
        layer: _load_layer_registry(registry_name)
        for layer, (_root, _document_name, _adapter_kind, registry_name) in layers.items()
    }
    chosen = selection if selection is not None else OMP_POWER_SELECTION
    allowed_id = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    all_ids = [name for layer in layers for name in chosen.get(layer, ())]
    if len(set(all_ids)) != len(all_ids):
        raise ValueError("A selected skill name is duplicated across layers")
    if any(not isinstance(name, str) or not allowed_id.fullmatch(name) for name in all_ids):
        raise ValueError("Skill names must be canonical kebab-case identifiers")
    if any(layer not in layers for layer in chosen):
        raise ValueError("Unknown Skill layer")

    runtime_root = Path(runtime_root).expanduser()
    if apply:
        # Inspect the complete activation before writing to any destination.
        # A single invalid source/conflict must not create a half-installed OMP coalition.
        preflight = sync_omp_skills(runtime_root, selection=chosen, apply=False)
        admissible = {"planned", "already_present"}
        blockers = [item for item in preflight["items"] if item["status"] not in admissible]
        if blockers:
            return {**preflight, "apply": False, "apply_requested": True,
                    "blocked_preflight": True,
                    "blockers": [{"name": x["name"], "status": x["status"]}
                                 for x in blockers]}

    results = []
    for layer, (root, document_name, adapter_kind, _registry_name) in layers.items():
        for name in chosen.get(layer, ()):
            entry = registry_entries[layer].get(name)
            target = runtime_root / name
            item = {"layer": layer, "name": name, "source": "",
                    "target": str(target), "sha256": ""}
            if entry is None:
                item["status"] = "missing_source"
            elif entry.get("maturity") != "active" or "_arc" in Path(entry.get("path", "")).parts:
                item["status"] = "not_ready"
            else:
                resolved = _resolve_registered_entry(entry, root, document_name)
                source, document = resolved if resolved is not None else (None, None)
                if resolved is None:
                    item["status"] = "missing_source"
                else:
                    item["source"] = str(source)
                    if adapter_kind is None and not has_native_omp_description(document):
                        item["status"] = "invalid_source"
                    else:
                        item["sha256"] = hashlib.sha256(document.read_bytes()).hexdigest()
                        present = target.is_symlink() or target.exists()
                        if present:
                            if adapter_kind is None:
                                identical = target.is_symlink() and target.resolve() == source.resolve()
                            else:
                                rendered = render_adapter(document, name, adapter_kind)
                                link = target / document_name
                                wrapper = target / "SKILL.md"
                                identical = (
                                    target.is_dir() and not target.is_symlink()
                                    and link.is_symlink() and link.resolve() == document.resolve()
                                    and wrapper.is_file() and wrapper.read_text(encoding="utf-8") == rendered
                                )
                            item["status"] = "already_present" if identical else "conflict"
                        elif not apply:
                            item["status"] = "planned"
                        else:
                            try:
                                runtime_root.mkdir(parents=True, exist_ok=True)
                                if adapter_kind is None:
                                    target.symlink_to(source, target_is_directory=True)
                                else:
                                    # mkdir is exclusive: never silently replace a concurrent target.
                                    target.mkdir()
                                    try:
                                        (target / document_name).symlink_to(document)
                                        adapter_text = render_adapter(document, name, adapter_kind)
                                        (target / "SKILL.md").write_text(adapter_text, encoding="utf-8")
                                        item["adapter_sha256"] = hashlib.sha256(
                                            adapter_text.encode("utf-8")).hexdigest()
                                    except Exception:
                                        # Roll back only the entries this invocation created.
                                        for child in target.iterdir():
                                            child.unlink()
                                        target.rmdir()
                                        raise
                                item["status"] = "created"
                            except (OSError, UnicodeError) as exc:
                                item["status"] = "install_error"
                                item["error"] = type(exc).__name__
            results.append(item)

    if apply:
        # Verify installed bytes and paths against the preflight baseline.
        # Do not silently trust installation success or a concurrently changed source.
        postflight = sync_omp_skills(runtime_root, selection=chosen, apply=False)
        expected = {(i["layer"], i["name"]): i for i in preflight["items"]}
        verified = {(i["layer"], i["name"]): i for i in postflight["items"]}
        problems = []
        for item in results:
            key = (item["layer"], item["name"])
            after = verified[key]
            if (item["status"] == "install_error"
                    or after["status"] != "already_present"
                    or after["sha256"] != expected[key]["sha256"]):
                problems.append({"name": item["name"], "status": item["status"],
                                 "readback_status": after["status"]})
        if problems:
            # Delete only objects this invocation created AND still owns.
            for item in reversed(results):
                if item["status"] != "created":
                    continue
                target = Path(item["target"])
                layer = item["layer"]
                source = Path(item["source"])
                if layer == "atomic":
                    if target.is_symlink() and target.resolve() == source.resolve():
                        target.unlink()
                else:
                    doc_name = layers[layer][1]
                    link = target / doc_name
                    wrapper = target / "SKILL.md"
                    if (target.is_dir() and not target.is_symlink()
                            and link.is_symlink()
                            and link.resolve() == (source / doc_name).resolve()
                            and wrapper.is_file()
                            and hashlib.sha256(wrapper.read_bytes()).hexdigest() ==
                                item.get("adapter_sha256")):
                        link.unlink()
                        wrapper.unlink()
                        target.rmdir()
                if not (target.is_symlink() or target.exists()):
                    item["status"] = "rolled_back"
                else:
                    item["status"] = "rollback_conflict"
            return {"runtime": "omp", "apply": False, "apply_requested": True, "selected": len(results),
                    "blocked_preflight": False, "verification_failed": True,
                    "profile_skills_dir": str(runtime_root),
                    "problems": problems,
                    "counts": dict(sorted(Counter(i["status"] for i in results).items())),
                    "items": results}

    return {"runtime": "omp", "apply": apply, "profile_skills_dir": str(runtime_root), "selected": len(results),
            "counts": dict(sorted(Counter(item["status"] for item in results).items())),
            "items": results}


def _load_skill_evidence_selector():
    """Optional T1 path. Default OMP activation does not call this."""
    path = Path(__file__).with_name("skill_evidence_selector.py")
    spec = importlib.util.spec_from_file_location("skill_evidence_selector", path)
    if spec is None or spec.loader is None or not hasattr(spec.loader, "exec_module"):
        raise RuntimeError(f"unable to load evidence selector from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(spec.name, module)
    spec.loader.exec_module(module)
    return module


def main(argv: list[str] | None = None) -> None:
    import argparse
    import json

    parser = argparse.ArgumentParser(
        prog="sync_runtime_skills.py",
        description="Synchronize canonical Skills into agent runtimes",
    )
    parser.add_argument("--runtime", choices=("legacy", "omp"), default="legacy")
    parser.add_argument("--omp-skills-dir", type=Path,
                        default=Path.home() / ".omp" / "agent" / "skills")
    parser.add_argument("--apply", action="store_true", help="Install only absent skills; never overwrite")
    default_task = ROOT / "evidence" / "skill-selection" / "default-omp-task.json"
    default_ledger = ROOT / "evidence" / "skill-selection" / "ledger.json"
    parser.add_argument("--select", choices=("static", "evidence"), default="evidence",
                        help="evidence (default) uses T1 ledger selector; static keeps OMP_POWER_SELECTION (B2)")
    parser.add_argument("--task-json", type=Path, default=default_task,
                        help="Task descriptor for --select evidence")
    parser.add_argument("--task-id", default="omp-default-mission",
                        help="Task id when --task-json holds more than one task")
    parser.add_argument("--ledger", type=Path, default=default_ledger,
                        help="Evidence ledger for --select evidence")
    args = parser.parse_args(argv)
    if args.runtime == "legacy":
        omp_only = (
            args.apply,
            args.select != "static",
            args.task_json != default_task,
            args.task_id != "omp-default-mission",
            args.ledger != default_ledger,
        )
        if any(omp_only):
            parser.error("OMP activation flags require --runtime omp")
        sync_all()
        return
    # Default --select evidence uses T1 with repo default task/ledger. Pass --select static for B2.
    selection = None
    selector_receipt = None
    if args.select == "evidence":
        selector = _load_skill_evidence_selector()
        ledger_path = args.ledger or (ROOT / "evidence" / "skill-selection" / "ledger.json")
        task = selector.load_task(args.task_json, args.task_id)
        ledger = selector.load_ledger(ledger_path)
        selector_receipt = selector.select_from_documents(ROOT, task, ledger)
        selection = selector_receipt["coalition"]
    elif args.select == "static" and (
        args.task_json.resolve() != default_task.resolve()
        or args.task_id != "omp-default-mission"
        or args.ledger.resolve() != default_ledger.resolve()
    ):
        parser.error("custom --task-json, --task-id, or --ledger require --select evidence")
    result = sync_omp_skills(args.omp_skills_dir, selection=selection, apply=args.apply)
    if selector_receipt is not None:
        result = {
            **result,
            "selector": {
                "selector_id": selector_receipt["selector_id"],
                "baseline_id": selector_receipt["baseline_id"],
                "decision": selector_receipt["decision"],
                "task_family": selector_receipt["task_family"],
                "task_id": selector_receipt["task_id"],
                "cost_bytes": selector_receipt["cost_bytes"],
                "added": selector_receipt["added"],
                "excluded": selector_receipt["excluded"],
                "withheld": selector_receipt["withheld"],
                "refused": selector_receipt["refused"],
                "skill_count": len(selector_receipt["skill_ids"]),
                "skill_ids": selector_receipt["skill_ids"],
                "coalition": selector_receipt["coalition"],
            },
        }
    print(json.dumps(result, indent=2))
    if (result.get("blocked_preflight") or result.get("verification_failed")
            or any(result["counts"].get(name, 0) for name in
                   ("missing_source", "conflict", "install_error", "invalid_source",
                    "rolled_back", "rollback_conflict"))):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
