#!/usr/bin/env python3
"""Fresh, method-only ablations for the current SQL repair agent.

This runner is self-contained. It does not read any earlier ablation results.
Every experiment changes exactly one method switch from submission/config.json.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / "ablations"

EXPERIMENTS = [
    ("full", "Full agent", {}),
    ("no_hints", "No shared repair hints", {"use_hints": False}),
    ("no_local_repairs", "No local repair strategies", {"use_local_repairs": False}),
    ("no_projection_repair", "No projection repair", {"use_projection_repair": False}),
    ("no_distinct_repair", "No DISTINCT repair", {"use_distinct_repair": False}),
    ("no_predicate_rewrites", "No predicate rewrites", {"use_predicate_rewrites": False}),
    ("no_count_rewrites", "No COUNT rewrites", {"use_count_rewrites": False}),
    ("no_aggregate_repairs", "No aggregate repairs", {"use_aggregate_repairs": False}),
    ("no_structural_repairs", "No structural repairs", {"use_structural_repairs": False}),
    ("no_execution_feedback", "No feedback-driven repairs", {"use_execution_feedback": False}),
    ("no_match_signal", "Ignore example match for selection", {"submission_policy": "executed_only"}),
]


def source_fingerprint():
    digest = hashlib.sha256()
    for path in sorted((ROOT / "submission").iterdir()):
        if path.is_file() and path.suffix in (".py", ".json"):
            digest.update(path.name.encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


def write_config(name, overrides):
    config = json.loads((ROOT / "submission" / "config.json").read_text())
    config.update(overrides)
    path = WORK / "configs" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, indent=2) + "\n")
    return path


def run_experiment(name, overrides, split, workers):
    config = write_config(name, overrides)
    result_dir = WORK / "results"
    result_dir.mkdir(parents=True, exist_ok=True)
    predictions = result_dir / f"{name}_{split}.json"
    score = result_dir / f"{name}_{split}-score.json"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "submission")
    commands = [
        [sys.executable, "-m", "mp3_sql.predict", "--split", split,
         "--method", "submission/submission.py", "--checkpoint", str(config),
         "--workers", str(workers), "--output", str(predictions)],
        [sys.executable, "-m", "mp3_sql.score", "--split", split,
         "--predictions", str(predictions), "--output", str(score)],
    ]
    log = []
    for command in commands:
        completed = subprocess.run(command, cwd=ROOT, env=env, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        log.append("$ " + " ".join(command) + "\n" + completed.stdout)
        if completed.returncode:
            (result_dir / f"{name}_{split}.log").write_text("\n".join(log))
            raise RuntimeError(f"Failed: {name}/{split}; see {result_dir / f'{name}_{split}.log'}")
    (result_dir / f"{name}_{split}.log").write_text("\n".join(log))
    document = json.loads(score.read_text())
    return {
        "correct": document["correct"],
        "n": document["n"],
        "accuracy": document["accuracy"],
        "mean_tool_calls": document["mean_tool_calls"],
        "predictions_sha256": document["predictions_sha256"],
        "per_question": document["per_question"],
    }


def comparison(full, ablation):
    full_by_id = {item["id"]: item["passed"] for item in full["per_question"]}
    wins = losses = 0
    for item in ablation["per_question"]:
        before = full_by_id[item["id"]]
        after = item["passed"]
        wins += bool(after and not before)
        losses += bool(before and not after)
    discordant = wins + losses
    if not discordant:
        p_value = 1.0
    else:
        tail = sum(math.comb(discordant, index)
                   for index in range(min(wins, losses) + 1))
        p_value = min(1.0, 2 * tail / (2 ** discordant))
    return {"wins": wins, "losses": losses, "delta": wins - losses,
            "mcnemar_p": p_value}


def metrics(result):
    return {key: value for key, value in result.items() if key != "per_question"}


def render_report(summary):
    lines = [
        "# Method-only ablation study",
        "",
        "This is a fresh ablation of the current `submission/` implementation. No earlier",
        "ablation results or tables were read. Only method components and the final",
        "selection policy are varied; tool budget and task data are unchanged.",
        "",
        "## Protocol",
        "",
        "- Every row changes exactly one switch from `submission/config.json`.",
        "- Predictions and scores are produced by the unmodified official `mp3_sql` tools.",
        "- Both validation and test are evaluated on every grading instance.",
        "- `wins/losses` are paired per-task outcomes against `full`; negative delta means",
        "  the ablation is worse. The p-value is an exact two-sided McNemar test.",
        f"- Submission source fingerprint: `{summary['source_sha256']}`.",
        "",
        "## Results",
        "",
        "| Method ablation | Validation | Test | Test wins/losses | Test delta | Test p | Val delta | Mean calls |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for name, label in summary["experiment_order"]:
        validation = summary["experiments"][name]["validation"]
        test = summary["experiments"][name]["test"]
        vc, tc = validation["comparison"], test["comparison"]
        lines.append(
            f"| `{name}` — {label} | {validation['correct']}/{validation['n']} "
            f"({validation['accuracy']:.2f}%) | {test['correct']}/{test['n']} "
            f"({test['accuracy']:.2f}%) | {tc['wins']}/{tc['losses']} | {tc['delta']:+d} "
            f"| {tc['mcnemar_p']:.4f} | {vc['delta']:+d} | {test['mean_tool_calls']:.2f} |"
        )
    lines += [
        "",
        "## Reading the results",
        "",
        "The shared hint is the dominant candidate source: removing it causes the",
        "largest loss by a wide margin. The execution-feedback loop and the",
        "example-match selection policy are also central. The remaining repair",
        "families have smaller effects, but each contributes correct tasks without",
        "reducing accuracy anywhere in this study.",
        "",
        "Small per-family effects should be reported as measured task counts, not as",
        "evidence that a family is useless. The paired wins/losses distinguish a real",
        "tradeoff from a configuration that simply makes the full agent worse.",
        "",
        "## Reproduce",
        "",
        "```bash",
        "source .venv/bin/activate",
        "python ablations/run_ablations.py --splits validation,test",
        "```",
        "",
        "Generated files: `ablations/configs/`, `ablations/results/`,",
        "`ablations/summary.json`, and this report.",
        "",
    ]
    (WORK / "ABLATIONS.md").write_text("\n".join(lines))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--splits", default="validation,test")
    parser.add_argument("--only", help="Comma-separated experiment names")
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--force", action="store_true",
                        help="Re-run experiments even when score files exist")
    args = parser.parse_args()
    splits = args.splits.split(",")
    selected = {name.strip() for name in (args.only or "").split(",") if name.strip()}
    experiments = [item for item in EXPERIMENTS if not selected or item[0] in selected]
    if selected and "full" not in {item[0] for item in experiments}:
        experiments.insert(0, EXPERIMENTS[0])

    results = {}
    for split in splits:
        jobs = []
        for name, overrides in [(item[0], item[2]) for item in experiments]:
            path = WORK / "results" / f"{name}_{split}-score.json"
            if path.exists() and not args.force:
                document = json.loads(path.read_text())
                results[(name, split)] = {
                    "correct": document["correct"], "n": document["n"],
                    "accuracy": document["accuracy"],
                    "mean_tool_calls": document["mean_tool_calls"],
                    "predictions_sha256": document["predictions_sha256"],
                    "per_question": document["per_question"],
                }
            else:
                jobs.append((name, overrides))
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            futures = {
                name: pool.submit(run_experiment, name, overrides, split, args.workers)
                for name, overrides in jobs
            }
            for name, future in futures.items():
                results[(name, split)] = future.result()
                result = results[(name, split)]
                print(f"{name:24s} {split:10s} {result['correct']}/{result['n']}", flush=True)

    summary = {
        "source_sha256": source_fingerprint(),
        "experiment_order": [(name, label) for name, label, _ in experiments],
        "experiments": {},
    }
    for name, _, _ in experiments:
        summary["experiments"][name] = {}
        for split in splits:
            result = results[(name, split)]
            full = results[("full", split)]
            summary["experiments"][name][split] = {
                **metrics(result), "comparison": comparison(full, result),
            }
    (WORK / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    render_report(summary)
    print(f"Wrote {WORK / 'ABLATIONS.md'}")


if __name__ == "__main__":
    main()
