#!/usr/bin/env python3
"""Validate the GlacierEQ Skills → Compound Skills → Mega Skills hierarchy."""

from __future__ import annotations

import json
import re
from pathlib import Path

from firewall import REQUIRED_FORBIDDEN, validate_policy

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "registry"
COMBO_SCHEMA = ROOT / "schemas" / "combo-skill.schema.json"
COMBO_TEMPLATE = ROOT / "combo-skills" / "_template" / "COMBO.md"
FIREWALL_SCHEMA = ROOT / "schemas" / "firewall.schema.json"
ID_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
OWNERSHIP = {"glaciereq", "external-platform", "candidate"}


def load_registry(name: str) -> dict:
    path = REGISTRY / name
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read registry/{name}: {exc}") from exc


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def layer_relative_path(layer_dir: Path, repo_relative: str, context: str) -> str:
    raw = Path(repo_relative)
    expect(not raw.is_absolute(), f"{context}: path must be repository-relative")
    expect(".." not in raw.parts, f"{context}: path must not contain traversal")
    candidate = (ROOT / raw).resolve()
    layer_root = layer_dir.resolve()
    try:
        relative = candidate.relative_to(layer_root)
    except ValueError as exc:
        raise ValueError(f"{context}: path escapes {layer_root}") from exc
    expect(bool(relative.parts), f"{context}: path must identify a package")
    return relative.as_posix()


def nonempty_strings(value: object) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(item, str) and item.strip() for item in value)


def validate_common(entry: dict, expected_layer: str) -> None:
    for field in ("id", "display_name", "ownership", "maturity", "version", "path", "entrypoint"):
        expect(bool(entry.get(field)), f"{expected_layer}: missing {field}")
    expect(bool(ID_PATTERN.fullmatch(entry["id"])), f"{expected_layer}: invalid ID {entry['id']}")
    expect(entry["ownership"] in OWNERSHIP, f"{entry['id']}: invalid ownership")
    expect(bool(re.fullmatch(r"\d+\.\d+\.\d+", entry["version"])), f"{entry['id']}: invalid semantic version")
    layer_names = {"skill": "skills", "combo skill": "combo-skills", "mega skill": "mega-skills"}
    layer_name = layer_names.get(expected_layer)
    expect(layer_name is not None, f"{entry['id']}: unknown layer {expected_layer}")
    layer_root = ROOT / layer_name
    package_relative = layer_relative_path(layer_root, entry["path"], entry["id"])
    entrypoint_relative = layer_relative_path(layer_root, entry["entrypoint"], entry["id"])
    expect(Path(entrypoint_relative).parent.as_posix() == package_relative,
           f"{entry['id']}: entrypoint must be inside its registered package directory")
    expect((layer_root / package_relative).is_dir(), f"{entry['id']}: missing package directory")
    expect((layer_root / entrypoint_relative).is_file(), f"{entry['id']}: missing entrypoint")


def unregistered_packages(layer_dir: Path, registered: set[str], manifest: str) -> list[str]:
    unregistered = []
    for path in layer_dir.rglob(manifest):
        if not path.is_file():
            continue
        relative = path.parent.relative_to(layer_dir).as_posix()
        parts = Path(relative).parts
        if not parts or "_template" in parts:
            continue
        if relative not in registered:
            unregistered.append(relative)
    return sorted(unregistered)



def _relative_path_within(candidate: str, parent: str) -> bool:
    return candidate == parent or candidate.startswith(parent.rstrip("/") + "/")


def copied_combo_skill_methods(layer_dir: Path, archived_dirs: set[str]) -> list[str]:
    copied = []
    for path in layer_dir.rglob("SKILL.md"):
        if not path.is_file():
            continue
        relative = path.parent.relative_to(layer_dir).as_posix()
        if any(_relative_path_within(relative, archived) for archived in archived_dirs):
            continue
        copied.append(relative)
    return sorted(copied)


def copied_mega_skill_methods(layer_dir: Path) -> list[str]:
    copied = []
    for path in layer_dir.rglob("SKILL.md"):
        if not path.is_file():
            continue
        relative = path.parent.relative_to(layer_dir)
        if "_template" in relative.parts:
            continue
        copied.append(relative.as_posix())
    return sorted(copied)


def expect_all_registered(layer_dir: Path, registered: set[str], manifest: str, registry_name: str) -> None:
    missing = unregistered_packages(layer_dir, registered, manifest)
    expect(not missing, f"{registry_name}: packages on disk but not registered: {', '.join(missing)}")


def skill_frontmatter_name(text: str) -> str | None:
    """Read plain or quoted YAML name values without changing source identity."""
    sections = text.split("---", 2)
    if len(sections) < 3:
        return None
    for line in sections[1].splitlines():
        if line.strip().startswith("name:"):
            value = line.split(":", 1)[1].strip()
            return value[1:-1] if len(value) >= 2 and value[0] == value[-1] and value[0] in ("\'", '"') else value
    return None


def validate_skills(data: dict) -> set[str]:
    expect(data.get("schema_version") == 1, "skills.json: unsupported schema version")
    expect(data.get("layer") == "skills", "skills.json: invalid layer")
    resolved: set[str] = set()
    for entry in data.get("entries", []):
        validate_common(entry, "skill")
        expect(entry["id"] not in resolved, f"duplicate skill ID: {entry['id']}")
        for field in ("purpose", "input_contract", "output_contract", "local_validation", "does_not_own"):
            expect(bool(entry.get(field)), f"{entry['id']}: missing {field}")
        text = (ROOT / entry["entrypoint"]).read_text(encoding="utf-8")
        frontmatter = text.split("---", 2)
        expect(len(frontmatter) >= 3, f"{entry['id']}: SKILL.md lacks frontmatter")
        expect("name:" in frontmatter[1] and "description:" in frontmatter[1], f"{entry['id']}: missing required frontmatter")
        expect(skill_frontmatter_name(text) == entry["id"], f"{entry['id']}: registry and SKILL.md name differ")
        resolved.add(entry["id"])
    expect(len(resolved) >= 2, "skills.json: the initial graph needs more than one atomic Skill")
    registered_dirs = {
        layer_relative_path(ROOT / "skills", entry["path"], entry["id"])
        for entry in data.get("entries", [])
    }
    expect(len(registered_dirs) == len(resolved), "skills.json: multiple IDs map to the same package directory")
    expect_all_registered(ROOT / "skills", registered_dirs, "SKILL.md", "skills.json")
    readiness_path = REGISTRY / "skill-readiness.json"
    if readiness_path.is_file():
        readiness = json.loads(readiness_path.read_text(encoding="utf-8"))
        by_id = {item["id"]: item for item in readiness.get("skills", [])}
        for entry in data.get("entries", []):
            state = by_id.get(entry["id"])
            expect(state is not None, f"{entry['id']}: missing readiness record")
            if readiness.get("pass") == 2 and entry.get("maturity") == "active":
                expect(state.get("ready") is True, f"{entry['id']}: active skill lacks readiness evidence")
    return resolved


def external_ids(data: dict) -> set[str]:
    expect(data.get("layer") == "external-skill-references", "external-skills.json: invalid layer")
    expect(data.get("vendored") is False, "external skills must not be vendored by default")
    ids: set[str] = set()
    for entry in data.get("entries", []):
        skill_id = entry.get("id")
        expect(isinstance(skill_id, str) and ID_PATTERN.fullmatch(skill_id), "external-skills.json: invalid external skill ID")
        expect(skill_id not in ids, f"duplicate external skill ID: {skill_id}")
        expect(bool(entry.get("role")) and bool(entry.get("installed_version_id")), f"{skill_id}: incomplete external reference")
        ids.add(skill_id)
    return ids


def validate_combo_document(entry: dict) -> None:
    text = (ROOT / entry["entrypoint"]).read_text(encoding="utf-8")
    frontmatter = text.split("---", 2)
    expect(len(frontmatter) >= 3, f"{entry['id']}: COMBO.md lacks frontmatter")
    metadata = frontmatter[1]
    expect(f"id: {entry['id']}" in metadata, f"{entry['id']}: COMBO.md ID differs from registry")
    expect("schema: ../../schemas/combo-skill.schema.json" in metadata, f"{entry['id']}: COMBO.md must link the canonical schema")
    expect("status: active" in metadata or "status: candidate" in metadata, f"{entry['id']}: COMBO.md lacks a valid status")


def detect_compound_cycle(adjacency: dict[str, list[str]]) -> list[str] | None:
    state: dict[str, int] = {}
    stack: list[str] = []
    def visit(node: str) -> list[str] | None:
        mark = state.get(node, 0)
        if mark == 2:
            return None
        if mark == 1:
            start = stack.index(node)
            return stack[start:] + [node]
        state[node] = 1
        stack.append(node)
        for child in sorted(adjacency.get(node, [])):
            cycle = visit(child)
            if cycle:
                return cycle
        stack.pop()
        state[node] = 2
        return None
    for node in sorted(adjacency):
        cycle = visit(node)
        if cycle:
            return cycle
    return None


def validate_composition_graph(data: dict, skill_ids: set[str], external: set[str]) -> set[str]:
    entries = data.get("entries", [])
    combo_ids = {entry.get("id") for entry in entries if isinstance(entry.get("id"), str)}
    expect(len(combo_ids) == len(entries), "combo-skills.json: duplicate or invalid combo IDs")
    adjacency: dict[str, list[str]] = {combo_id: [] for combo_id in combo_ids}
    for entry in entries:
        combo_id = entry["id"]
        for member in entry.get("members", []):
            member_id = member.get("id")
            kind = member.get("kind")
            if kind == "skill":
                expect(member_id in skill_ids, f"{combo_id}: {member_id} does not resolve as atomic Skill")
            elif kind == "compound-skill":
                expect(member_id in combo_ids, f"{combo_id}: {member_id} does not resolve as Compound Skill")
                adjacency[combo_id].append(member_id)
            elif kind == "external-skill":
                expect(member_id in external, f"{combo_id}: {member_id} does not resolve as external Skill")
            else:
                raise ValueError(f"{combo_id}: invalid member kind for {member_id}: {kind}")
    cycle = detect_compound_cycle(adjacency)
    expect(cycle is None, "compound-skill cycle: " + " -> ".join(cycle or []))
    return combo_ids


def validate_archived_entries(data: dict, combo_ids: set[str], registered_combo_dirs: set[str]) -> set[str]:
    archived_combo_dirs: set[str] = set()
    archived_ids: set[str] = set()
    for archived in data.get("archived_entries", []):
        archive_id = archived.get("id")
        expect(isinstance(archive_id, str) and ID_PATTERN.fullmatch(archive_id),
               "combo-skills.json: invalid archived combo ID")
        expect(archive_id not in combo_ids and archive_id not in archived_ids,
               f"combo-skills.json: archived combo ID collides: {archive_id}")
        expect(archived.get("status") == "non_routable_legacy",
               f"{archive_id}: archived combo must be explicitly non-routable")
        relative_path = layer_relative_path(ROOT / "combo-skills", archived.get("path", ""), archive_id)
        expect(relative_path not in archived_combo_dirs,
               f"combo-skills.json: multiple archived IDs point to the same combo directory: {relative_path}")
        expect(Path(relative_path).parent == Path("."),
               f"{archive_id}: archived combo path must be a direct child of combo-skills")
        expect(Path(relative_path).name == archive_id,
               f"{archive_id}: archived combo directory name must match its ID")
        entrypoint_relative = layer_relative_path(
            ROOT / "combo-skills", archived.get("entrypoint", ""), archive_id
        )
        expect(entrypoint_relative == f"{relative_path}/COMBO.md",
               f"{archive_id}: archived entrypoint must be its direct COMBO.md")
        expect((ROOT / "combo-skills" / relative_path).is_dir(),
               f"{archive_id}: archived combo directory is missing")
        expect((ROOT / "combo-skills" / entrypoint_relative).is_file(),
               f"{archive_id}: archived COMBO.md is missing")
        expect(bool(archived.get("archive_reason")) and bool(archived.get("original_source_refs")),
               f"{archive_id}: archive provenance is incomplete")
        archived_ids.add(archive_id)
        archived_combo_dirs.add(relative_path)
    expect(not (registered_combo_dirs & archived_combo_dirs),
           "combo-skills.json: a combo directory cannot be both active and archived")
    return archived_combo_dirs


def validate_combos(data: dict, skill_ids: set[str], external: set[str]) -> set[str]:
    expect(data.get("schema_version") == 2, "combo-skills.json: unsupported schema version")
    expect(data.get("layer") == "combo-skills", "combo-skills.json: invalid layer")
    expect(data.get("schema") == "../schemas/combo-skill.schema.json", "combo-skills.json: missing canonical schema reference")
    expect(COMBO_SCHEMA.is_file() and COMBO_TEMPLATE.is_file(), "combo schema or template is missing")
    schema = json.loads(COMBO_SCHEMA.read_text(encoding="utf-8"))
    expect("integration" in schema.get("required", []), "combo schema must require integration")
    kinds = schema.get("properties", {}).get("members", {}).get("items", {}).get("properties", {}).get("kind", {}).get("enum", [])
    expect("compound-skill" in kinds, "combo schema must permit recursive compound-skill members")
    combo_ids = validate_composition_graph(data, skill_ids, external)
    for entry in data.get("entries", []):
        validate_common(entry, "combo skill")
        validate_combo_document(entry)
        selection = entry.get("selection")
        expect(isinstance(selection, dict) and nonempty_strings(selection.get("use_when")) and nonempty_strings(selection.get("do_not_use_when")), f"{entry['id']}: selection contract is incomplete")
        members = entry.get("members")
        expect(isinstance(members, list) and len(members) >= 2, f"{entry['id']}: a Compound Skill needs at least two members")
        member_ids: list[str] = []
        for member in members:
            expect(isinstance(member, dict), f"{entry['id']}: member must be an object")
            member_id, kind = member.get("id"), member.get("kind")
            expect(isinstance(member_id, str) and ID_PATTERN.fullmatch(member_id), f"{entry['id']}: invalid member ID")
            expect(kind in {"skill", "compound-skill", "external-skill"}, f"{entry['id']}: invalid member kind for {member_id}")
            expect(isinstance(member.get("required"), bool) and bool(member.get("role")), f"{entry['id']}: member {member_id} has an incomplete contract")
            expect(member_id not in member_ids, f"{entry['id']}: duplicate member {member_id}")
            member_ids.append(member_id)
        steps = entry.get("execution", {}).get("ordered_steps")
        expect(isinstance(steps, list) and len(steps) >= 2, f"{entry['id']}: ordered execution is incomplete")
        expect([step.get("step") for step in steps] == list(range(1, len(steps) + 1)), f"{entry['id']}: steps must be contiguous and ordered")
        for step in steps:
            expect(step.get("member_id") in member_ids, f"{entry['id']}: step has an unresolved member")
            expect(nonempty_strings(step.get("consumes")) and nonempty_strings(step.get("produces")) and bool(step.get("validation")), f"{entry['id']}: step {step.get('step')} lacks integration contract")
        integration = entry.get("integration")
        expect(isinstance(integration, dict), f"{entry['id']}: integration object is missing")
        for field in ("handoffs", "evidence_requirements", "risk_boundaries", "quality_gates", "state_updates"):
            expect(nonempty_strings(integration.get(field)) if field != "handoffs" else isinstance(integration.get(field), list) and bool(integration["handoffs"]), f"{entry['id']}: integration.{field} is missing")
        for handoff in integration["handoffs"]:
            expect(isinstance(handoff, dict), f"{entry['id']}: handoff must be an object")
            expect(handoff.get("from_member") in member_ids and handoff.get("to_member") in member_ids, f"{entry['id']}: handoff references unknown members")
            expect(nonempty_strings(handoff.get("required_inputs")) and nonempty_strings(handoff.get("accepted_outputs")) and bool(handoff.get("failure_owner")), f"{entry['id']}: handoff is incomplete")
        compounding = entry.get("compounding")
        expect(isinstance(compounding, dict), f"{entry['id']}: compounding object is missing")
        expect(nonempty_strings(compounding.get("inherits")) and bool(compounding.get("adds")) and bool(compounding.get("compound_artifact")) and nonempty_strings(compounding.get("next_layer_ready_when")), f"{entry['id']}: compounding contract is incomplete")
        combo_ids.add(entry["id"])
    expect(combo_ids, "combo-skills.json: at least one Combo Skill is required")
    registered_combo_dirs = {
        layer_relative_path(ROOT / "combo-skills", entry["path"], entry["id"])
        for entry in data.get("entries", [])
    }
    archived_combo_dirs = validate_archived_entries(data, combo_ids, registered_combo_dirs)
    expect_all_registered(ROOT / "combo-skills", registered_combo_dirs | archived_combo_dirs, "COMBO.md", "combo-skills.json")
    return combo_ids


def validate_firewall_contract(policy: object, mega_id: str) -> None:
    expect(isinstance(policy, dict), f"{mega_id}: firewall policy is missing")
    validate_policy(policy, mega_id)
    expect(FIREWALL_SCHEMA.is_file(), "firewall schema is missing")
    schema = json.loads(FIREWALL_SCHEMA.read_text(encoding="utf-8"))
    expect(schema.get("properties", {}).get("mode", {}).get("const") == "read_only", "firewall schema must enforce read_only mode")
    expect(set(REQUIRED_FORBIDDEN).issubset(policy["forbidden_actions"]), f"{mega_id}: mandatory firewall denials are incomplete")


def validate_mega(data: dict, combo_ids: set[str]) -> None:
    expect(data.get("schema_version") == 2, "mega-skills.json: unsupported schema version")
    expect(data.get("layer") == "mega-skills", "mega-skills.json: invalid layer")
    entries = data.get("entries", [])
    expect(entries, "mega-skills.json: at least one Mega Skill is required")
    archived_combo_dirs = {
        layer_relative_path(ROOT / "combo-skills", entry.get("path", ""), entry.get("id", "archived combo"))
        for entry in load_registry("combo-skills.json").get("archived_entries", [])
    }
    copied_combo_methods = copied_combo_skill_methods(ROOT / "combo-skills", archived_combo_dirs)
    expect(
        not copied_combo_methods,
        "combo layer contains copied SKILL.md methods outside explicit legacy archives: " + ", ".join(copied_combo_methods),
    )
    copied_mega_methods = copied_mega_skill_methods(ROOT / "mega-skills")
    expect(
        not copied_mega_methods,
        "mega layer contains copied SKILL.md methods: " + ", ".join(copied_mega_methods),
    )
    seen: set[str] = set()
    registered_mega_dirs: set[str] = set()
    for entry in entries:
        validate_common(entry, "mega skill")
        validate_firewall_contract(entry.get("firewall"), entry["id"])
        expect(entry["id"] not in seen, f"duplicate mega ID: {entry['id']}")
        required = entry.get("required_combos")
        conditional = entry.get("conditional_combos")
        expect(nonempty_strings(required), f"{entry['id']}: at least one required Compound Skill is required")
        expect(isinstance(conditional, list), f"{entry['id']}: conditional_combos must be a list")
        all_combos = set(required) | set(conditional)
        expect(all_combos.issubset(combo_ids), f"{entry['id']}: unresolved Compound Skill reference")
        expect(not set(required).intersection(conditional), f"{entry['id']}: Compound Skill cannot be both required and conditional")
        expect("capability-readiness" in conditional, f"{entry['id']}: must include capability-readiness as a conditional route")
        expect(len(entry.get("durable_state", [])) >= 5, f"{entry['id']}: durable state contract is incomplete")
        expect(bool(entry.get("mission_output")) and bool(entry.get("adds")), f"{entry['id']}: mission integration contract is incomplete")
        seen.add(entry["id"])
        registered_mega_dirs.add(layer_relative_path(ROOT / "mega-skills", entry["path"], entry["id"]))
    expect_all_registered(ROOT / "mega-skills", registered_mega_dirs, "MEGA.md", "mega-skills.json")


def main() -> int:
    try:
        skills = validate_skills(load_registry("skills.json"))
        external = external_ids(load_registry("external-skills.json"))
        combos = validate_combos(load_registry("combo-skills.json"), skills, external)
        validate_mega(load_registry("mega-skills.json"), combos)
    except ValueError as exc:
        print(f"ERROR: {exc}")
        return 1
    print("Mega Skills recursive hierarchy validation passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
