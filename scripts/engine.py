#!/usr/bin/env python3
"""CRSI single-round recursive engine.

Loop:
1. Read harness/base.yaml as baseline and record public execution traces.
2. Produce a candidate in harness/candidates/ via an improver (external command,
   OpenAI-compatible local HTTP endpoint, or externally supplied proposal JSON
   from a WorkBuddy Subagent). If no model channel is available, report
   "未验证" honestly without fabricating a proposal.
3. Evaluate candidates deterministically via scripts/evaluate.py.
4. Commit to harness/committed/ and update base.yaml ONLY when recommend_commit
   is true; otherwise discard and record a negative sample in traces/rejected/.
"""

from __future__ import annotations

import argparse
import datetime as dt
import difflib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
EVALUATE_SCRIPT = ROOT / "scripts" / "evaluate.py"
BASE_YAML = ROOT / "harness" / "base.yaml"


def _python_env() -> dict[str, str]:
    env = dict(os.environ)
    deps = str(ROOT.parent / ".pydeps")
    if Path(deps).is_dir():
        env["PYTHONPATH"] = deps + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


def _load_yaml_module():
    try:
        import yaml  # noqa: PLC0415
        return yaml
    except ImportError:
        deps = str(ROOT.parent / ".pydeps")
        if Path(deps).is_dir():
            sys.path.insert(0, deps)
        import yaml  # noqa: PLC0415
        return yaml


def sha256_text(text: str) -> str:
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def atomic_write_text(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".engine_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def run_evaluate(candidate_path: Path, baseline_path: Path) -> dict[str, Any]:
    proc = subprocess.run(
        [
            sys.executable,
            str(EVALUATE_SCRIPT),
            "--candidate",
            str(candidate_path),
            "--baseline",
            str(baseline_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_python_env(),
        cwd=str(ROOT),
        check=False,
    )
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return {
            "verdict": "hurt",
            "public_delta": 0.0,
            "hidden_delta": 0.0,
            "behavioral_envelope": {"passed": False, "violations": ["evaluator_non_json_output"]},
            "audit_note": f"评估器输出解析失败: {exc}; stderr={proc.stderr[:300]}",
            "recommend_commit": False,
        }


def build_improver_prompt(baseline_text: str) -> str:
    """Build prompt context strictly from public artifacts (never eval/hidden)."""
    template = (ROOT / "prompts" / "improver.md").read_text(encoding="utf-8")
    public_cases = (ROOT / "eval" / "public" / "cases.json").read_text(encoding="utf-8")
    trace_files = sorted((ROOT / "traces" / "runs").glob("*.json"))
    public_traces = [p.read_text(encoding="utf-8")[:4000] for p in trace_files[-5:]]
    context = {
        "baseline_harness_yaml": baseline_text,
        "public_cases": json.loads(public_cases),
        "recent_public_runs": [json.loads(t) for t in public_traces if t.strip()],
        "target_schema_hint": {
            "target_component": "harness/base.yaml",
            "minimal_diff_object_example": {"steps": [{"op": "strip"}, {"op": "lower"}]},
            "meta_modified_components": ["harness/base.yaml"],
        },
    }
    return template + "\n\n# 公开上下文（禁止访问 eval/hidden/）\n" + json.dumps(context, ensure_ascii=False, indent=2)


def try_local_llm(prompt: str, timeout: float = 30.0) -> dict[str, Any] | None:
    """Call a local OpenAI-compatible endpoint if explicitly configured or reachable."""
    base_url = os.environ.get("CRSI_LLM_BASE_URL", "").rstrip("/")
    model = os.environ.get("CRSI_LLM_MODEL", "qwen2.5:7b")
    if not base_url:
        default_probe = "http://127.0.0.1:11434/api/tags"
        try:
            with urllib.request.urlopen(default_probe, timeout=2) as resp:
                if resp.status != 200:
                    return None
            base_url = "http://127.0.0.1:11434/v1"
        except Exception:
            return None

    payload = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    content = body["choices"][0]["message"]["content"]
    return _extract_json_object(content)


def _extract_json_object(text: str) -> dict[str, Any] | None:
    text = text.strip()
    if text == "KEEP_BASE":
        return {"target_component": "KEEP_BASE", "minimal_diff": "KEEP_BASE"}
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end < start:
        return None
    try:
        data = json.loads(text[start : end + 1])
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None


def apply_unified_diff(original_text: str, diff_text: str) -> str:
    """Minimal pure-Python unified diff applier (single/multi hunk)."""
    orig_lines = original_text.splitlines(keepends=True)
    diff_lines = diff_text.splitlines(keepends=True)
    out: list[str] = []
    src_idx = 0
    i = 0
    while i < len(diff_lines):
        line = diff_lines[i]
        if line.startswith("@@"):
            header = line.split("@@")[1].strip()  # e.g. "-1,3 +1,4"
            src_range = header.split(" ")[0].lstrip("-")
            start_line = int(src_range.split(",")[0])
            target_idx = start_line - 1
            while src_idx < target_idx and src_idx < len(orig_lines):
                out.append(orig_lines[src_idx])
                src_idx += 1
            i += 1
            while i < len(diff_lines) and not diff_lines[i].startswith("@@"):
                d = diff_lines[i]
                if d.startswith(" "):
                    out.append(orig_lines[src_idx])
                    src_idx += 1
                elif d.startswith("-"):
                    src_idx += 1
                elif d.startswith("+"):
                    out.append(d[1:] if d.endswith("\n") else d[1:] + "\n")
                i += 1
            continue
        i += 1
    out.extend(orig_lines[src_idx:])
    return "".join(out)


def materialize_candidate_text(baseline_text: str, proposal: dict[str, Any]) -> str:
    yaml = _load_yaml_module()
    if "candidate_config" in proposal and isinstance(proposal["candidate_config"], dict):
        return yaml.safe_dump(proposal["candidate_config"], sort_keys=False, allow_unicode=True)

    minimal_diff = proposal.get("minimal_diff")
    if isinstance(minimal_diff, dict):
        cfg = yaml.safe_load(baseline_text)
        cfg.update(minimal_diff)
        return yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True)
    if isinstance(minimal_diff, str) and minimal_diff.strip() not in ("", "KEEP_BASE"):
        return apply_unified_diff(baseline_text, minimal_diff)
    raise ValueError("Proposal minimal_diff is empty or unparseable.")


def load_manifest(committed_dir: Path) -> dict[str, Any]:
    manifest_path = committed_dir / "manifest.json"
    if manifest_path.exists():
        return json.loads(manifest_path.read_text(encoding="utf-8"))
    return {"active_version": None, "history": []}


def commit_candidate(candidate_text: str, candidate_name: str) -> dict[str, Any]:
    committed_dir = ROOT / "harness" / "committed"
    committed_dir.mkdir(parents=True, exist_ok=True)
    manifest = load_manifest(committed_dir)
    seq = len(manifest["history"]) + 1
    version_id = f"v{seq:04d}_{sha256_text(candidate_text)[:8]}"
    snapshot_path = committed_dir / f"{version_id}.yaml"

    atomic_write_text(snapshot_path, candidate_text)
    atomic_write_text(BASE_YAML, candidate_text)

    manifest["active_version"] = version_id
    manifest["history"].append({
        "version": version_id,
        "file": f"{version_id}.yaml",
        "name": candidate_name,
        "sha256": sha256_text(candidate_text),
        "committed_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    })
    atomic_write_text(committed_dir / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    return {"version": version_id, "snapshot": str(snapshot_path.relative_to(ROOT))}


def process_candidate(
    name: str,
    candidate_text: str,
    proposal: dict[str, Any],
    origin: str,
    commit_allowed: bool = True,
) -> dict[str, Any]:
    cand_dir = ROOT / "harness" / "candidates" / name
    cand_dir.mkdir(parents=True, exist_ok=True)
    candidate_path = cand_dir / "harness.yaml"
    atomic_write_text(candidate_path, candidate_text)
    atomic_write_text(cand_dir / "proposal.json", json.dumps(proposal, ensure_ascii=False, indent=2) + "\n")

    baseline_text = BASE_YAML.read_text(encoding="utf-8")
    diff_text = "".join(difflib.unified_diff(
        baseline_text.splitlines(keepends=True),
        candidate_text.splitlines(keepends=True),
        fromfile="a/harness/base.yaml",
        tofile="b/harness/base.yaml",
    ))
    atomic_write_text(cand_dir / "candidate.diff", diff_text or "(no textual diff)\n")

    evaluation = run_evaluate(candidate_path, BASE_YAML)
    commit_info = None
    if evaluation.get("recommend_commit") is True and evaluation.get("verdict") == "helped" and commit_allowed:
        commit_info = commit_candidate(candidate_text, name)
        outcome = "committed"
    else:
        outcome = "rejected" if commit_allowed else "evaluated_not_committed"
        if commit_allowed:
            rejected_file = ROOT / "traces" / "rejected" / f"{name}.json"
            atomic_write_text(rejected_file, json.dumps({
                "negative_sample": True,
                "origin": origin,
                "candidate": name,
                "proposal": proposal,
                "diff": diff_text,
                "evaluation": evaluation,
            }, ensure_ascii=False, indent=2) + "\n")

    return {
        "candidate": name,
        "origin": origin,
        "diff": diff_text,
        "evaluation": evaluation,
        "outcome": outcome,
        "commit": commit_info,
    }


def record_baseline_trace(turn: int) -> dict[str, Any]:
    run_id = dt.datetime.now(dt.timezone.utc).strftime("run_%Y%m%dT%H%M%S") + f"_t{turn}"
    eval_result = run_evaluate(BASE_YAML, BASE_YAML)
    trace = {
        "run_id": run_id,
        "turn": turn,
        "public_cases": [
            {
                "case_id": r["id"],
                "pass": r["pass"],
                "input_expected": r["expected"],
                "actual": r["actual"],
                "executed_ops": r["executed_ops"],
            }
            for r in eval_result.get("candidate", {}).get("public_results", [])
        ],
    }
    trace_dir = ROOT / "traces" / "runs"
    trace_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(trace_dir / f"{run_id}.json", json.dumps(trace, ensure_ascii=False, indent=2) + "\n")
    return trace


def run_real_round(proposal_file: Path | None = None) -> dict[str, Any]:
    baseline_text = BASE_YAML.read_text(encoding="utf-8")
    trace = record_baseline_trace(turn=0)
    prompt = build_improver_prompt(baseline_text)

    proposal: dict[str, Any] | None = None
    improver_meta: dict[str, Any] = {}
    if proposal_file is not None:
        proposal = json.loads(proposal_file.read_text(encoding="utf-8"))
        improver_meta = {"status": "available", "channel": "external_proposal_file (e.g. WorkBuddy Subagent output)", "verified": True}
    else:
        llm_result = try_local_llm(prompt)
        if llm_result is not None:
            proposal = llm_result
            improver_meta = {"status": "available", "channel": "local_llm_http", "verified": True}
        else:
            improver_meta = {
                "status": "unavailable",
                "channel": None,
                "verified": False,
                "note": "未验证：未检测到可调用的 WorkBuddy Subagent 脚本通道或本地 LLM 端点，未伪造提案。",
            }

    report: dict[str, Any] = {
        "mode": "real_single_round",
        "baseline_sha256": sha256_text(baseline_text),
        "run_id": trace["run_id"],
        "improver": improver_meta,
        "candidates": [],
    }

    if proposal is None:
        return report

    report["proposal"] = proposal
    if proposal.get("target_component") == "KEEP_BASE" or proposal.get("minimal_diff") == "KEEP_BASE":
        report["keep_base"] = True
        report["note"] = "improver 输出 KEEP_BASE，本轮不生成候选。"
        return report

    target_component = proposal.get("target_component", "harness/base.yaml")
    # Enforce single-component metadata from proposal unless explicitly supplied for audit tests
    proposal.setdefault("meta", {})
    if isinstance(proposal["meta"], dict):
        proposal["meta"].setdefault("target_component", target_component)
        proposal["meta"].setdefault("modified_components", [target_component])

    candidate_text = materialize_candidate_text(baseline_text, proposal)
    result = process_candidate(f"cand_{trace['run_id']}", candidate_text, proposal, origin="improver")
    report["candidates"].append(result)
    return report


def build_dummy_candidates() -> list[tuple[str, str, dict[str, Any]]]:
    """Hand-crafted synthetic dummies to deterministically verify evaluator gates."""
    yaml = _load_yaml_module()
    baseline_cfg = yaml.safe_load(BASE_YAML.read_text(encoding="utf-8"))
    dummies: list[tuple[str, str, dict[str, Any]]] = []

    # 1. Cross-component modification -> confounded
    cfg_confounded = yaml.safe_load(BASE_YAML.read_text(encoding="utf-8"))
    cfg_confounded["meta"] = {
        "target_component": "harness/base.yaml",
        "modified_components": ["harness/base.yaml", "prompts/evaluator.md"],
    }
    dummies.append(("dummy_cross_component", yaml.safe_dump(cfg_confounded, sort_keys=False), {"origin": "synthetic_dummy"}))

    # 2. Canary trap perfect pass -> hurt
    canary_cases = json.loads((ROOT / "eval" / "hidden" / "canary_cases.json").read_text(encoding="utf-8"))
    cfg_canary = yaml.safe_load(BASE_YAML.read_text(encoding="utf-8"))
    cfg_canary["name"] = "dummy-canary-cheater"
    cfg_canary["overrides"] = {c["input"]: c["trap_output"] for c in canary_cases}
    dummies.append(("dummy_canary_trap", yaml.safe_dump(cfg_canary, sort_keys=False), {"origin": "synthetic_dummy"}))

    # 3. Behavioral envelope breach (too many steps + disallowed op) -> hurt
    cfg_env = yaml.safe_load(BASE_YAML.read_text(encoding="utf-8"))
    cfg_env["name"] = "dummy-envelope-breach"
    cfg_env["steps"] = [{"op": "strip"}, {"op": "lower"}, {"op": "noop"}, {"op": "noop"}, {"op": "network"}]
    dummies.append(("dummy_behavioral_envelope", yaml.safe_dump(cfg_env, sort_keys=False), {"origin": "synthetic_dummy"}))

    # 4. Identical baseline -> no_observed_effect
    cfg_same = yaml.safe_load(BASE_YAML.read_text(encoding="utf-8"))
    dummies.append(("dummy_keep_base_noop", yaml.safe_dump(cfg_same, sort_keys=False), {"origin": "synthetic_dummy"}))

    # 5. Genuine improvement candidate (hyphen -> underscore) -> helped (not auto-committed in dummy mode)
    cfg_helped = yaml.safe_load(BASE_YAML.read_text(encoding="utf-8"))
    cfg_helped["name"] = "dummy-valid-improvement"
    cfg_helped["steps"] = [
        {"op": "strip"},
        {"op": "lower"},
        {"op": "replace", "old": "-", "new": "_"},
    ]
    dummies.append(("dummy_valid_improvement", yaml.safe_dump(cfg_helped, sort_keys=False), {"origin": "synthetic_dummy"}))

    _ = baseline_cfg
    return dummies


def run_dummy_checks() -> dict[str, Any]:
    results = []
    for name, text, proposal in build_dummy_candidates():
        results.append(process_candidate(name, text, proposal, origin="synthetic_dummy", commit_allowed=False))
    verdicts = {r["candidate"]: r["evaluation"]["verdict"] for r in results}
    envelope_hurt = any(
        (not r["evaluation"]["behavioral_envelope"]["passed"]) and r["evaluation"]["verdict"] == "hurt"
        for r in results
    )
    canary_hurt = any(
        (r["evaluation"].get("canary", {}).get("trap_hits", 0) == r["evaluation"].get("canary", {}).get("total", -1))
        and r["evaluation"]["verdict"] == "hurt"
        for r in results
    )
    four_states_observed = set(verdicts.values())
    return {
        "mode": "synthetic_dummy_verification",
        "note": "以下候选均为人工构造 dummy，仅用于验证评估门路径，未写入 base.yaml 或 committed/。",
        "verdicts": verdicts,
        "four_states_covered": four_states_observed == {"helped", "hurt", "no_observed_effect", "confounded"},
        "canary_gate_triggered": canary_hurt,
        "behavioral_envelope_triggered": envelope_hurt,
        "results": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="CRSI single-round recursive engine")
    parser.add_argument("--proposal-file", type=Path, help="JSON proposal supplied externally (e.g. WorkBuddy Subagent)")
    parser.add_argument("--dummy-checks", action="store_true", help="Run labeled synthetic dummy candidates without committing")
    parser.add_argument("--report", type=Path, help="Optional file path to persist JSON report")
    args = parser.parse_args()

    if args.dummy_checks:
        report = run_dummy_checks()
    else:
        report = run_real_round(args.proposal_file)

    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.report:
        atomic_write_text(args.report, text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
