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


if __name__ == "__main__":
    unittest.main()
