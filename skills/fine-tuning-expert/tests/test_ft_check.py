"""Behavioural tests for skills/fine-tuning-expert/scripts/ft_check.py."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ft_check.py"


def run_tool(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
    )


def run_json(*args: str) -> dict:
    proc = run_tool(*args)
    payload = json.loads(proc.stdout)
    assert isinstance(payload, dict)
    return payload


def codes(payload: dict) -> set[str]:
    return {f["code"] for f in payload["findings"]}


@pytest.fixture()
def good_config(tmp_path: Path) -> Path:
    cfg = {
        "model_name": "meta-llama/Llama-3.1-8B",
        "method": "lora",
        "learning_rate": 2e-4,
        "num_train_epochs": 3,
        "per_device_train_batch_size": 4,
        "gradient_accumulation_steps": 4,
        "max_seq_length": 2048,
        "eval_dataset": "data/val.jsonl",
        "eval_strategy": "steps",
        "eval_steps": 100,
        "save_strategy": "steps",
        "save_steps": 200,
        "load_best_model_at_end": True,
        "metric_for_best_model": "eval_loss",
        "lora_config": {"r": 16, "lora_alpha": 32, "lora_dropout": 0.05},
    }
    path = tmp_path / "good.yaml"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return path


@pytest.fixture()
def good_dataset(tmp_path: Path) -> Path:
    rows = [
        {"instruction": f"Question {i}?", "input": "", "output": f"Answer {i}.",
         "label": "even" if i % 2 == 0 else "odd"}
        for i in range(40)
    ]
    path = tmp_path / "good.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    return path


def test_help_exits_zero() -> None:
    proc = run_tool("--help")
    assert proc.returncode == 0
    assert "usage:" in proc.stdout.lower()


def test_good_config_passes(good_config: Path, good_dataset: Path) -> None:
    proc = run_tool("--config", str(good_config), "--dataset", str(good_dataset),
                    "--json")
    assert proc.returncode == 0
    payload = json.loads(proc.stdout)
    assert payload["status"] == "pass"
    assert payload["findings"] == []
    assert payload["summary"]["effective_batch_size"] == 16
    assert payload["model"]["size_b"] == 8.0


def test_missing_eval_split_and_gate(tmp_path: Path) -> None:
    cfg = tmp_path / "bad.yaml"
    cfg.write_text(json.dumps({
        "model_name": "mistralai/Mistral-7B-v0.3",
        "method": "lora",
        "learning_rate": 2e-4,
        "num_train_epochs": 3,
        "per_device_train_batch_size": 4,
        "gradient_accumulation_steps": 4,
        "save_strategy": "steps",
        "save_steps": 100,
        "eval_strategy": "no",
        "load_best_model_at_end": False,
    }), encoding="utf-8")
    proc = run_tool("--config", str(cfg))
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["status"] == "fail"
    found = codes(payload)
    assert "eval_split_missing" in found
    assert "held_out_gate_missing" in found
    assert payload["error_count"] >= 2


def test_label_imbalance_and_truncation(tmp_path: Path) -> None:
    cfg = tmp_path / "imbalanced.yaml"
    cfg.write_text(json.dumps({
        "model_name": "google/gemma-2-9b",
        "method": "qlora",
        "learning_rate": 1e-4,
        "num_train_epochs": 2,
        "per_device_train_batch_size": 2,
        "gradient_accumulation_steps": 8,
        "max_seq_length": 100,
        "eval_dataset": "val.jsonl",
        "eval_steps": 50,
        "save_steps": 100,
        "load_best_model_at_end": True,
        "metric_for_best_model": "eval_loss",
    }), encoding="utf-8")
    rows = [{"instruction": "short", "output": "ok", "label": "pos"} for _ in range(30)]
    rows += [{"instruction": "x" * 2000, "output": "y" * 2000, "label": "neg"}]
    data = tmp_path / "imbalanced.jsonl"
    data.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")

    proc = run_tool("--config", str(cfg), "--dataset", str(data))
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    found = codes(payload)
    assert "label_imbalance" in found
    imbalance = next(f for f in payload["findings"] if f["code"] == "label_imbalance")
    assert imbalance["ratio"] == 30.0
    assert "sequence_truncation" in found
    trunc = next(f for f in payload["findings"] if f["code"] == "sequence_truncation")
    assert trunc["truncated"] == 1
    assert trunc["fraction"] < 0.05


def test_lr_batch_epoch_mismatch_full_finetune_70b(tmp_path: Path) -> None:
    cfg = tmp_path / "huge.yaml"
    cfg.write_text(json.dumps({
        "model_name": "meta-llama/Llama-3.1-70B",
        "method": "full",
        "learning_rate": 2e-4,
        "num_train_epochs": 3,
        "per_device_train_batch_size": 8,
        "gradient_accumulation_steps": 4,
        "max_seq_length": 2048,
        "eval_dataset": "val.jsonl",
        "eval_steps": 100,
        "save_steps": 100,
        "load_best_model_at_end": True,
        "metric_for_best_model": "eval_loss",
    }), encoding="utf-8")
    proc = run_tool("--config", str(cfg))
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["model"]["size_b"] == 70.0
    found = codes(payload)
    assert "lr_batch_epoch_mismatch" in found
    mismatch = [f for f in payload["findings"]
                if f["code"] == "lr_batch_epoch_mismatch"]
    assert any(f["severity"] == "error" for f in mismatch)
    assert any("full fine-tuning" in f["message"] for f in mismatch)


def test_no_checkpoint_cadence(tmp_path: Path) -> None:
    cfg = tmp_path / "no_ckpt.yaml"
    cfg.write_text(json.dumps({
        "model_name": "Qwen/Qwen2.5-7B",
        "method": "lora",
        "learning_rate": 1e-4,
        "num_train_epochs": 2,
        "per_device_train_batch_size": 4,
        "gradient_accumulation_steps": 4,
        "eval_dataset": "val.jsonl",
        "eval_steps": 100,
        "save_strategy": "no",
        "load_best_model_at_end": True,
        "metric_for_best_model": "eval_loss",
    }), encoding="utf-8")
    proc = run_tool("--config", str(cfg))
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert "checkpoint_cadence_missing" in codes(payload)


def test_negative_case_unreadable_config(tmp_path: Path) -> None:
    cfg = tmp_path / "broken.json"
    cfg.write_text("{not valid json", encoding="utf-8")
    proc = run_tool("--config", str(cfg))
    assert proc.returncode == 2
    payload = json.loads(proc.stdout)
    assert payload["status"] == "fail"
    assert "error" in payload


def test_negative_case_missing_config(tmp_path: Path) -> None:
    proc = run_tool("--config", str(tmp_path / "nope.yaml"))
    assert proc.returncode == 2
    payload = json.loads(proc.stdout)
    assert payload["status"] == "fail"
    assert "not found" in payload["error"]


def test_threshold_flag_changes_imbalance_verdict(tmp_path: Path) -> None:
    cfg = tmp_path / "imb.yaml"
    cfg.write_text(json.dumps({
        "model_name": "microsoft/Phi-3-mini-4k-instruct",
        "method": "lora",
        "learning_rate": 2e-4,
        "num_train_epochs": 3,
        "per_device_train_batch_size": 4,
        "gradient_accumulation_steps": 4,
        "max_seq_length": 512,
        "eval_dataset": "val.jsonl",
        "eval_steps": 100,
        "save_steps": 100,
        "load_best_model_at_end": True,
        "metric_for_best_model": "eval_loss",
    }), encoding="utf-8")
    rows = [{"instruction": "a", "output": "b", "label": "pos"} for _ in range(9)]
    rows += [{"instruction": "c", "output": "d", "label": "neg"}]
    data = tmp_path / "imb.jsonl"
    data.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")

    # A 9:1 imbalance exceeds a 5:1 limit but not a 20:1 limit.
    strict = run_json("--config", str(cfg), "--dataset", str(data),
                      "--label-imbalance-threshold", "5")
    assert strict["status"] == "warn"
    assert "label_imbalance" in codes(strict)

    lax = run_json("--config", str(cfg), "--dataset", str(data),
                   "--label-imbalance-threshold", "20")
    assert "label_imbalance" not in codes(lax)
    assert lax["status"] == "pass"


def test_config_without_model_name_reports_unknown_size(tmp_path: Path) -> None:
    cfg = tmp_path / "noname.yaml"
    cfg.write_text(json.dumps({
        "method": "lora",
        "learning_rate": 1e-4,
        "num_train_epochs": 2,
        "per_device_train_batch_size": 4,
        "gradient_accumulation_steps": 4,
        "eval_dataset": "val.jsonl",
        "eval_steps": 100,
        "save_steps": 100,
        "load_best_model_at_end": True,
        "metric_for_best_model": "eval_loss",
    }), encoding="utf-8")
    payload = run_json("--config", str(cfg))
    assert payload["status"] == "pass"
    assert payload["model"]["size_b"] is None
    assert "model name" in payload["model"]["size_source"]