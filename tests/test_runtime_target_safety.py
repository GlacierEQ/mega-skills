"""Regression tests for runtime destination containment and registry IDs."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import sync_runtime_skills as sync


class RuntimeTargetSafetyTests(unittest.TestCase):
    def test_canonical_id_stays_under_runtime_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "runtime"
            target = sync._runtime_target(root, "safe-skill")
            self.assertEqual(target, root.resolve() / "safe-skill")
            self.assertTrue(target.is_relative_to(root.resolve()))

    def test_path_traversal_ids_are_rejected_before_filesystem_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "runtime"
            outside = Path(directory) / "outside"
            for skill_id in ("../outside", "nested/skill", ".", "a..b"):
                with self.subTest(skill_id=skill_id):
                    with self.assertRaises(ValueError):
                        sync._runtime_target(root, skill_id)
            self.assertFalse(outside.exists())
            self.assertFalse(root.exists())

    def test_layer_registry_rejects_noncanonical_id(self):
        with tempfile.TemporaryDirectory() as directory:
            registry_dir = Path(directory)
            (registry_dir / "skills.json").write_text(
                json.dumps({"entries": [{"id": "../outside"}]}), encoding="utf-8"
            )
            with patch.object(sync, "REGISTRY_DIR", registry_dir):
                with self.assertRaisesRegex(ValueError, "invalid canonical skill ID"):
                    sync._load_layer_registry("skills.json")

    def test_layer_registry_rejects_duplicate_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            registry_dir = Path(directory)
            (registry_dir / "skills.json").write_text(
                json.dumps({"entries": [{"id": "safe-skill"}, {"id": "safe-skill"}]}),
                encoding="utf-8",
            )
            with patch.object(sync, "REGISTRY_DIR", registry_dir):
                with self.assertRaisesRegex(ValueError, "duplicate skill ID"):
                    sync._load_layer_registry("skills.json")


    def test_existing_atomic_runtime_symlink_does_not_fail_containment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "runtime"
            outside = Path(directory) / "canonical-source"
            outside.mkdir()
            root.mkdir()
            (root / "safe-skill").symlink_to(outside, target_is_directory=True)
            target = sync._runtime_target(root, "safe-skill")
            self.assertEqual(target, root.resolve() / "safe-skill")
            self.assertTrue(target.is_symlink())
            self.assertEqual(target.resolve(), outside.resolve())

    def test_create_symlink_is_idempotent_for_existing_canonical_link(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / "runtime"
            source = root / "source"
            source.mkdir()
            runtime.mkdir()
            target = runtime / "safe-skill"
            target.symlink_to(source, target_is_directory=True)
            self.assertEqual(sync.create_symlink(source, sync._runtime_target(runtime, "safe-skill")), "exists")
            self.assertEqual(target.resolve(), source.resolve())


    def test_combo_registry_rejects_duplicate_id_across_active_and_archived(self):
        active = [{"id": "same-skill"}]
        archived = [{"id": "same-skill"}]
        with self.assertRaisesRegex(ValueError, "duplicate skill ID"):
            sync._validate_combo_registry_ids(active, archived)

    def test_combo_registry_rejects_duplicate_id_within_active_entries(self):
        active = [{"id": "same-skill"}, {"id": "same-skill"}]
        with self.assertRaisesRegex(ValueError, "duplicate skill ID"):
            sync._validate_combo_registry_ids(active, [])

    def test_combo_registry_rejects_invalid_archived_id(self):
        with self.assertRaisesRegex(ValueError, "invalid archived_entries skill ID"):
            sync._validate_combo_registry_ids([], [{"id": "../outside"}])


    def test_sync_all_removes_only_owned_candidate_links_and_adapters(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "repo"
            registry = root / "registry"
            skills = root / "skills"
            combos = root / "combo-skills"
            megas = root / "mega-skills"
            runtime = base / "runtime"
            for path in (registry, skills, combos, megas, runtime):
                path.mkdir(parents=True, exist_ok=True)

            def package(layer, name, document_name, archived=False):
                layer_root = {"skills": skills, "combo-skills": combos, "mega-skills": megas}[layer]
                source = layer_root / ("_arc" if archived else "") / name
                source.mkdir(parents=True, exist_ok=True)
                document = source / document_name
                document.write_text(f"# {name} authoritative source\n", encoding="utf-8")
                old_source = layer_root / name
                old_document = old_source / document_name
                return source, document, old_source, old_document

            atomic, atomic_doc, atomic_old, _ = package("skills", "candidate-atomic", "SKILL.md")
            archived_atomic, _, archived_atomic_old, _ = package("skills", "archived-atomic", "SKILL.md", archived=True)
            active_atomic, _, _, _ = package("skills", "active-atomic", "SKILL.md")
            (runtime / "candidate-atomic").symlink_to(atomic, target_is_directory=True)
            (runtime / "archived-atomic").symlink_to(archived_atomic_old, target_is_directory=True)
            (runtime / "active-atomic").symlink_to(active_atomic, target_is_directory=True)
            foreign = base / "foreign"
            foreign.mkdir()
            (runtime / "modified-atomic").symlink_to(foreign, target_is_directory=True)

            combo, combo_doc, combo_old, combo_old_doc = package("combo-skills", "candidate-combo", "COMBO.md")
            archived_combo, archived_combo_doc, archived_combo_old, archived_combo_old_doc = package("combo-skills", "archived-combo", "COMBO.md", archived=True)
            mega, mega_doc, mega_old, mega_old_doc = package("mega-skills", "candidate-mega", "MEGA.md")
            archived_mega, archived_mega_doc, archived_mega_old, archived_mega_old_doc = package("mega-skills", "archived-mega", "MEGA.md", archived=True)

            def adapter(name, document, link_target, kind, modified=False):
                target = runtime / name
                target.mkdir()
                (target / document.name).symlink_to(link_target)
                text = sync.render_adapter(document, name, kind)
                (target / "SKILL.md").write_text(text + ("OPERATOR EDIT\n" if modified else ""), encoding="utf-8")

            adapter("candidate-combo", combo_doc, combo_doc, "Combo Skill")
            adapter("archived-combo", archived_combo_doc, archived_combo_old_doc, "Combo Skill")
            adapter("candidate-mega", mega_doc, mega_doc, "Mega Skill")
            adapter("archived-mega", archived_mega_doc, archived_mega_old_doc, "Mega Skill", modified=True)

            def entry(layer, name, source, document, maturity):
                return {"id": name, "maturity": maturity, "path": f"{layer}/{source.relative_to(root / layer).as_posix()}", "entrypoint": f"{layer}/{document.relative_to(source).as_posix()}" if False else f"{layer}/{source.relative_to(root / layer).as_posix()}/{document.name}"}

            skill_entries = [
                entry("skills", "candidate-atomic", atomic, atomic_doc, "candidate"),
                entry("skills", "archived-atomic", archived_atomic, archived_atomic / "SKILL.md", "candidate"),
                entry("skills", "active-atomic", active_atomic, active_atomic / "SKILL.md", "active"),
            ]
            combo_entries = [
                entry("combo-skills", "candidate-combo", combo, combo_doc, "candidate"),
                entry("combo-skills", "archived-combo", archived_combo, archived_combo_doc, "candidate"),
            ]
            mega_entries = [
                entry("mega-skills", "candidate-mega", mega, mega_doc, "candidate"),
                entry("mega-skills", "archived-mega", archived_mega, archived_mega_doc, "candidate"),
            ]
            (registry / "skills.json").write_text(json.dumps({"entries": skill_entries}), encoding="utf-8")
            (registry / "combo-skills.json").write_text(json.dumps({"entries": combo_entries, "archived_entries": []}), encoding="utf-8")
            (registry / "mega-skills.json").write_text(json.dumps({"entries": mega_entries}), encoding="utf-8")

            patches = [
                patch.object(sync, "ROOT", root),
                patch.object(sync, "REGISTRY_DIR", registry),
                patch.object(sync, "SKILLS_DIR", skills),
                patch.object(sync, "COMBOS_DIR", combos),
                patch.object(sync, "MEGAS_DIR", megas),
                patch.object(sync, "RUNTIMES", {"Test": runtime}),
            ]
            for item in patches:
                item.start()
                self.addCleanup(item.stop)

            sync.sync_all()

            self.assertFalse((runtime / "candidate-atomic").exists())
            self.assertFalse((runtime / "candidate-atomic").is_symlink())
            self.assertFalse((runtime / "archived-atomic").exists())
            self.assertFalse((runtime / "candidate-combo").exists())
            self.assertFalse((runtime / "archived-combo").exists())
            self.assertFalse((runtime / "candidate-mega").exists())
            self.assertTrue((runtime / "archived-mega" / "SKILL.md").exists())
            self.assertIn("OPERATOR EDIT", (runtime / "archived-mega" / "SKILL.md").read_text(encoding="utf-8"))
            self.assertTrue((runtime / "active-atomic").is_symlink())
            self.assertEqual((runtime / "active-atomic").resolve(), active_atomic.resolve())
            self.assertEqual((runtime / "modified-atomic").resolve(), foreign.resolve())


    def test_sync_all_skips_active_rows_with_null_paths_across_layers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            registry = root / "registry"
            registry.mkdir()
            (registry / "skills.json").write_text(
                json.dumps({"entries": [{"id": "null-atomic", "maturity": "active", "path": None}]}),
                encoding="utf-8",
            )
            (registry / "combo-skills.json").write_text(
                json.dumps({"entries": [{"id": "null-combo", "maturity": "active", "path": None}],
                            "archived_entries": []}),
                encoding="utf-8",
            )
            (registry / "mega-skills.json").write_text(
                json.dumps({"entries": [{"id": "null-mega", "maturity": "active", "path": None}]}),
                encoding="utf-8",
            )
            runtime = root / "runtime"
            with patch.object(sync, "ROOT", root), patch.object(sync, "REGISTRY_DIR", registry), \
                 patch.object(sync, "SKILLS_DIR", root / "skills"), \
                 patch.object(sync, "COMBOS_DIR", root / "combo-skills"), \
                 patch.object(sync, "MEGAS_DIR", root / "mega-skills"), \
                 patch.object(sync, "RUNTIMES", {"test": runtime}):
                sync.sync_all()
            self.assertFalse((runtime / "null-atomic").exists())
            self.assertFalse((runtime / "null-combo").exists())
            self.assertFalse((runtime / "null-mega").exists())

if __name__ == "__main__":
    unittest.main()
