from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import evidence_capability_selector
import skill_evidence_selector
import sync_runtime_skills
import validate_hierarchy


def skill_entry() -> dict:
    return {
        "id": "demo",
        "display_name": "Demo",
        "ownership": "candidate",
        "maturity": "candidate",
        "version": "0.1.0",
        "path": "skills/_arc/demo",
        "entrypoint": "skills/_arc/demo/SKILL.md",
        "purpose": "test package path validation",
        "input_contract": "test input",
        "output_contract": "test output",
        "local_validation": "unit test",
        "does_not_own": "runtime activation",
    }


def archived_entry(name: str, path: str | None = None) -> dict:
    source = path or f"combo-skills/{name}"
    return {
        "id": name,
        "path": source,
        "entrypoint": f"{source}/COMBO.md",
        "status": "non_routable_legacy",
        "archive_reason": "Preserved legacy source; not routable.",
        "original_source_refs": ["verified-source-pointer"],
    }


class RegistryPathRoutingTests(unittest.TestCase):
    def test_nested_archived_skill_path_does_not_mask_direct_package(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            frontmatter = "---\nname: demo\ndescription: test package\n---\n"
            for relative, name in (("skills/_arc/demo", "demo"), ("skills/demo", "demo"), ("skills/alpha", "alpha")):
                package = root / relative
                package.mkdir(parents=True)
                (package / "SKILL.md").write_text(
                    frontmatter.replace("name: demo", f"name: {name}"), encoding="utf-8"
                )
            alpha_entry = {
                **skill_entry(),
                "id": "alpha",
                "display_name": "Alpha",
                "path": "skills/alpha",
                "entrypoint": "skills/alpha/SKILL.md",
            }
            with patch.object(validate_hierarchy, "ROOT", root), patch.object(
                validate_hierarchy, "REGISTRY", root / "registry"
            ):
                with self.assertRaisesRegex(ValueError, "packages on disk but not registered: demo"):
                    validate_hierarchy.validate_skills({
                        "schema_version": 1,
                        "layer": "skills",
                        "entries": [skill_entry(), alpha_entry],
                    })

    def test_archived_combo_duplicate_directory_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "combo-skills" / "genius-engineer"
            source.mkdir(parents=True)
            (source / "COMBO.md").write_text("# Legacy combo\n", encoding="utf-8")
            entries = [
                archived_entry("genius-engineer"),
                archived_entry("legacy-alias", "combo-skills/genius-engineer"),
            ]
            with patch.object(validate_hierarchy, "ROOT", root):
                with self.assertRaisesRegex(ValueError, "multiple archived IDs point to the same combo directory"):
                    validate_hierarchy.validate_archived_entries(
                        {"archived_entries": entries}, set(), set()
                    )

    def test_archived_combo_traversal_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "outside").mkdir()
            (root / "outside" / "COMBO.md").write_text("# outside\n", encoding="utf-8")
            entry = archived_entry("escape", "combo-skills/../outside")
            with patch.object(validate_hierarchy, "ROOT", root):
                with self.assertRaisesRegex(ValueError, "must not contain traversal"):
                    validate_hierarchy.validate_archived_entries(
                        {"archived_entries": [entry]}, set(), set()
                    )

    def test_evidence_selector_uses_registered_mixed_case_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            package = root / "skills" / "swift-SpeechAnalyzer-Framework-Expert"
            package.mkdir(parents=True)
            contract = package / "SKILL.md"
            contract.write_text("---\nname: swift-speechanalyzer-framework-expert\ndescription: test\n---\n", encoding="utf-8")
            registry_dir = root / "registry"
            registry_dir.mkdir()
            (registry_dir / "skills.json").write_text(json.dumps({
                "entries": [{
                    "id": "swift-speechanalyzer-framework-expert",
                    "path": "skills/swift-SpeechAnalyzer-Framework-Expert",
                    "entrypoint": "skills/swift-SpeechAnalyzer-Framework-Expert/SKILL.md",
                }]
            }), encoding="utf-8")
            registry = skill_evidence_selector.load_registry(root)
            record = registry.resolve("swift-speechanalyzer-framework-expert", "atomic")
            self.assertIsInstance(record, skill_evidence_selector.SkillRecord)
            self.assertEqual(record.contract_path, contract)
            self.assertEqual(record.contract_ref, "skills/swift-SpeechAnalyzer-Framework-Expert/SKILL.md")

    def test_capability_source_check_is_layer_contained(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            contract = root / "skills" / "swift-SpeechAnalyzer-Framework-Expert" / "SKILL.md"
            contract.parent.mkdir(parents=True)
            contract.write_text("description: test\n", encoding="utf-8")
            assay = {"state": "instruction_ready", "instruction_ready": True, "ready": True}
            packet = {
                "kind": "atomic",
                "contract_ref": "skills/swift-SpeechAnalyzer-Framework-Expert/SKILL.md",
            }
            self.assertTrue(evidence_capability_selector._source_compatible(root, packet, assay))
            packet["contract_ref"] = "../outside/SKILL.md"
            self.assertFalse(evidence_capability_selector._source_compatible(root, packet, assay))

    def test_omp_preview_resolves_mixed_case_registry_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry_dir = root / "registry"
            registry_dir.mkdir()
            package = root / "skills" / "swift-SpeechAnalyzer-Framework-Expert"
            package.mkdir(parents=True)
            (package / "SKILL.md").write_text(
                "---\nname: swift-speechanalyzer-framework-expert\ndescription: Native OMP description.\n---\n",
                encoding="utf-8",
            )
            (registry_dir / "skills.json").write_text(json.dumps({"entries": [{
                "id": "swift-speechanalyzer-framework-expert",
                "maturity": "active",
                "path": "skills/swift-SpeechAnalyzer-Framework-Expert",
                "entrypoint": "skills/swift-SpeechAnalyzer-Framework-Expert/SKILL.md",
            }]}), encoding="utf-8")
            (registry_dir / "combo-skills.json").write_text(json.dumps({"entries": [], "archived_entries": []}), encoding="utf-8")
            (registry_dir / "mega-skills.json").write_text(json.dumps({"entries": []}), encoding="utf-8")
            with patch.multiple(
                sync_runtime_skills,
                ROOT=root,
                REGISTRY_DIR=registry_dir,
                SKILLS_DIR=root / "skills",
                COMBOS_DIR=root / "combo-skills",
                MEGAS_DIR=root / "mega-skills",
            ):
                result = sync_runtime_skills.sync_omp_skills(
                    root / "runtime",
                    selection={
                        "atomic": ("swift-speechanalyzer-framework-expert",),
                        "compound": (),
                        "mega": (),
                    },
                    apply=False,
                )
            item = result["items"][0]
            self.assertEqual(item["status"], "planned")
            self.assertEqual(Path(item["source"]), package)

    def test_omp_preview_blocks_candidate_registry_entry(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry_dir = root / "registry"
            registry_dir.mkdir()
            package = root / "skills" / "_arc" / "candidate-skill"
            package.mkdir(parents=True)
            (package / "SKILL.md").write_text(
                "---\nname: candidate-skill\ndescription: Candidate only.\n---\n",
                encoding="utf-8",
            )
            (registry_dir / "skills.json").write_text(json.dumps({"entries": [{
                "id": "candidate-skill",
                "maturity": "candidate",
                "path": "skills/_arc/candidate-skill",
                "entrypoint": "skills/_arc/candidate-skill/SKILL.md",
            }]}), encoding="utf-8")
            (registry_dir / "combo-skills.json").write_text(json.dumps({"entries": [], "archived_entries": []}), encoding="utf-8")
            (registry_dir / "mega-skills.json").write_text(json.dumps({"entries": []}), encoding="utf-8")
            with patch.multiple(
                sync_runtime_skills,
                ROOT=root,
                REGISTRY_DIR=registry_dir,
                SKILLS_DIR=root / "skills",
                COMBOS_DIR=root / "combo-skills",
                MEGAS_DIR=root / "mega-skills",
            ):
                result = sync_runtime_skills.sync_omp_skills(
                    root / "runtime",
                    selection={"atomic": ("candidate-skill",), "compound": (), "mega": ()},
                    apply=False,
                )
            self.assertEqual(result["items"][0]["status"], "not_ready")
            self.assertFalse((root / "runtime" / "candidate-skill").exists())

    def test_legacy_sync_skips_archived_and_removes_only_exact_generated_adapter(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry_dir = root / "registry"
            registry_dir.mkdir()
            combo_root = root / "combo-skills"
            active = combo_root / "active-combo"
            archived = combo_root / "genius-engineer"
            modified = combo_root / "modified-legacy"
            for directory in (active, archived, modified):
                directory.mkdir(parents=True)
                (directory / "COMBO.md").write_text(f"# {directory.name}\n", encoding="utf-8")
            entries = [{
                "id": "active-combo",
                "maturity": "active",
                "path": "combo-skills/active-combo",
                "entrypoint": "combo-skills/active-combo/COMBO.md",
            }]
            archived_entries = [
                archived_entry("genius-engineer"),
                archived_entry("modified-legacy"),
            ]
            candidate_skill = root / "skills" / "_arc" / "candidate-skill"
            candidate_skill.mkdir(parents=True)
            (candidate_skill / "SKILL.md").write_text(
                "---\nname: candidate-skill\ndescription: candidate only\n---\n", encoding="utf-8"
            )
            candidate_mega = root / "mega-skills" / "candidate-mega"
            candidate_mega.mkdir(parents=True)
            (candidate_mega / "MEGA.md").write_text("# Candidate Mega\n", encoding="utf-8")
            (registry_dir / "skills.json").write_text(json.dumps({"entries": [{
                "id": "candidate-skill", "maturity": "candidate",
                "path": "skills/_arc/candidate-skill",
                "entrypoint": "skills/_arc/candidate-skill/SKILL.md",
            }]}), encoding="utf-8")
            (registry_dir / "mega-skills.json").write_text(json.dumps({"entries": [{
                "id": "candidate-mega", "maturity": "candidate",
                "path": "mega-skills/candidate-mega",
                "entrypoint": "mega-skills/candidate-mega/MEGA.md",
            }]}), encoding="utf-8")
            (registry_dir / "combo-skills.json").write_text(
                json.dumps({"entries": entries, "archived_entries": archived_entries}),
                encoding="utf-8",
            )
            runtime = root / "runtime"
            generated = runtime / "genius-engineer"
            generated.mkdir(parents=True)
            (generated / "COMBO.md").symlink_to(archived / "COMBO.md")
            (generated / "SKILL.md").write_text(
                sync_runtime_skills.render_adapter(archived / "COMBO.md", "genius-engineer", "Combo Skill"),
                encoding="utf-8",
            )
            user_target = runtime / "modified-legacy"
            user_target.mkdir()
            (user_target / "COMBO.md").write_text((modified / "COMBO.md").read_text(encoding="utf-8"), encoding="utf-8")
            (user_target / "SKILL.md").write_text("user-modified adapter\n", encoding="utf-8")
            (user_target / "operator-notes.txt").write_text("preserve this\n", encoding="utf-8")

            (root / "skills").mkdir(exist_ok=True)
            (root / "mega-skills").mkdir(exist_ok=True)
            with patch.multiple(
                sync_runtime_skills,
                ROOT=root,
                REGISTRY_DIR=registry_dir,
                SKILLS_DIR=root / "skills",
                COMBOS_DIR=combo_root,
                MEGAS_DIR=root / "mega-skills",
                RUNTIMES={"test": runtime},
            ):
                sync_runtime_skills.sync_all()

            self.assertTrue((runtime / "active-combo" / "SKILL.md").is_file())
            self.assertFalse(generated.exists())
            self.assertFalse((runtime / "candidate-skill").exists())
            self.assertFalse((runtime / "candidate-mega").exists())
            self.assertTrue((user_target / "operator-notes.txt").is_file())
            self.assertEqual((user_target / "SKILL.md").read_text(encoding="utf-8"), "user-modified adapter\n")


if __name__ == "__main__":
    unittest.main()
