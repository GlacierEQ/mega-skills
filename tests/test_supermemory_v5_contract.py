from __future__ import annotations

import unittest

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

    def test_query_must_not_be_blank(self):
        with self.assertRaises(ValueError):
            build_search_request("default", "  ")


if __name__ == "__main__":
    unittest.main()
