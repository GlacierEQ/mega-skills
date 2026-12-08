"""Small, credential-free Supermemory v5 request contract helpers."""

from __future__ import annotations

import re

_NAMESPACE_RE = re.compile(r"^[A-Za-z0-9_:-]{1,100}$")


def build_search_request(namespace: str, query: str) -> tuple[str, dict[str, object]]:
    """Build a v5 namespace-scoped memory search without making a network call."""
    if not isinstance(namespace, str) or not _NAMESPACE_RE.fullmatch(namespace):
        raise ValueError("namespace must be 1-100 characters matching ^[A-Za-z0-9_:-]+$")
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query must be a non-empty string")
    return (
        f"https://api.supermemory.ai/ns/{namespace}/search",
        {"query": query, "searchMode": "memories", "limit": 10},
    )
