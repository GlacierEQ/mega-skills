#!/usr/bin/env python3
"""Static analyzer for Nuxt 4 applications.

Reads ``nuxt.config.ts``/``nuxt.config.js`` and the ``app/`` directory of a
Nuxt project and reports:

* SSR/CSR mismatches (global ``ssr: false`` against ``routeRules``, head
  metadata or prerendered routes, per-route ``ssr: false`` against pages that
  fetch data, unguarded browser globals in ``<script setup>``)
* pages that need route middleware but declare none, and middleware nothing
  references
* ``v-for`` loops without a ``:key``
* pages that define no head metadata (``useHead``/``useSeoMeta``)
* client-side modules importing server-only modules (``nuxt/server``,
  ``~/server/*``)
* Nitro preset gaps (unknown preset, static preset with SSR pages, edge
  preset with a filesystem storage driver, serverless preset with
  ``swr``/``isr`` rules and no cache storage)

The output is one JSON object on stdout.  The analyzer is read-only: it never
writes to disk, never touches the network and is deterministic for a given
tree.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

CONFIG_NAMES = (
    "nuxt.config.ts",
    "nuxt.config.mts",
    "nuxt.config.cts",
    "nuxt.config.js",
    "nuxt.config.mjs",
    "nuxt.config.cjs",
)

SKIP_DIRS = {
    "node_modules",
    ".nuxt",
    ".output",
    ".nitro",
    ".git",
    ".cache",
    ".turbo",
    "coverage",
    "dist",
}

PROTECTED_DIRS = {
    "admin",
    "account",
    "billing",
    "dashboard",
    "private",
    "profile",
    "settings",
}

STATIC_PRESETS = {
    "static",
    "netlify-static",
    "vercel-static",
    "cloudflare-pages-static",
    "azure-static",
    "aws-amplify-static",
}

EDGE_PRESETS = {
    "cloudflare-module",
    "cloudflare-pages",
    "vercel-edge",
    "netlify-edge",
    "deno",
    "deno-deploy",
    "bun",
    "service-worker",
}

SERVERLESS_PRESETS = {
    "vercel",
    "netlify",
    "aws-lambda",
    "azure",
    "firebase",
    "gcp-cloud-function",
}

KNOWN_PRESETS = STATIC_PRESETS | EDGE_PRESETS | SERVERLESS_PRESETS | {
    "node",
    "node-server",
    "node-cluster",
    "node-listener",
    "digital-ocean",
    "heroku",
    "render",
    "preview",
    "nitro-dev",
    "nitro-prerender",
}

GUARD_CALLS = {"onMounted", "onBeforeMount", "onActivated"}

BROWSER_GLOBAL_RE = re.compile(r"\b(window|document|localStorage|sessionStorage|navigator)\s*\.")
IMPORT_RE = re.compile(r"""(?:\bfrom\s*|\bimport\s*\(?\s*|\brequire\s*\(\s*)['"]([^'"]+)['"]""")
SERVER_SPEC_RE = re.compile(
    r"^(?:nuxt/server|#server|~~?/server(?:/|$)|@/server(?:/|$)|/server(?:/|$))"
)
HEAD_RE = re.compile(r"\b(useHead|useSeoMeta|useSchemaOrg)\s*\(")
DATA_RE = re.compile(r"\b(useFetch|useAsyncData|useLazyFetch|useLazyAsyncData)\s*\(")
KEY_RE = re.compile(r"(?::|v-bind:)key\s*=|(?<![\w:-])key\s*=")
MIDDLEWARE_RE = re.compile(r"\bmiddleware\s*:\s*(\[[^\]]*\]|['\"][^'\"]*['\"])")
SCRIPT_RE = re.compile(r"<script([^>]*)>(.*?)</script>", re.S)
DEFINE_PAGE_META_RE = re.compile(r"definePageMeta\s*\(\s*\{")
ROUTE_PARAM_RE = re.compile(r"\[[^\]]+\]")


class AnalysisError(Exception):
    """Raised when the requested tree cannot be analyzed at all."""


# --------------------------------------------------------------------------
# text helpers
# --------------------------------------------------------------------------
def blank_comments(src: str) -> str:
    """Replace comments with spaces, preserving length and line structure."""
    out = list(src)
    i, n = 0, len(src)
    quote = None
    while i < n:
        c = src[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = None
            i += 1
            continue
        if c in "\"'`":
            quote = c
            i += 1
            continue
        if c == "/" and i + 1 < n and src[i + 1] == "/":
            while i < n and src[i] != "\n":
                out[i] = " "
                i += 1
            continue
        if c == "/" and i + 1 < n and src[i + 1] == "*":
            out[i] = out[i + 1] = " "
            i += 2
            while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                if src[i] != "\n":
                    out[i] = " "
                i += 1
            if i + 1 < n:
                out[i] = out[i + 1] = " "
                i += 2
            continue
        i += 1
    return "".join(out)


def match_brace(src: str, open_idx: int) -> int:
    """Index of the ``}`` matching the ``{`` at *open_idx*, or -1."""
    depth = 0
    quote = None
    i, n = open_idx, len(src)
    while i < n:
        c = src[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = None
        elif c in "\"'`":
            quote = c
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def top_level_entries(body: str) -> dict:
    """Parse ``key: value`` pairs that sit at brace depth 0 of *body*."""
    entries: dict = {}
    depth = 0
    quote = None
    i, n = 0, len(body)
    key_re = re.compile(r"['\"]?([A-Za-z_$][\w$]*)['\"]?\s*:")
    while i < n:
        c = body[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = None
            i += 1
            continue
        if c in "\"'`":
            quote = c
            i += 1
            continue
        if c in "{[(":
            depth += 1
            i += 1
            continue
        if c in "}])":
            depth -= 1
            i += 1
            continue
        if depth == 0 and (i == 0 or not (body[i - 1].isalnum() or body[i - 1] in "_$")):
            m = key_re.match(body, i)
            if m:
                vstart = m.end()
                j, d, q2 = vstart, 0, None
                while j < n:
                    ch = body[j]
                    if q2:
                        if ch == "\\":
                            j += 2
                            continue
                        if ch == q2:
                            q2 = None
                    elif ch in "\"'`":
                        q2 = ch
                    elif ch in "{[(":
                        d += 1
                    elif ch in "}])":
                        d -= 1
                    elif ch == "," and d == 0:
                        break
                    j += 1
                entries[m.group(1)] = body[vstart:j].strip()
                i = j + 1
                continue
        i += 1
    return entries


def block_body(value: str):
    """Inner text of an object literal value, or None."""
    value = value.strip()
    if not value.startswith("{"):
        return None
    close = match_brace(value, 0)
    if close < 0:
        return None
    return value[1:close]


def unquote(value: str) -> str:
    value = (value or "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'`":
        return value[1:-1]
    return value


def line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def parse_route_rules(value: str) -> dict:
    inner = block_body(value)
    if inner is None:
        return {}
    rules = {}
    for m in re.finditer(r"""['"]([^'"]+)['"]\s*:\s*\{""", inner):
        open_idx = m.end() - 1
        close = match_brace(inner, open_idx)
        if close < 0:
            continue
        rules[m.group(1)] = top_level_entries(inner[open_idx + 1:close])
    return rules


def rule_matches(rule_path: str, route: str) -> bool:
    pattern = re.escape(rule_path)
    pattern = pattern.replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
    pattern = ROUTE_PARAM_RE.sub("[^/]+", pattern)
    return re.fullmatch(pattern, route) is not None


def route_of(page: Path, pages_dir: Path) -> str:
    rel = page.relative_to(pages_dir).as_posix()
    if rel.endswith(".vue"):
        rel = rel[:-4]
    parts = [p for p in rel.split("/") if p]
    if parts and parts[-1] == "index":
        parts.pop()
    return "/" + "/".join(parts) if parts else "/"


def guard_mask(src: str) -> bytearray:
    """1 for every character inside an onMounted/onBeforeMount callback."""
    mask = bytearray(len(src))
    stack: list = []
    guarded = 0
    for i, c in enumerate(src):
        if c == "(":
            j = i - 1
            while j >= 0 and (src[j].isalnum() or src[j] in "_$."):
                j -= 1
            name = src[j + 1:i]
            is_guard = name in GUARD_CALLS
            stack.append(is_guard)
            if is_guard:
                guarded += 1
        elif c == ")":
            if stack:
                if stack.pop():
                    guarded = max(0, guarded - 1)
        if guarded:
            mask[i] = 1
    return mask


def iter_tags(text: str):
    """Yield (name, body, line) for every HTML/Vue start tag in *text*."""
    i, n = 0, len(text)
    while i < n:
        i = text.find("<", i)
        if i < 0:
            return
        if text.startswith("<!--", i):
            end = text.find("-->", i)
            i = n if end < 0 else end + 3
            continue
        j = i + 1
        if j < n and text[j] == "/":
            i = j + 1
            continue
        while j < n and (text[j].isalnum() or text[j] in ":-_."):
            j += 1
        name = text[i + 1:j]
        if not name or not name[0].isalpha():
            i += 1
            continue
        k, quote = j, None
        while k < n:
            ch = text[k]
            if quote:
                if ch == quote:
                    quote = None
            elif ch in "\"'":
                quote = ch
            elif ch == ">":
                break
            k += 1
        yield name, text[j:k], line_of(text, i)
        i = k + 1


def blank_scripts(text: str) -> str:
    """Blank <script> bodies so template scans do not match script strings."""
    out = list(text)
    for m in SCRIPT_RE.finditer(text):
        for idx in range(m.start(2), m.end(2)):
            if out[idx] != "\n":
                out[idx] = " "
    return "".join(out)


def script_blocks(text: str):
    for m in SCRIPT_RE.finditer(text):
        yield m.start(2), m.group(1), m.group(2)


def rel_posix(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def walk_files(base: Path):
    if not base.is_dir():
        return
    for path in sorted(base.rglob("*"), key=lambda p: p.as_posix()):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.is_file() and path.suffix in {".vue", ".ts", ".js", ".mjs", ".mts"}:
            yield path


# --------------------------------------------------------------------------
# checks
# --------------------------------------------------------------------------
class Analyzer:
    def __init__(self, root: Path):
        self.root = root
        self.findings: list = []
        self.checks: dict = {}
        self.files_scanned = 0
        self.config_path = None
        self.config_error = False
        self.entries: dict = {}
        self.route_rules: dict = {}
        self.nitro: dict = {}
        self.preset = None
        self.pages: list = []
        self.middleware: dict = {}
        self.app_dir = None

    # -- plumbing ---------------------------------------------------------
    def add(self, check, severity, file, line, message):
        self.findings.append(
            {
                "check": check,
                "severity": severity,
                "file": file,
                "line": line,
                "message": message,
            }
        )

    def status(self, check, found):
        self.checks[check] = "findings" if found else "ok"

    def read(self, path: Path) -> str:
        self.files_scanned += 1
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise AnalysisError(f"cannot read {rel_posix(path, self.root)}: {exc}") from exc

    # -- discovery --------------------------------------------------------
    def locate(self):
        for name in CONFIG_NAMES:
            candidate = self.root / name
            if candidate.is_file():
                self.config_path = candidate
                break
        app = self.root / "app"
        if app.is_dir():
            self.app_dir = app
        else:
            src_dir = unquote(self.entries.get("srcDir", "")) if self.entries else ""
            self.app_dir = self.root / src_dir if src_dir else self.root
        pages = self.app_dir / "pages"
        self.pages = sorted(p for p in pages.rglob("*.vue")) if pages.is_dir() else []
        mw = self.app_dir / "middleware"
        if mw.is_dir():
            for path in sorted(mw.iterdir()):
                if path.suffix in {".ts", ".js", ".mjs"}:
                    self.middleware[path.stem.replace(".global", "")] = path

    def load_config(self):
        if self.config_path is None:
            self.add(
                "config_missing",
                "error",
                ".",
                1,
                "no nuxt.config.ts/js found in the project root",
            )
            self.status("config_missing", True)
            return
        raw = self.read(self.config_path)
        src = blank_comments(raw)
        open_idx = -1
        m = re.search(r"defineNuxtConfig\s*\(", src)
        if m:
            open_idx = src.find("{", m.end())
        if open_idx >= 0 and match_brace(src, open_idx) < 0:
            self.config_error = True
            self.add(
                "config_unbalanced_braces",
                "error",
                rel_posix(self.config_path, self.root),
                line_of(src, open_idx),
                "nuxt.config object literal is never closed; keys after it are ignored",
            )
            self.status("config_unbalanced_braces", True)
            body = src
        elif open_idx >= 0:
            body = src[open_idx + 1:match_brace(src, open_idx)]
        else:
            body = src
        self.entries = top_level_entries(body)
        self.route_rules = parse_route_rules(self.entries.get("routeRules", ""))
        nitro_raw = block_body(self.entries.get("nitro", "")) or ""
        self.nitro = top_level_entries(nitro_raw)
        self.preset = unquote(self.nitro.get("preset", "")) or None

    # -- checks -----------------------------------------------------------
    def check_ssr(self):
        found = False
        ssr_raw = unquote(self.entries.get("ssr", ""))
        ssr_disabled = ssr_raw == "false"
        if ssr_disabled:
            for rule, opts in sorted(self.route_rules.items()):
                if unquote(opts.get("ssr", "")) == "true":
                    found = True
                    self.add(
                        "ssr_route_rule_conflict",
                        "error",
                        rel_posix(self.config_path, self.root),
                        1,
                        f"global ssr is false but route rule {rule} sets ssr: true",
                    )
                if unquote(opts.get("prerender", "")) == "true":
                    found = True
                    self.add(
                        "ssr_prerender_conflict",
                        "error",
                        rel_posix(self.config_path, self.root),
                        1,
                        f"global ssr is false but route rule {rule} sets prerender: true; "
                        "the prerendered HTML has no rendered body",
                    )
        for page in self.pages:
            text = self.read(page)
            rel = rel_posix(page, self.root)
            for start, attrs, body in script_blocks(text):
                if "setup" not in attrs:
                    continue
                if ssr_disabled and HEAD_RE.search(body):
                    found = True
                    self.add(
                        "ssr_disabled_head",
                        "warning",
                        rel,
                        line_of(text, start + HEAD_RE.search(body).start()),
                        "ssr is disabled globally but the page sets head metadata; "
                        "bots and link previews receive no title",
                    )
                if not ssr_disabled:
                    masked = blank_comments(body)
                    mask = guard_mask(masked)
                    for m in BROWSER_GLOBAL_RE.finditer(masked):
                        if mask[m.start()]:
                            continue
                        if masked[max(0, m.start() - 8):m.start()].endswith("typeof "):
                            continue
                        found = True
                        self.add(
                            "ssr_unsafe_browser_api",
                            "error",
                            rel,
                            line_of(text, start + m.start()),
                            f"{m.group(1)} is read during setup with SSR enabled; "
                            "move it into onMounted or a .client component",
                        )
            route = route_of(page, self.app_dir / "pages")
            if not ssr_disabled:
                for rule, opts in sorted(self.route_rules.items()):
                    if unquote(opts.get("ssr", "")) != "false":
                        continue
                    if not rule_matches(rule, route):
                        continue
                    dm = DATA_RE.search(text)
                    if dm:
                        found = True
                        self.add(
                            "ssr_route_data_mismatch",
                            "warning",
                            rel,
                            line_of(text, dm.start()),
                            f"route rule {rule} disables SSR but the page loads data with "
                            f"{dm.group(1)}; the payload resolves only after hydration",
                        )
        self.status("ssr_csr", found)

    def check_middleware(self):
        found = False
        if not self.pages:
            self.status("route_middleware", False)
            return
        referenced = set()
        for page in self.pages:
            text = self.read(page)
            rel = rel_posix(page, self.root)
            route = route_of(page, self.app_dir / "pages")
            declared = set()
            m = DEFINE_PAGE_META_RE.search(text)
            if m:
                close = match_brace(text, m.end() - 1)
                meta = text[m.end():close if close > 0 else len(text)]
                for hit in MIDDLEWARE_RE.finditer(meta):
                    for name in re.findall(r"['\"]([^'\"]+)['\"]", hit.group(1)):
                        declared.add(name)
            referenced |= declared
            parts = [p for p in route.strip("/").split("/") if p]
            if parts and parts[0] in PROTECTED_DIRS and not declared:
                found = True
                self.add(
                    "missing_route_middleware",
                    "warning",
                    rel,
                    1,
                    f"route {route} sits in a protected area but declares no "
                    "definePageMeta middleware",
                )
        for name, path in sorted(self.middleware.items()):
            if name not in referenced and not path.name.endswith(".global.ts") \
                    and not path.name.endswith(".global.js"):
                found = True
                self.add(
                    "unused_route_middleware",
                    "info",
                    rel_posix(path, self.root),
                    1,
                    f"middleware '{name}' is not global and no page references it",
                )
        self.status("route_middleware", found)

    def check_templates(self):
        found = False
        for path in sorted(self.root.joinpath(self.app_dir.relative_to(self.root)).rglob("*.vue")) \
                if self.app_dir != self.root else []:
            pass
        base = self.app_dir
        for path in sorted(base.rglob("*.vue"), key=lambda p: p.as_posix()):
            if any(part in SKIP_DIRS for part in path.parts):
                continue
            text = self.read(path)
            rel = rel_posix(path, self.root)
            template = blank_scripts(text)
            for name, body, line in iter_tags(template):
                if "v-for" not in body:
                    continue
                if KEY_RE.search(body):
                    continue
                found = True
                self.add(
                    "unkeyed_v_for",
                    "warning",
                    rel,
                    line,
                    f"<{name}> renders a v-for list without :key; the DOM is reused "
                    "incorrectly when the list reorders",
                )
            if path in self.pages:
                has_head = bool(HEAD_RE.search(text))
                m = DEFINE_PAGE_META_RE.search(text)
                if m:
                    close = match_brace(text, m.end() - 1)
                    meta = text[m.end():close if close > 0 else len(text)]
                    has_head = has_head or bool(re.search(r"\bhead\s*:", meta))
                if not has_head:
                    found = True
                    self.add(
                        "missing_head_metadata",
                        "warning",
                        rel,
                        1,
                        "page defines no useHead/useSeoMeta metadata; the title and "
                        "description fall back to the app-wide defaults",
                    )
        self.status("unkeyed_v_for", any(f["check"] == "unkeyed_v_for" for f in self.findings))
        self.status("head_metadata", any(f["check"] == "missing_head_metadata" for f in self.findings))
        if not found:
            self.checks.setdefault("unkeyed_v_for", "ok")

    def check_client_server_imports(self):
        found = False
        base = self.app_dir
        for path in sorted(base.rglob("*"), key=lambda p: p.as_posix()):
            if any(part in SKIP_DIRS for part in path.parts):
                continue
            if not path.is_file() or path.suffix not in {".ts", ".js", ".mjs", ".mts", ".vue"}:
                continue
            if path.name.endswith((".server.ts", ".server.js", ".server.vue")):
                continue
            text = self.read(path)
            rel = rel_posix(path, self.root)
            for m in IMPORT_RE.finditer(blank_comments(text)):
                spec = m.group(1)
                server = bool(SERVER_SPEC_RE.match(spec))
                if not server and spec.startswith("."):
                    resolved = (path.parent / spec).resolve()
                    try:
                        within = resolved.relative_to(self.root.resolve()).as_posix()
                    except ValueError:
                        within = ""
                    server = within.startswith("server/")
                if not server:
                    continue
                found = True
                self.add(
                    "client_server_import",
                    "error",
                    rel,
                    line_of(text, m.start()),
                    f"client module imports server-only module '{spec}'; move the call "
                    "behind a server route or a .server handler",
                )
        self.status("client_server_imports", found)

    def check_nitro(self):
        found = False
        if self.config_path is None:
            self.status("nitro_preset", False)
            return
        cfg = rel_posix(self.config_path, self.root)
        if self.preset and self.preset not in KNOWN_PRESETS:
            found = True
            self.add(
                "nitro_preset_unknown",
                "error",
                cfg,
                1,
                f"nitro preset '{self.preset}' is not a Nitro preset; the build fails "
                "or silently falls back to the default output",
            )
        nitro_raw = block_body(self.entries.get("nitro", "")) or ""
        if self.preset in STATIC_PRESETS and self.pages:
            prerender = block_body(self.nitro.get("prerender", "")) or ""
            has_prerender = bool(
                re.search(r"\b(crawlLinks|routes|enabled)\s*:", prerender)
            ) or any(
                unquote(opts.get("prerender", "")) == "true"
                for opts in self.route_rules.values()
            )
            if not has_prerender:
                found = True
                self.add(
                    "nitro_static_ssr_gap",
                    "error",
                    cfg,
                    1,
                    f"static preset '{self.preset}' with {len(self.pages)} SSR page(s) and "
                    "no prerender config; the static output cannot serve them",
                )
        if self.preset in EDGE_PRESETS and re.search(r"driver\s*:\s*['\"]fs", nitro_raw):
            found = True
            self.add(
                "nitro_edge_fs_storage",
                "error",
                cfg,
                1,
                f"edge preset '{self.preset}' with a filesystem storage driver; "
                "fs is unavailable at the edge runtime",
            )
        if self.preset in SERVERLESS_PRESETS and not self.nitro.get("storage"):
            cached = [
                rule
                for rule, opts in sorted(self.route_rules.items())
                if unquote(opts.get("swr", "")) or unquote(opts.get("isr", ""))
            ]
            if cached:
                found = True
                self.add(
                    "nitro_cache_storage_gap",
                    "info",
                    cfg,
                    1,
                    f"serverless preset '{self.preset}' with swr/isr rules {cached} and no "
                    "nitro.storage cache; responses are recomputed per request",
                )
        self.status("nitro_preset", found)

    # -- driver -----------------------------------------------------------
    def run(self) -> dict:
        self.locate()
        self.load_config()
        if self.config_path is not None:
            self.preset = unquote(self.nitro.get("preset", "")) or None
        self.check_ssr()
        self.check_middleware()
        self.check_templates()
        self.check_client_server_imports()
        self.check_nitro()
        self.findings.sort(key=lambda f: (f["file"], f["line"], f["check"], f["message"]))
        severities = [f["severity"] for f in self.findings]
        return {
            "root": self.root.as_posix(),
            "config": rel_posix(self.config_path, self.root) if self.config_path else None,
            "app_dir": rel_posix(self.app_dir, self.root) if self.app_dir else None,
            "preset": self.preset,
            "ssr": None if "ssr" not in self.entries else unquote(self.entries["ssr"]),
            "summary": {
                "files_scanned": self.files_scanned,
                "pages": len(self.pages),
                "middleware": len(self.middleware),
                "route_rules": len(self.route_rules),
                "findings": len(self.findings),
                "errors": severities.count("error"),
                "warnings": severities.count("warning"),
                "info": severities.count("info"),
            },
            "checks": {k: self.checks.get(k, "ok") for k in sorted(self.checks)},
            "findings": self.findings,
            "ok": "error" not in severities,
        }


def render_text(payload: dict) -> str:
    lines = [
        f"nuxt_analyze: {payload['root']}",
        f"config: {payload['config']}  app: {payload['app_dir']}  preset: {payload['preset']}",
        "summary: {files_scanned} files, {pages} pages, {findings} findings "
        "({errors} error, {warnings} warning, {info} info)".format(**payload["summary"]),
    ]
    for finding in payload["findings"]:
        lines.append(
            f"  [{finding['severity']}] {finding['check']} {finding['file']}:"
            f"{finding['line']} {finding['message']}"
        )
    if not payload["findings"]:
        lines.append("  no findings")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="nuxt_analyze.py",
        description="Analyze a Nuxt 4 app for SSR/CSR, middleware, template, "
        "metadata, import-boundary and Nitro preset problems.",
    )
    parser.add_argument("--root", default=".", help="project root to analyze (default: .)")
    parser.add_argument("--json", action="store_true", help="emit one JSON object")
    parser.add_argument(
        "--fail-on",
        choices=("none", "warning", "error"),
        default="none",
        help="exit 1 when a finding at or above this severity exists (default: none)",
    )
    args = parser.parse_args(argv)

    root = Path(args.root)
    try:
        if not root.exists():
            raise AnalysisError(f"root does not exist: {args.root}")
        if not root.is_dir():
            raise AnalysisError(f"root is not a directory: {args.root}")
        payload = Analyzer(root).run()
    except AnalysisError as exc:
        payload = {
            "root": root.as_posix(),
            "config": None,
            "app_dir": None,
            "summary": {
                "files_scanned": 0,
                "pages": 0,
                "middleware": 0,
                "route_rules": 0,
                "findings": 0,
                "errors": 0,
                "warnings": 0,
                "info": 0,
            },
            "checks": {},
            "findings": [],
            "ok": False,
            "error": str(exc),
        }
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(f"nuxt_analyze: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        sys.stdout.write(render_text(payload))

    if args.fail_on == "error" and payload["summary"]["errors"]:
        return 1
    if args.fail_on == "warning" and (payload["summary"]["errors"] + payload["summary"]["warnings"]):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())