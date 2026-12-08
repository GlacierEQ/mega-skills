from __future__ import annotations

import unittest
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.supermemory_v5_contract import build_search_request


class SupermemoryV5ContractTests(unittest.TestCase):
    def test_namespace_scoped_search_contract(self):
        url, payload = build_search_request("glaciereq_operator", "recover R110")
        self.assertEqual(
            url,
            "https://api.supermemory.ai/ns/glaciereq_operator/search",
        )
        self.assertEqual(
            payload,
            {"query": "recover R110", "searchMode": "memories", "limit": 10},
        )
        self.assertNotIn("containerTag", payload)
        self.assertNotIn("q", payload)

    def test_namespace_accepts_supported_separators(self):
        url, _ = build_search_request("project:glaciereq-01", "memory")
        self.assertIn("/ns/project:glaciereq-01/search", url)

    def test_namespace_rejects_path_injection(self):
        for namespace in ("../other", "tenant/a", "", "   "):
            with self.subTest(namespace=namespace):
                with self.assertRaises(ValueError):
                    build_search_request(namespace, "memory")

    def test_mcp_consumer_uses_v5_contract_without_legacy_route(self):
        from pathlib import Path

        source = (Path(__file__).resolve().parents[1] / "scripts" / "unified_memory_mcp.py").read_text()
        self.assertIn("from supermemory_v5_contract import build_search_request", source)
        self.assertIn("build_search_request(container_tag, query)", source)
        self.assertIn("session.post(\n            url,\n            json=payload,", source)
        self.assertNotIn("api.supermemory.ai/v4/", source)
        self.assertNotIn('"containerTag": container_tag', source)
        self.assertNotIn('"q": query', source)

    def test_namespace_rejects_values_over_v5_limit(self):
        with self.assertRaises(ValueError):
            build_search_request("n" * 101, "memory")

    def test_consumer_uses_versioned_v5_cache_key(self):
        source = (Path(__file__).resolve().parents[1] / "scripts" / "unified_memory_mcp.py").read_text()
        self.assertIn('cache_key = f"sm:v5:{container_tag}:', source)

    def test_query_must_not_be_blank(self):
        with self.assertRaises(ValueError):
            build_search_request("default", "  ")


if __name__ == "__main__":
    unittest.main()
