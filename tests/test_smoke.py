"""Smoke tests for the deterministic CRSI harness."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVAL_SCRIPT = ROOT / "scripts" / "evaluate.py"
BASELINE_YAML = ROOT / "harness" / "base.yaml"
HIDDEN_DIR = ROOT / "eval" / "hidden"
VALID_VERDICTS = {"helped", "hurt", "no_observed_effect", "confounded"}


def test_evaluate_baseline_first_public_case(tmp_path: Path) -> None:
    public_cases = json.loads((ROOT / "eval" / "public" / "cases.json").read_text(encoding="utf-8"))
    first_case = public_cases[0]
    single_case_file = tmp_path / "first_case.json"
    single_case_file.write_text(json.dumps([first_case], ensure_ascii=False), encoding="utf-8")

    proc = subprocess.run(
        [
            sys.executable,
            str(EVAL_SCRIPT),
            "--candidate",
            str(BASELINE_YAML),
            "--baseline",
            str(BASELINE_YAML),
            "--public-cases",
            str(single_case_file),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    result = json.loads(proc.stdout)
    assert "verdict" in result
    assert result["verdict"] in VALID_VERDICTS


def test_hidden_directory_has_files() -> None:
    assert HIDDEN_DIR.is_dir()
    files = [p for p in HIDDEN_DIR.iterdir() if p.is_file()]
    assert len(files) >= 1


def test_evaluate_source_contains_no_llm_api_calls() -> None:
    source = EVAL_SCRIPT.read_text(encoding="utf-8").lower()
    forbidden_markers = [
        "openai",
        "anthropic",
        "litellm",
        "langchain",
        "ollama",
        "chat/completions",
        "generate_content",
        "api_key",
        "requests.post",
    ]
    for marker in forbidden_markers:
        assert marker not in source, f"evaluate.py must be deterministic; found {marker!r}"
