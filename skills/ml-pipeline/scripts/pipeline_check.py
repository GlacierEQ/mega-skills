#!/usr/bin/env python3
"""Static reproducibility / leakage audit for an ML pipeline directory.

Reads Python sources, requirement manifests and simple YAML manifests under a
root directory and reports findings, each carrying the file and line where the
problem was observed. Checks performed:

* train/serve skew            -- feature lists or preprocessing that diverge
                                 between training and serving code paths
* missing data validation     -- training loads data but never validates it
* unseeded splits             -- train/test split without a fixed random_state
* target leakage              -- a feature derived from the label column
* missing model registry      -- no registry / stage promotion in the pipeline
* unpinned dependencies       -- requirements entries without an == pin

Output is deterministic: no timestamps, no randomness, findings sorted by
(path, line, check). Exit code is 0 when the audit ran and nothing was found,
1 when findings exist, 2 on a usage/IO error.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys
from pathlib import Path

SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    "env", "dist", "build", ".mypy_cache", ".pytest_cache", ".tox",
    "target", "vendor", ".idea", ".vscode", "site-packages",
}

PY_EXT = ".py"
MANIFEST_NAMES = {
    "requirements.txt", "requirements-dev.txt", "requirements_dev.txt",
    "requirements-prod.txt", "requirements.in", "constraints.txt",
    "pyproject.toml", "Pipfile", "environment.yml", "environment.yaml",
    "setup.py", "setup.cfg",
}
YAML_EXT = {".yaml", ".yml"}

SEED_CALLS = {
    "manual_seed", "manual_seed_all", "seed", "seed_everything",
    "set_seed", "random_seed", "default_rng",
}
SEED_KWARGS = {"seed", "random_state", "random_seed", "generator"}
SPLIT_CALLS = {
    "train_test_split", "train_test_split", "split", "train_val_test_split",
    "kfold_split",
}
SPLIT_KWARGS = {"random_state", "seed", "shuffle"}
VALIDATION_HINTS = (
    "validate", "validation", "expect_", "check_schema", "schema_check",
    "great_expectations", "pandera", "assert_frame", "assert_column",
)
DATA_LOAD_HINTS = (
    "read_csv", "read_parquet", "read_json", "load_dataset", "read_sql",
    "read_table", "load_data", "read_pickle",
)
REGISTRY_HINTS = (
    "model_registry", "registered_model_name", "register_model",
    "mlflow.register", "registry", "stage", "promote", "transition",
    "alias", "set_registered_model", "modelversion", "model_version",
)
LABEL_NAMES = {
    "label", "labels", "target", "targets", "y", "y_train", "y_test",
    "y_true", "y_pred", "class", "classes", "outcome", "response",
    "churn", "fraud", "default", "survived",
}
LABEL_DERIV_HINTS = ("label", "target", "_y", "y_", "outcome", "truth")
NON_FEATURE_NAMES = {
    "id", "index", "unnamed", "row_id", "uuid", "timestamp", "date",
    "created_at", "updated_at",
}

REQ_LINE = re.compile(
    r"^\s*(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)"
    r"\s*(?P<spec>(?:\[[^\]]*\])?\s*===?\s*[^;#\s]+)?"
    r"\s*(?:[;#].*)?$"
)
REQ_NAME_ONLY = re.compile(r"^\s*[A-Za-z0-9][A-Za-z0-9._-]*\s*$")
REQ_OPTIONS = re.compile(r"^\s*-")


def iter_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            yield Path(dirpath) / name


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def rel(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def add(findings: list, check: str, path: str, line: int, detail: str,
        severity: str = "warning") -> None:
    findings.append({
        "check": check,
        "path": path,
        "line": line,
        "severity": severity,
        "detail": detail,
    })


# --------------------------------------------------------------------------
# Python analysis
# --------------------------------------------------------------------------

class PyFacts:
    """Facts extracted from one Python module."""

    def __init__(self, path: str, text: str):
        self.path = path
        self.text = text
        self.lines = text.splitlines()
        self.tree = None
        self.syntax_error = False
        try:
            self.tree = ast.parse(text)
        except SyntaxError:
            self.syntax_error = True
            return
        self.imports = self._imports()
        self.calls = self._calls()
        self.assignments = self._assignments()
        self.has_data_load = self._has_data_load()
        self.has_validation = self._has_validation()
        self.has_registry = self._has_registry()
        self.has_seed = self._has_seed()
        self.splits = self._splits()
        self.features = self._features()
        self.labels = self._labels()

    # -- helpers ----------------------------------------------------------
    def _imports(self) -> set:
        mods = set()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    mods.add(a.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    mods.add(node.module.split(".")[0])
        return mods

    def _calls(self) -> list:
        out = []
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call):
                name = call_name(node.func)
                if name:
                    out.append((name.lower(), node.lineno, node))
        return out

    def _assignments(self) -> dict:
        out = {}
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        out.setdefault(t.id, node.lineno)
                    elif isinstance(t, ast.Subscript):
                        key = subscript_key(t.slice)
                        if key:
                            out.setdefault(key, node.lineno)
            elif isinstance(node, ast.AnnAssign):
                if isinstance(node.target, ast.Name):
                    out.setdefault(node.target.id, node.lineno)
                elif isinstance(node.target, ast.Subscript):
                    key = subscript_key(node.target.slice)
                    if key:
                        out.setdefault(key, node.lineno)
        return out

    def _has_data_load(self) -> bool:
        return any(
            any(h in name for h in DATA_LOAD_HINTS) for name, _, _ in self.calls
        )

    def _has_validation(self) -> bool:
        blob = self.text.lower()
        return any(h in blob for h in VALIDATION_HINTS)

    def _has_registry(self) -> bool:
        blob = self.text.lower()
        return any(h in blob for h in REGISTRY_HINTS)

    def _has_seed(self) -> bool:
        for name, _, node in self.calls:
            if name in {s.lower() for s in SEED_CALLS}:
                return True
            for kw in node.keywords:
                if kw.arg and kw.arg.lower() in SEED_KWARGS:
                    return True
        return False

    def _splits(self) -> list:
        out = []
        for name, line, node in self.calls:
            base = name.rsplit(".", 1)[-1]
            if name not in SPLIT_CALLS and base not in SPLIT_CALLS:
                continue
            if "split" not in name:
                continue
            kws = {kw.arg.lower() for kw in node.keywords if kw.arg}
            if not (kws & SPLIT_KWARGS):
                out.append(line)
        return out

    def _features(self) -> set:
        names = set()
        labels = set()
        for var, line in self.assignments.items():
            low = var.lower()
            if low in LABEL_NAMES:
                labels.add(low)
                continue
            if low in NON_FEATURE_NAMES:
                continue
            if "feature" in low or low in {"x", "x_train", "x_test", "x_val"}:
                names.add(low)
        # collect the column names inside feature-list / X-assignment literals
        for node in ast.walk(self.tree):
            if not isinstance(node, ast.Assign):
                continue
            targets = [t.id.lower() for t in node.targets if isinstance(t, ast.Name)]
            if not any(
                "feature" in t or t in {"x", "x_train", "x_test", "x_val"}
                for t in targets
            ):
                continue
            for elt in self._list_nodes(node.value):
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    names.add(elt.value.lower())
        names -= labels
        for name, _, node in self.calls:
            base = name.rsplit(".", 1)[-1]
            if base in {"get_feature_names", "get_feature_names_out"}:
                names.add("feature_names_out")
        return names

    @staticmethod
    def _list_nodes(node) -> list:
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            return list(node.elts)
        if isinstance(node, ast.Subscript):
            return PyFacts._list_nodes(node.slice)
        return []

    @staticmethod
    def _list_strings(node) -> set:
        out = set()
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            for elt in node.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    out.add(elt.value.lower())
        return out

    def _labels(self) -> set:
        names = set()
        for var, _ in self.assignments.items():
            if var.lower() in LABEL_NAMES:
                names.add(var.lower())
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Subscript):
                key = subscript_key(node.slice)
                if key and key.lower() in LABEL_NAMES:
                    names.add(key.lower())
        for name, _, _ in self.calls:
            base = name.rsplit(".", 1)[-1].lower()
            if base in LABEL_NAMES:
                names.add(base)
        return names


def call_name(func) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        parts = [func.attr]
        cur = func.value
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
        return ".".join(reversed(parts))
    return ""


def subscript_key(node) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return ""


def check_python(facts: PyFacts, findings: list) -> None:
    path = facts.path

    # unseeded splits
    for line in facts.splits:
        add(findings, "unseeded_split", path, line,
            "train/test split without random_state/seed; results are not reproducible",
            "error")

    # target leakage: a feature built from the label column
    for name, line in sorted(facts.assignments.items(), key=lambda kv: kv[1]):
        low = name.lower()
        if low in LABEL_NAMES:
            continue
        derived = any(h in low for h in LABEL_DERIV_HINTS)
        uses_label = False
        if facts.tree is not None:
            for node in ast.walk(facts.tree):
                if isinstance(node, ast.Assign) and line == node.lineno:
                    for sub in ast.walk(node.value):
                        if isinstance(sub, ast.Name) and sub.id.lower() in LABEL_NAMES:
                            uses_label = True
                        if isinstance(sub, ast.Attribute) and sub.attr.lower() in LABEL_NAMES:
                            uses_label = True
                        if isinstance(sub, ast.Subscript):
                            key = subscript_key(sub.slice)
                            if key and key.lower() in LABEL_NAMES:
                                uses_label = True
                    break
        if derived or uses_label:
            add(findings, "target_leakage", path, line,
                f"feature '{name}' is derived from the label column; it will not "
                f"exist at serving time", "error")

    # missing data validation on a training path that loads data
    if facts.has_data_load and not facts.has_validation:
        line = 1
        for name, ln, _ in facts.calls:
            if any(h in name for h in DATA_LOAD_HINTS):
                line = ln
                break
        add(findings, "missing_data_validation", path, line,
            "training data is loaded but no schema/distribution validation is "
            "invoked before fitting", "error")

    # missing model registry / stage promotion
    if facts.has_data_load and not facts.has_registry:
        add(findings, "missing_model_registry", path, 1,
            "training path never registers the model or promotes a registry "
            "stage/version", "warning")


def check_train_serve_skew(pyfiles: list, findings: list) -> None:
    train = [f for f in pyfiles if "train" in f.path.lower()]
    serve = [f for f in pyfiles if any(
        k in f.path.lower() for k in ("serve", "serving", "infer", "predict", "score")
    )]
    if not train or not serve:
        return
    train_feats = set()
    for f in train:
        train_feats |= f.features
    serve_feats = set()
    for f in serve:
        serve_feats |= f.features
    if not train_feats or not serve_feats:
        return
    if train_feats == serve_feats:
        return
    only_train = sorted(train_feats - serve_feats)
    only_serve = sorted(serve_feats - train_feats)
    if only_train:
        f = train[0]
        add(findings, "train_serve_skew", f.path, 1,
            "features present in training but absent from serving: "
            + ", ".join(only_train), "error")
    if only_serve:
        f = serve[0]
        add(findings, "train_serve_skew", f.path, 1,
            "features present in serving but absent from training: "
            + ", ".join(only_serve), "error")


# --------------------------------------------------------------------------
# Dependency manifests
# --------------------------------------------------------------------------

def check_requirements(path: Path, root: Path, findings: list) -> None:
    text = read_text(path)
    for idx, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#") or REQ_OPTIONS.match(line):
            continue
        if line.startswith("-e") or line.startswith("git+"):
            add(findings, "unpinned_dependency", rel(path, root), idx,
                f"dependency '{line}' is not pinned to an exact version", "error")
            continue
        m = REQ_LINE.match(line)
        if not m:
            continue
        spec = (m.group("spec") or "").strip()
        if "==" not in spec:
            shown = line.split("#")[0].strip()
            add(findings, "unpinned_dependency", rel(path, root), idx,
                f"dependency '{shown}' is not pinned with '=='", "error")


def check_pyproject(path: Path, root: Path, findings: list) -> None:
    text = read_text(path)
    in_deps = False
    for idx, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            in_deps = "dependencies" in line or "requires" in line
            continue
        if not in_deps or not line or line.startswith("#"):
            continue
        m = re.match(r'^(?P<name>"[^"]+"|[A-Za-z0-9._-]+)\s*=\s*"(?P<spec>[^"]*)"', line)
        if not m:
            continue
        spec = m.group("spec").strip()
        if spec.startswith(">=") or spec == "" or spec.startswith("^") or spec.startswith("~"):
            name = m.group("name").strip('"')
            add(findings, "unpinned_dependency", rel(path, root), idx,
                f"dependency '{name}' spec '{spec}' is not an exact '==' pin", "error")


def check_pipfile(path: Path, root: Path, findings: list) -> None:
    text = read_text(path)
    in_section = False
    for idx, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            in_section = line == "[packages]" or line == "[dev-packages]"
            continue
        if not in_section or not line or line.startswith("#"):
            continue
        m = re.match(r'^(?P<name>[A-Za-z0-9._-]+)\s*=\s*(?P<val>.+)$', line)
        if not m:
            continue
        val = m.group("val").strip().strip('"').strip("'")
        if not re.match(r"^==\s*[0-9]", val):
            add(findings, "unpinned_dependency", rel(path, root), idx,
                f"dependency '{m.group('name')}' spec '{val}' is not an exact '==' pin",
                "error")


def check_environment(path: Path, root: Path, findings: list) -> None:
    text = read_text(path)
    in_deps = False
    for idx, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("dependencies:"):
            in_deps = True
            continue
        if in_deps and not line.startswith("-"):
            in_deps = False
        if not in_deps or not line.startswith("-"):
            continue
        spec = line.lstrip("-").strip()
        if not spec or spec.startswith("#"):
            continue
        if "pip:" in spec:
            continue
        if "==" not in spec:
            add(findings, "unpinned_dependency", rel(path, root), idx,
                f"conda dependency '{spec}' is not pinned with '=='", "error")


# --------------------------------------------------------------------------
# Driver
# --------------------------------------------------------------------------

def audit(root: Path) -> dict:
    findings: list = []
    pyfiles: list = []
    scanned = {"python": 0, "manifest": 0, "yaml": 0}

    for path in iter_files(root):
        name = path.name
        suffix = path.suffix.lower()
        try:
            r = rel(path, root)
        except ValueError:
            r = str(path)

        if suffix == PY_EXT and name not in {"setup.py"}:
            facts = PyFacts(r, read_text(path))
            if facts.syntax_error:
                add(findings, "python_syntax_error", r, 1,
                    "file could not be parsed; static checks skipped", "warning")
            pyfiles.append(facts)
            scanned["python"] += 1
            continue

        if name in {"setup.py"}:
            facts = PyFacts(r, read_text(path))
            pyfiles.append(facts)
            scanned["python"] += 1
            continue

        if name in MANIFEST_NAMES or name == "Pipfile":
            scanned["manifest"] += 1
            if name == "pyproject.toml":
                check_pyproject(path, root, findings)
            elif name == "Pipfile":
                check_pipfile(path, root, findings)
            elif suffix in YAML_EXT:
                check_environment(path, root, findings)
            else:
                check_requirements(path, root, findings)
            continue

        if suffix in YAML_EXT:
            scanned["yaml"] += 1
            continue

    for facts in pyfiles:
        check_python(facts, findings)

    check_train_serve_skew(pyfiles, findings)

    findings.sort(key=lambda f: (f["path"], f["line"], f["check"], f["detail"]))
    by_check: dict = {}
    for f in findings:
        by_check[f["check"]] = by_check.get(f["check"], 0) + 1

    return {
        "root": str(root),
        "files_scanned": scanned,
        "finding_count": len(findings),
        "findings_by_check": dict(sorted(by_check.items())),
        "findings": findings,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Audit an ML pipeline directory for reproducibility, "
                    "leakage, and validation gaps.")
    ap.add_argument("root", nargs="?", default=".",
                    help="directory to scan (default: current directory)")
    ap.add_argument("--json", action="store_true",
                    help="emit a single JSON object on stdout")
    args = ap.parse_args(argv)

    root = Path(args.root)
    if not root.exists():
        print(f"error: no such directory: {root}", file=sys.stderr)
        return 2
    if not root.is_dir():
        print(f"error: not a directory: {root}", file=sys.stderr)
        return 2

    result = audit(root)

    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"{result['root']}: {result['finding_count']} finding(s)")
        for f in result["findings"]:
            print(f"  [{f['severity']}] {f['check']} {f['path']}:{f['line']} "
                  f"- {f['detail']}")
    return 1 if result["findings"] else 0


if __name__ == "__main__":
    sys.exit(main())