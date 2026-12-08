"""Prove OMP skill activation preserves existing profiles and source authority."""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[1] / "scripts" / "sync_runtime_skills.py"
spec = importlib.util.spec_from_file_location("skill_sync", MODULE)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class OmpNativeSyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.canonical = root / "canonical"
        self.skills = self.canonical / "skills"
        self.combos = self.canonical / "combo-skills"
        self.megas = self.canonical / "mega-skills"
        self.registry = self.canonical / "registry"
        self.registry.mkdir(parents=True)
        self.target = root / "omp-profile" / "skills"
        packages = [
            ("atomic", self.skills, "power-skill", "SKILL.md"),
            ("compound", self.combos, "genius-epistemic-engineering", "COMBO.md"),
            ("mega", self.megas, "apex-telecommunications", "MEGA.md"),
            ("mega", self.megas, "candidate-mega", "MEGA.md"),
        ]
        entries = {"atomic": [], "compound": [], "mega": []}
        for layer, base, name, doc in packages:
            directory = base / name
            directory.mkdir(parents=True)
            (directory / doc).write_text(
                (f"---\nname: {name}\ndescription: Mission-specific skill execution\n---\n\n"
                 if doc == "SKILL.md" else "") + f"# {name} authoritative source\n",
                encoding="utf-8",
            )
            layer_dir = {"atomic": "skills", "compound": "combo-skills", "mega": "mega-skills"}[layer]
            entries[layer].append({
                "id": name,
                "maturity": "active",
                "path": f"{layer_dir}/{name}",
                "entrypoint": f"{layer_dir}/{name}/{doc}",
            })
        entries["mega"][-1]["maturity"] = "candidate"
        for filename, layer in [
            ("skills.json", "atomic"),
            ("combo-skills.json", "compound"),
            ("mega-skills.json", "mega"),
        ]:
            payload = {"entries": entries[layer]}
            if layer == "compound":
                payload["archived_entries"] = []
            (self.registry / filename).write_text(json.dumps(payload), encoding="utf-8")
        for name, value in [
            ("ROOT", self.canonical),
            ("REGISTRY_DIR", self.registry),
            ("SKILLS_DIR", self.skills),
            ("COMBOS_DIR", self.combos),
            ("MEGAS_DIR", self.megas),
        ]:
            p = patch.object(mod, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.selection = {"atomic": ["power-skill"], "compound": ["genius-epistemic-engineering"], "mega": ["apex-telecommunications"]}

    def run_sync(self, **kwargs):
        return mod.sync_omp_skills(self.target, selection=self.selection, **kwargs)

    def test_preview_does_not_create_target_or_touch_existing_files(self):
        result = self.run_sync(apply=False)
        self.assertFalse(self.target.exists())
        self.assertEqual([item["status"] for item in result["items"]], ["planned"] * 3)
        self.assertTrue(all(item["sha256"] for item in result["items"]))

    def test_apply_installs_source_link_and_native_compound_mega_adapters(self):
        result = self.run_sync(apply=True)
        self.assertEqual(result["counts"].get("created"), 3)
        self.assertTrue((self.target / "power-skill").is_symlink())
        self.assertEqual((self.target / "power-skill").resolve(), (self.skills / "power-skill").resolve())
        for layer, name, doc in [("compound", "genius-epistemic-engineering", "COMBO.md"), ("mega", "apex-telecommunications", "MEGA.md")]:
            adapter = self.target / name / "SKILL.md"
            self.assertTrue(adapter.is_file())
            self.assertIn(f"name: {name}", adapter.read_text())
            self.assertTrue((self.target / name / doc).is_symlink())

    def test_existing_profile_skill_is_preserved_and_reported_conflict(self):
        existing = self.target / "power-skill"
        existing.mkdir(parents=True)
        (existing / "SKILL.md").write_text("Original operator skill", encoding="utf-8")
        result = self.run_sync(apply=True)
        self.assertEqual((existing / "SKILL.md").read_text(), "Original operator skill")
        self.assertIn("conflict", [item["status"] for item in result["items"]])
        self.assertTrue(result["blocked_preflight"])
        self.assertEqual(result["counts"].get("created", 0), 0)
        self.assertFalse((self.target / "genius-epistemic-engineering").exists())
        self.assertFalse((self.target / "apex-telecommunications").exists())

    def test_conflict_cannot_cause_partial_install(self):
        (self.target / "apex-telecommunications").mkdir(parents=True)
        result = self.run_sync(apply=True)
        self.assertTrue(result["blocked_preflight"])
        self.assertFalse((self.target / "power-skill").exists())
        self.assertFalse((self.target / "genius-epistemic-engineering").exists())

    def test_apply_error_rolls_back_additions_without_touching_preexisting(self):
        neighbor = self.target / "custom" / "SKILL.md"
        neighbor.parent.mkdir(parents=True)
        neighbor.write_text("Operator owned", encoding="utf-8")
        original_symlink_to = Path.symlink_to

        def fails_at_second_layer(path, target, *args, **kwargs):
            if path.name == "COMBO.md":
                raise OSError("simulated disk denial")
            return original_symlink_to(path, target, *args, **kwargs)

        with patch.object(Path, "symlink_to", autospec=True, side_effect=fails_at_second_layer):
            result = self.run_sync(apply=True)
        self.assertTrue(result["verification_failed"])
        self.assertFalse((self.target / "power-skill").exists())
        self.assertFalse((self.target / "genius-epistemic-engineering").exists())
        self.assertFalse((self.target / "apex-telecommunications").exists())
        self.assertEqual(neighbor.read_text(encoding="utf-8"), "Operator owned")
        self.assertGreaterEqual(result["counts"].get("rolled_back", 0), 1)

    def test_readback_rejects_native_skill_drift_and_rolls_back(self):
        real = mod.has_native_omp_description
        checks = {"seen": 0}

        def changed_between_reads(document):
            checks["seen"] += 1
            if checks["seen"] == 3:  # after initial planning and actual write
                return False
            return real(document)

        with patch.object(mod, "has_native_omp_description", side_effect=changed_between_reads):
            result = self.run_sync(apply=True)
        self.assertTrue(result["verification_failed"])
        self.assertFalse((self.target / "power-skill").exists())
        self.assertFalse((self.target / "genius-epistemic-engineering").exists())
        self.assertFalse((self.target / "apex-telecommunications").exists())

    def test_source_changed_during_install_rolls_back_all_additions(self):
        original = Path.symlink_to

        def mutate(path, target, *args, **kwargs):
            if path.name == "power-skill":
                (self.skills / "power-skill" / "SKILL.md").write_text(
                    "---\nname: power-skill\ndescription: Changed during activation\n---\n")
            return original(path, target, *args, **kwargs)

        with patch.object(Path, "symlink_to", autospec=True, side_effect=mutate):
            result = self.run_sync(apply=True)
        self.assertTrue(result["verification_failed"])
        self.assertFalse((self.target / "power-skill").exists())
        self.assertFalse((self.target / "genius-epistemic-engineering").exists())
        self.assertFalse((self.target / "apex-telecommunications").exists())

    def test_corrupted_adapter_readback_rolls_back_owned_bytes(self):
        original = mod.render_adapter
        calls = {"count": 0}

        def corrupt(document, name, kind):
            if name == "genius-epistemic-engineering":
                calls["count"] += 1
                if calls["count"] == 2:
                    return original(document, name, kind) + "UNVERIFIED CHANGE\n"
            return original(document, name, kind)

        with patch.object(mod, "render_adapter", side_effect=corrupt):
            result = self.run_sync(apply=True)
        self.assertTrue(result["verification_failed"])
        self.assertFalse((self.target / "power-skill").exists())
        self.assertFalse((self.target / "genius-epistemic-engineering").exists())
        self.assertFalse((self.target / "apex-telecommunications").exists())

    def test_rollback_does_not_destroy_an_out_of_band_edit(self):
        original = mod.render_adapter
        calls = {"count": 0}

        def concurrent_edit(document, name, kind):
            if name == "genius-epistemic-engineering":
                calls["count"] += 1
                if calls["count"] == 2:
                    (self.target / name / "SKILL.md").write_text(
                        "Changed by another actor after installation")
            return original(document, name, kind)

        with patch.object(mod, "render_adapter", side_effect=concurrent_edit):
            result = self.run_sync(apply=True)
        self.assertTrue(result["verification_failed"])
        self.assertGreater(result["counts"].get("rollback_conflict", 0), 0)
        self.assertEqual(
            (self.target / "genius-epistemic-engineering" / "SKILL.md").read_text(),
            "Changed by another actor after installation")

    def test_idempotence_never_rewrites_identical_adapters(self):
        self.run_sync(apply=True)
        path = self.target / "apex-telecommunications" / "SKILL.md"
        original = path.stat().st_mtime_ns
        second = self.run_sync(apply=True)
        self.assertEqual(second["counts"].get("already_present"), 3)
        self.assertEqual(path.stat().st_mtime_ns, original)

    def test_missing_source_never_manifests_a_fake_skill(self):
        selection = {"atomic": ["missing-skill"], "compound": [], "mega": []}
        result = mod.sync_omp_skills(self.target, selection=selection, apply=True)
        self.assertEqual(result["items"][0]["status"], "missing_source")
        self.assertFalse((self.target / "missing-skill").exists())

    def test_unrelated_profile_entries_survive_apply(self):
        neighbor = self.target / "operator-custom" / "SKILL.md"
        neighbor.parent.mkdir(parents=True)
        neighbor.write_text("Must survive", encoding="utf-8")
        self.run_sync(apply=True)
        self.assertEqual(neighbor.read_text(), "Must survive")

    def test_rejects_path_escape_or_ambiguous_selection(self):
        for name in ["../secrets", "/tmp/foo", "fake/child", "-x", "Bad Name"]:
            with self.subTest(name=name):
                selection = {"atomic": [name], "compound": [], "mega": []}
                with self.assertRaises(ValueError):
                    mod.sync_omp_skills(self.target, selection=selection, apply=False)

    def test_changed_canonical_adapter_is_detected_not_silently_rewritten(self):
        self.run_sync(apply=True)
        (self.combos / "genius-epistemic-engineering" / "COMBO.md").write_text("# revised authority\n")
        after = self.run_sync(apply=True)
        self.assertIn("conflict", [item["status"] for item in after["items"]])
        self.assertIn("authoritative source", (self.target / "genius-epistemic-engineering" / "SKILL.md").read_text())

    def test_other_symlink_is_not_replaced(self):
        foreign = Path(self.temp.name) / "unrelated"
        foreign.mkdir()
        self.target.mkdir(parents=True)
        (self.target / "power-skill").symlink_to(foreign, target_is_directory=True)
        after = self.run_sync(apply=True)
        self.assertEqual((self.target / "power-skill").resolve(), foreign.resolve())
        self.assertIn("conflict", [item["status"] for item in after["items"]])

    def test_atomic_without_native_omp_description_is_reported_instead_of_installed(self):
        (self.skills / "power-skill" / "SKILL.md").write_text("---\nname: power-skill\n---\n\n# content\n")
        result = self.run_sync(apply=True)
        self.assertEqual(result["items"][0]["status"], "invalid_source")
        self.assertFalse((self.target / "power-skill").exists())

    def test_native_multiline_description_is_accepted(self):
        (self.skills / "power-skill" / "SKILL.md").write_text("---\nname: power-skill\ndescription: >\n  Native agent skill in OMP\n---\n# content\n")
        result = self.run_sync(apply=False)
        self.assertEqual(result["items"][0]["status"], "planned")

    def test_apple_desktop_and_ios_intelligence_is_source_linked_without_duplication(self):
        apple = {
            "desktop-commander-overview", "re-apple-bundles",
            "swiftui-patterns", "swift-concurrency-6-2", "xcode-project-setup",
            "mobile-design", "foundation-models-on-device", "ios-icon-gen",
        }
        ids = [name for layer in mod.OMP_POWER_SELECTION.values() for name in layer]
        self.assertTrue(apple.issubset(ids))
        self.assertEqual(len(ids), len(set(ids)))
        self.assertGreaterEqual(len(ids), 31)

    def test_omp_sync_rejects_active_entry_with_null_path_without_crashing(self):
        payload = json.loads((self.registry / "mega-skills.json").read_text(encoding="utf-8"))
        payload["entries"][0]["path"] = None
        (self.registry / "mega-skills.json").write_text(json.dumps(payload), encoding="utf-8")
        selection = {"atomic": [], "compound": [], "mega": ["apex-telecommunications"]}
        result = mod.sync_omp_skills(self.target, selection=selection, apply=False)
        self.assertEqual(result["items"][0]["status"], "not_ready")
        self.assertFalse(self.target.exists())

    def test_candidate_mega_is_excluded_and_blocks_apply(self):
        selection = {"atomic": [], "compound": [], "mega": ["candidate-mega"]}
        preview = mod.sync_omp_skills(self.target, selection=selection, apply=False)
        self.assertEqual(preview["items"][0]["status"], "not_ready")
        result = mod.sync_omp_skills(self.target, selection=selection, apply=True)
        self.assertTrue(result["blocked_preflight"])
        self.assertFalse((self.target / "candidate-mega").exists())

    def test_default_power_coalition_only_uses_active_registry_entries(self):
        root = Path(__file__).resolve().parents[1]
        files = {"atomic": "skills.json", "compound": "combo-skills.json", "mega": "mega-skills.json"}
        for layer, selected in mod.OMP_POWER_SELECTION.items():
            data = json.loads((root / "registry" / files[layer]).read_text(encoding="utf-8"))
            entries = {item["id"]: item for item in data["entries"]}
            for name in selected:
                self.assertIn(name, entries, f"{layer}:{name} must exist in its canonical registry")
                self.assertEqual(entries[name].get("maturity"), "active",
                                 f"{layer}:{name} is not active and must not enter default OMP coalition")

    def test_default_power_coalition_is_not_arbitrarily_skill_capped(self):
        ids = [x for layer in mod.OMP_POWER_SELECTION.values() for x in layer]
        self.assertGreaterEqual(len(ids), 20)
        for name in ["power-skill", "genius-mastery", "strong-smart-routing-kernel", "systematic-debugging", "apex-telecommunications", "glaciereq-macbook-air-expert"]:
            self.assertIn(name, ids)
        for name in ["apex-aspen-grove-bootup", "strong-smart-execution-stack", "cross-cloud-memory-synthesis",
                     "apex-strong-smart-execution-engine", "apex-dev-fork-orchestrator",
                     "apex-orchestrator-mesh", "far-away-party", "apex-self-healing-forge"]:
            self.assertNotIn(name, ids)
        self.assertNotIn("apex-repository-continuity-steward", ids)
        self.assertEqual(len(ids), len(set(ids)))


if __name__ == "__main__":
    unittest.main()
