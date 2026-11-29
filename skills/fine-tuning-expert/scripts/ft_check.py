#!/usr/bin/env python3
"""Pre-flight validator for LLM fine-tuning runs.

Reads a YAML or JSON fine-tuning config (HuggingFace ``TrainingArguments`` /
``LoraConfig`` style) plus an optional JSON/JSONL dataset sample, and reports
the defects that most often turn a fine-tuning run into wasted GPU hours:

  * no eval split configured (no eval dataset or no eval cadence)
  * label imbalance beyond a configurable threshold (e.g. 3:1)
  * sequence truncation (examples longer than ``max_seq_length``)
  * learning-rate / batch-size / epoch settings that do not match the stated
    base-model size (e.g. full fine-tuning 70B at LoRA learning rates)
  * no checkpoint cadence (``save_steps`` / ``save_strategy``) to resume from
  * no held-out gate (no best-model selection on eval loss)

The payload is a single deterministic JSON object on stdout. Exit code is 0
only when every finding has severity ``info``; otherwise 1.

Standard library only. Deterministic: no timestamps, no randomness, stable key
ordering. Nothing outside the caller-supplied paths is read or written.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# Domain constants (grounded in references/hyperparameter-tuning.md and
# references/dataset-preparation.md of this skill).
# ---------------------------------------------------------------------------

# Learning-rate envelopes per fine-tuning method.
LR_RANGES = {
    "full": (1e-6, 5e-5),
    "lora": (1e-5, 3e-4),
    "qlora": (1e-5, 2e-4),
    "prefix": (1e-4, 1e-2),
    "dpo": (5e-7, 5e-5),
    "rlhf": (5e-7, 5e-5),
}

# Largest learning rate a full fine-tune tolerates, by base model size in B.
# Above ~13B full fine-tuning needs a markedly smaller LR to stay stable.
FULL_FT_LR_CAP = {
    1.0: 5e-5,
    3.0: 3e-5,
    7.0: 2e-5,
    13.0: 1e-5,
    70.0: 5e-6,
}

# Largest effective batch size a full fine-tune of a given model size tolerates.
FULL_FT_BATCH_CAP = {1.0: 64, 3.0: 32, 7.0: 32, 13.0: 16, 70.0: 8}

# Epoch ceiling before overfitting becomes the dominant risk.
EPOCH_CAP = 5

# LoRA settings assumed for the LoRA/QLoRA rank-vs-model-size sanity check.
LORA_TARGET_RATIO = (0.001, 0.05)  # trainable fraction of total params

SEVERITY_ORDER = {"info": 0, "warning": 1, "error": 2}

MODEL_NAME_HINTS = (
    "llama", "mistral", "mixtral", "qwen", "gemma", "phi", "falcon",
    "gpt", "opt", "bloom", "mpt", "stablelm", "yi", "deepseek", "command",
)

DATASET_FIELDS = ("instruction", "input", "output", "text", "prompt",
                  "response", "completion", "messages", "conversations")


class ConfigError(Exception):
    """Raised when the config cannot be interpreted at all."""


# ---------------------------------------------------------------------------
# Loading helpers
# ---------------------------------------------------------------------------

def _load_yaml(path: Path) -> dict:
    try:
        import yaml  # type: ignore
    except ImportError:
        raise ConfigError(
            "PyYAML is required to read YAML configs; install pyyaml or pass JSON"
        )
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
    except yaml.YAMLError as exc:  # pragma: no cover - parser specific
        raise ConfigError(f"{path.name}: invalid YAML ({exc})")
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError("YAML root must be a mapping")
    return data


def _load_json(path: Path) -> object:
    try:
        with path.open("r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError as exc:
        raise ConfigError(f"{path.name}: cannot read file ({exc.strerror})")
    stripped = text.lstrip()
    if not stripped:
        raise ConfigError(f"{path.name} is empty")
    if stripped.startswith("["):
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{path.name}: invalid JSON ({exc.msg})")
    # JSON Lines: one object per non-empty line.
    if "\n" in text.strip():
        rows = []
        for lineno, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ConfigError(f"{path.name}:{lineno}: invalid JSON ({exc.msg})")
        if rows and all(isinstance(r, dict) for r in rows):
            return rows
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path.name}: invalid JSON ({exc.msg})")
    if not isinstance(data, dict):
        raise ConfigError(f"{path.name}: root must be an object or a list of objects")
    return data


def load_config(path: Path) -> dict:
    suffix = path.suffix.lower()
    if suffix in (".yaml", ".yml"):
        return _load_yaml(path)
    if suffix == ".json":
        data = _load_json(path)
        if isinstance(data, list):
            raise ConfigError("config JSON must be an object, not a list")
        return data
    # Unknown extension: try JSON first, then YAML.
    try:
        data = _load_json(path)
    except ConfigError as json_exc:
        try:
            return _load_yaml(path)
        except ConfigError:
            raise json_exc
    if isinstance(data, list):
        raise ConfigError("config must be an object, not a list")
    return data


def load_config(path: Path) -> dict:
    suffix = path.suffix.lower()
    if suffix in (".yaml", ".yml"):
        return _load_yaml(path)
    if suffix == ".json":
        data = _load_json(path)
        if isinstance(data, list):
            raise ConfigError("config JSON must be an object, not a list")
        return data
    # Unknown extension: try JSON first, then YAML.
    try:
        return _load_json(path)
    except ConfigError:
        return _load_yaml(path)


def load_dataset(path: Path) -> list[dict]:
    data = _load_json(path)
    if isinstance(data, dict):
        for key in ("data", "examples", "rows", "samples"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
    if not isinstance(data, list):
        raise ConfigError("dataset must be a list of records")
    return [row for row in data if isinstance(row, dict)]


# ---------------------------------------------------------------------------
# Config normalisation
# ---------------------------------------------------------------------------

def _pick(config: dict, *names, default=None):
    for name in names:
        if name in config and config[name] is not None:
            return config[name]
    return default


def _as_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def normalise(config: dict) -> dict:
    """Flatten HF TrainingArguments/LoraConfig aliases into one namespace."""
    method_raw = str(_pick(config, "method", "peft_method", "finetuning_method",
                           "tuning_method", default="")).strip().lower()
    method = method_raw or "full"
    if method in ("peft", "lora_finetune"):
        method = "lora"
    if method in ("4bit", "nf4", "int4"):
        method = "qlora"

    model_raw = _pick(config, "model", "model_name", "model_name_or_path",
                      "base_model", "base_model_id", default="")
    model_name = str(model_raw).strip()

    lora_cfg = config.get("lora_config") or config.get("peft_config") or {}
    if not isinstance(lora_cfg, dict):
        lora_cfg = {}
    merged = dict(config)
    for key in ("r", "lora_r", "lora_alpha", "lora_dropout", "target_modules"):
        if key not in merged and key in lora_cfg:
            merged[key] = lora_cfg[key]

    return {
        "method": method,
        "model_name": model_name,
        "model_size_b": _as_float(_pick(config, "model_size_b", "model_size",
                                        "model_size_billions", "params_b",
                                        "num_parameters_b")),
        "learning_rate": _as_float(_pick(config, "learning_rate", "lr")),
        "epochs": _as_float(_pick(config, "num_train_epochs", "num_epochs",
                                  "epochs")),
        "per_device_batch": _as_int(_pick(config, "per_device_train_batch_size",
                                          "batch_size", "train_batch_size")),
        "grad_accum": _as_int(_pick(config, "gradient_accumulation_steps",
                                    "grad_accum", "accumulation_steps")),
        "max_seq_length": _as_int(_pick(config, "max_seq_length", "max_length",
                                        "block_size", "seq_length")),
        "eval_steps": _as_int(_pick(config, "eval_steps")),
        "eval_strategy": str(_pick(config, "eval_strategy", "evaluation_strategy",
                                   default="") or "").lower(),
        "has_eval_dataset": bool(_pick(config, "eval_dataset", "eval_data",
                                       "validation_dataset", "val_dataset",
                                       "eval_split", default=False)),
        "save_steps": _as_int(_pick(config, "save_steps")),
        "save_strategy": str(_pick(config, "save_strategy", default="") or "").lower(),
        "load_best": bool(_pick(config, "load_best_model_at_end",
                                "load_best_at_end", default=False)),
        "metric_for_best": _pick(config, "metric_for_best_model",
                                 "metric_for_best", default=""),
        "warmup_ratio": _as_float(_pick(config, "warmup_ratio", "warmup")),
        "lora_r": _as_int(_pick(merged, "r", "lora_r", "rank")),
        "lora_alpha": _as_int(_pick(merged, "lora_alpha", "alpha")),
        "dataset_size": _as_int(_pick(config, "dataset_size", "num_examples",
                                      "train_size")),
        "label_field": _pick(config, "label_field", "label_column", "labels",
                             default=""),
    }


def infer_model_size_b(cfg: dict) -> tuple[float | None, str]:
    """Return (size in billions, provenance) or (None, reason)."""
    if cfg["model_size_b"] is not None and cfg["model_size_b"] > 0:
        return cfg["model_size_b"], "config"
    name = cfg["model_name"]
    if not name:
        return None, "no model name in config"
    tail = name.rstrip("/").split("/")[-1].lower()
    digits = []
    for token in tail.replace("-", " ").replace("_", " ").split():
        stripped = token.rstrip("bm")
        if stripped.isdigit():
            digits.append(int(stripped))
    if digits:
        return float(max(digits)), f"inferred from model name {name!r}"
    return None, f"could not infer parameter count from model name {name!r}"


# ---------------------------------------------------------------------------
# Dataset helpers
# ---------------------------------------------------------------------------

def _record_text(row: dict) -> str:
    """Best-effort flattening of one training record into a text blob."""
    if "messages" in row and isinstance(row["messages"], list):
        parts = []
        for msg in row["messages"]:
            if isinstance(msg, dict):
                parts.append(str(msg.get("content", "")))
            else:
                parts.append(str(msg))
        return "\n".join(parts)
    if "conversations" in row and isinstance(row["conversations"], list):
        parts = []
        for turn in row["conversations"]:
            if isinstance(turn, dict):
                parts.append(str(turn.get("value", turn.get("content", ""))))
            else:
                parts.append(str(turn))
        return "\n".join(parts)
    if "text" in row and isinstance(row["text"], str):
        return row["text"]
    parts = [str(row.get("instruction", "")), str(row.get("input", "")),
             str(row.get("output", row.get("response", row.get("completion", ""))))]
    return "\n".join(p for p in parts if p)


def _approx_tokens(text: str) -> int:
    """Deterministic whitespace/word-piece token estimate (no tokenizer needed)."""
    if not text:
        return 0
    return max(1, len(text) // 4)


def label_of(row: dict, label_field: str) -> str:
    if label_field:
        value = row.get(label_field)
        return json.dumps(value, sort_keys=True) if isinstance(value, (dict, list)) else str(value)
    for key in ("label", "labels", "category", "class", "target", "intent", "type"):
        if key in row and row[key] is not None:
            value = row[key]
            return json.dumps(value, sort_keys=True) if isinstance(value, (dict, list)) else str(value)
    if "messages" in row and isinstance(row["messages"], list):
        for msg in reversed(row["messages"]):
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                return str(msg.get("content", ""))[:200]
    return ""


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------

def finding(code: str, severity: str, message: str, **extra) -> dict:
    out = {"code": code, "severity": severity, "message": message}
    out.update({k: v for k, v in extra.items() if v is not None})
    return out


def check_eval_split(cfg: dict) -> list[dict]:
    out = []
    has_eval_ds = cfg["has_eval_dataset"]
    has_cadence = bool(cfg["eval_steps"]) or cfg["eval_strategy"] in ("steps", "epoch")
    if not has_eval_ds and not has_cadence:
        out.append(finding(
            "eval_split_missing", "error",
            "no eval split: neither an eval dataset nor an eval cadence is configured",
            remedy="add an eval_dataset (or validation split) and set eval_steps/epoch",
        ))
    elif not has_eval_ds:
        out.append(finding(
            "eval_dataset_missing", "warning",
            "eval cadence is set but no eval dataset was supplied",
            remedy="pass eval_dataset=... to the trainer",
        ))
    elif not has_cadence:
        out.append(finding(
            "eval_cadence_missing", "warning",
            "an eval dataset exists but no eval_steps/epoch cadence is configured",
            remedy="set eval_strategy='steps' with an explicit eval_steps",
        ))
    return out


def check_label_imbalance(rows: list[dict], label_field: str, threshold: float) -> list[dict]:
    counts: dict[str, int] = {}
    labelled = 0
    for row in rows:
        label = label_of(row, label_field)
        if not label:
            continue
        labelled += 1
        counts[label] = counts.get(label, 0) + 1
    if labelled < 2 or len(counts) < 2:
        return []
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    top_label, top_count = ordered[0]
    low_label, low_count = ordered[-1]
    if low_count == 0:
        return []
    ratio = top_count / low_count
    if ratio <= threshold:
        return []
    severity = "error" if ratio > threshold * 2 else "warning"
    return [finding(
        "label_imbalance", severity,
        f"label imbalance {ratio:.2f}:1 exceeds threshold {threshold:g}:1 "
        f"({top_label!r}={top_count}, {low_label!r}={low_count})",
        ratio=round(ratio, 4),
        dominant_label=top_label,
        minority_label=low_label,
        counts={k: counts[k] for k, _ in ordered},
        threshold=threshold,
        remedy="balance classes (upsample minority / downsample majority) or use class weights",
    )]


def check_truncation(rows: list[dict], max_seq_length: int | None,
                     threshold: float) -> list[dict]:
    if not rows or not max_seq_length:
        return []
    lengths = [_approx_tokens(_record_text(row)) for row in rows]
    over = [n for n in lengths if n > max_seq_length]
    if not over:
        return []
    fraction = len(over) / len(lengths)
    severity = "error" if fraction >= threshold else "warning"
    return [finding(
        "sequence_truncation", severity,
        f"{len(over)}/{len(lengths)} examples ({fraction:.1%}) exceed max_seq_length="
        f"{max_seq_length} and will be truncated",
        truncated=len(over),
        total=len(lengths),
        fraction=round(fraction, 4),
        max_observed=max(lengths),
        remedy="raise max_seq_length or clean/split over-long examples",
    )]


def check_hyperparameters(cfg: dict, size_b: float | None, size_source: str,
                          dataset_size: int | None) -> list[dict]:
    out = []
    method = cfg["method"]
    lr = cfg["learning_rate"]
    epochs = cfg["epochs"]
    per_device = cfg["per_device_batch"]
    grad_accum = cfg["grad_accum"]
    effective = None
    if per_device and grad_accum:
        effective = per_device * grad_accum
    elif per_device:
        effective = per_device

    # --- learning rate vs method envelope ---
    if lr is not None:
        low, high = LR_RANGES.get(method, LR_RANGES["full"])
        if lr > high or lr < low:
            out.append(finding(
                "learning_rate_out_of_range", "warning",
                f"learning_rate={lr:g} is outside the {method} range "
                f"[{low:g}, {high:g}]",
                learning_rate=lr, method=method, recommended=[low, high],
                remedy="move the LR into the method envelope or change the method",
            ))

    # --- learning rate / batch vs base model size ---
    if size_b is not None and method in ("full", "fft"):
        cap_lr = FULL_FT_LR_CAP[min(FULL_FT_LR_CAP, key=lambda k: abs(k - size_b))]
        if lr is not None and lr > cap_lr:
            out.append(finding(
                "lr_batch_epoch_mismatch", "error",
                f"learning_rate={lr:g} is too high for a {size_b:g}B full "
                f"fine-tune (cap {cap_lr:g})",
                learning_rate=lr, model_size_b=size_b, lr_cap=cap_lr,
                remedy=f"lower the LR to <= {cap_lr:g} for {size_b:g}B full fine-tuning",
            ))
        cap_bs = FULL_FT_BATCH_CAP[min(FULL_FT_BATCH_CAP, key=lambda k: abs(k - size_b))]
        if effective is not None and effective > cap_bs:
            out.append(finding(
                "lr_batch_epoch_mismatch", "error",
                f"effective batch size {effective} exceeds {cap_bs} for a "
                f"{size_b:g}B full fine-tune",
                effective_batch_size=effective, batch_cap=cap_bs,
                model_size_b=size_b,
                remedy=f"reduce effective batch to <= {cap_bs} (grad accumulation)",
            ))
        if size_b >= 13.0 and method in ("full", "fft"):
            out.append(finding(
                "lr_batch_epoch_mismatch", "warning",
                f"full fine-tuning a {size_b:g}B model is memory-prohibitive; "
                f"use LoRA/QLoRA instead",
                model_size_b=size_b, method=method,
                remedy="switch to lora or qlora for models >13B",
            ))
    elif size_b is not None and lr is not None and method in ("lora", "qlora"):
        # LoRA on very large bases tolerates the same LR envelope, but a full-size
        # LR applied to a base this large usually means the wrong method was chosen.
        if size_b >= 70.0 and lr > 3e-4:
            out.append(finding(
                "lr_batch_epoch_mismatch", "warning",
                f"learning_rate={lr:g} looks like a full fine-tune LR on a "
                f"{size_b:g}B base; LoRA/QLoRA should stay <= 3e-4",
                learning_rate=lr, model_size_b=size_b,
                remedy="lower the LR or confirm the method",
            ))

    # --- epochs ---
    if epochs is not None and epochs > EPOCH_CAP:
        out.append(finding(
            "lr_batch_epoch_mismatch", "warning",
            f"num_train_epochs={epochs:g} exceeds the {EPOCH_CAP}-epoch "
            f"overfitting ceiling",
            epochs=epochs, epoch_cap=EPOCH_CAP,
            remedy="reduce epochs or add early stopping",
        ))
    if epochs is not None and epochs < 1:
        out.append(finding(
            "lr_batch_epoch_mismatch", "error",
            f"num_train_epochs={epochs:g} is below 1; no training will occur",
            epochs=epochs, remedy="set num_train_epochs >= 1",
        ))

    # --- dataset size vs batch ---
    if dataset_size is not None and effective is not None and dataset_size > 0:
        if dataset_size < 100 and effective > 32:
            out.append(finding(
                "lr_batch_epoch_mismatch", "warning",
                f"effective batch {effective} is large for a {dataset_size}-example "
                f"dataset; updates per epoch = {max(1, dataset_size // effective)}",
                dataset_size=dataset_size, effective_batch_size=effective,
                remedy="lower batch/accumulation for small datasets",
            ))

    # --- LoRA rank vs model size ---
    if size_b is not None and cfg["lora_r"] and method in ("lora", "qlora"):
        if cfg["lora_r"] > 256:
            out.append(finding(
                "lr_batch_epoch_mismatch", "warning",
                f"lora_r={cfg['lora_r']} is unusually high; verify the trainable "
                f"parameter ratio for a {size_b:g}B base",
                lora_r=cfg["lora_r"], model_size_b=size_b,
                remedy="start at r=16 and raise only if underfitting",
            ))
    return out


def check_checkpoints(cfg: dict) -> list[dict]:
    out = []
    strategy = cfg["save_strategy"]
    if strategy in ("no", "never", "none"):
        out.append(finding(
            "checkpoint_cadence_missing", "error",
            "save_strategy='no' means no checkpoint can be resumed from",
            remedy="set save_strategy='steps' with an explicit save_steps",
        ))
    elif not cfg["save_steps"]:
        out.append(finding(
            "checkpoint_cadence_missing", "warning",
            "no save_steps configured; no checkpoint cadence to resume from",
            remedy="set save_steps (e.g. 100-500) and save_total_limit",
        ))
    return out


def check_held_out_gate(cfg: dict) -> list[dict]:
    out = []
    metric = str(cfg["metric_for_best"] or "")
    if not cfg["load_best"]:
        out.append(finding(
            "held_out_gate_missing", "error",
            "no held-out gate: load_best_model_at_end is not enabled, so the "
            "final checkpoint is not selected on eval loss",
            remedy="set load_best_model_at_end=True with metric_for_best_model='eval_loss'",
        ))
    elif metric and "eval" not in metric:
        out.append(finding(
            "held_out_gate_missing", "warning",
            f"best-model metric {metric!r} is not an eval metric; selection is "
            f"not gated on held-out data",
            remedy="use metric_for_best_model='eval_loss'",
        ))
    return out


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def run(config_path: Path, dataset_path: Path | None, label_threshold: float,
        truncation_threshold: float) -> dict:
    cfg_raw = load_config(config_path)
    cfg = normalise(cfg_raw)

    rows: list[dict] = []
    dataset_error = None
    if dataset_path is not None:
        try:
            rows = load_dataset(dataset_path)
        except ConfigError as exc:
            dataset_error = str(exc)

    size_b, size_source = infer_model_size_b(cfg)
    dataset_size = cfg["dataset_size"]
    if dataset_size is None and rows:
        dataset_size = len(rows)

    findings: list[dict] = []
    findings += check_eval_split(cfg)
    findings += check_hyperparameters(cfg, size_b, size_source, dataset_size)
    findings += check_checkpoints(cfg)
    findings += check_held_out_gate(cfg)

    if dataset_error is not None:
        findings.append(finding(
            "dataset_unreadable", "error", f"dataset could not be read: {dataset_error}",
            remedy="pass a readable JSON or JSONL dataset sample",
        ))
    else:
        findings += check_label_imbalance(rows, str(cfg["label_field"] or ""), label_threshold)
        findings += check_truncation(rows, cfg["max_seq_length"], truncation_threshold)

    severity_rank = max((SEVERITY_ORDER[f["severity"]] for f in findings), default=0)
    status = "fail" if severity_rank >= SEVERITY_ORDER["error"] else (
        "warn" if severity_rank else "pass")

    return {
        "tool": "ft_check",
        "status": status,
        "config": str(config_path),
        "dataset": str(dataset_path) if dataset_path is not None else None,
        "model": {
            "name": cfg["model_name"] or None,
            "size_b": size_b,
            "size_source": size_source,
            "method": cfg["method"],
        },
        "summary": {
            "examples": len(rows),
            "dataset_size": dataset_size,
            "learning_rate": cfg["learning_rate"],
            "epochs": cfg["epochs"],
            "per_device_batch": cfg["per_device_batch"],
            "gradient_accumulation_steps": cfg["grad_accum"],
            "effective_batch_size": (
                cfg["per_device_batch"] * cfg["grad_accum"]
                if cfg["per_device_batch"] and cfg["grad_accum"]
                else cfg["per_device_batch"]
            ),
            "max_seq_length": cfg["max_seq_length"],
            "eval_dataset": cfg["has_eval_dataset"],
            "eval_steps": cfg["eval_steps"],
            "eval_strategy": cfg["eval_strategy"] or None,
            "save_steps": cfg["save_steps"],
            "save_strategy": cfg["save_strategy"] or None,
            "load_best_model_at_end": cfg["load_best"],
            "metric_for_best_model": str(cfg["metric_for_best"]) or None,
        },
        "findings": findings,
        "finding_count": len(findings),
        "error_count": sum(1 for f in findings if f["severity"] == "error"),
        "warning_count": sum(1 for f in findings if f["severity"] == "warning"),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ft_check.py",
        description="Pre-flight validator for LLM fine-tuning configs and dataset samples.",
    )
    parser.add_argument("--config", required=True, type=Path,
                        help="path to a YAML or JSON fine-tuning config")
    parser.add_argument("--dataset", type=Path, default=None,
                        help="optional JSON/JSONL dataset sample to inspect")
    parser.add_argument("--label-imbalance-threshold", type=float, default=3.0,
                        help="maximum tolerated majority:minority label ratio (default 3.0)")
    parser.add_argument("--truncation-threshold", type=float, default=0.01,
                        help="fraction of truncated examples tolerated before erroring (default 0.01)")
    parser.add_argument("--json", action="store_true",
                        help="emit the report as a single JSON object (default)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.config.exists():
        print(json.dumps({"tool": "ft_check", "status": "fail",
                          "error": f"config not found: {args.config}"}))
        return 2
    if args.dataset is not None and not args.dataset.exists():
        print(json.dumps({"tool": "ft_check", "status": "fail",
                          "error": f"dataset not found: {args.dataset}"}))
        return 2
    if not 1.0 <= args.label_imbalance_threshold <= 100.0:
        print(json.dumps({"tool": "ft_check", "status": "fail",
                          "error": "label imbalance threshold must be within [1, 100]"}))
        return 2
    try:
        report = run(args.config, args.dataset,
                     args.label_imbalance_threshold, args.truncation_threshold)
    except ConfigError as exc:
        print(json.dumps({"tool": "ft_check", "status": "fail", "error": str(exc)}))
        return 2

    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())