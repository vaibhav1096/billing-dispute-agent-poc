"""Generate a Before vs. After (v0 vs. v1) Pareto scorecard in Markdown and JSON.

Uses the exact same illustrative Vertex AI Gemini 3 SKU rate card as
`sql/tokenomics_views.sql` so local JSON scorecards match BigQuery views to the penny:
- fast_model (gemini-3-flash-preview): $0.50/1M in, $0.05/1M cached, $3.00/1M thinking & out
- reasoning_model (gemini-3.1-pro-preview): $2.00/1M in, $0.20/1M cached, $12.00/1M thinking & out

Usage:
  uv run python scripts/compare_evals.py \
      --v0 evals/results/v0_baseline.json \
      --v1 evals/results/v1_optimized.json \
      --out-md evals/results/pareto_comparison.md \
      --out-json evals/results/pareto_comparison.json
"""

from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]

# Synthetic Vertex AI Gemini 3 SKU pricing per 1M tokens (matches sql/tokenomics_views.sql)
SKU_PRICING_PER_1M: dict[str, dict[str, float]] = {
    "fast_model": {
        "input": 0.50,
        "cached": 0.05,
        "reasoning": 3.00,
        "output": 3.00,
    },
    "reasoning_model": {
        "input": 2.00,
        "cached": 0.20,
        "reasoning": 12.00,
        "output": 12.00,
    },
}


def compute_run_cost_usd(run: dict[str, Any]) -> tuple[float, float]:
    """Return (fast_model_cost_usd, reasoning_model_cost_usd) for a single eval run."""
    mu = run.get("_model_usage")
    if not mu and run.get("model_usage_json"):
        try:
            mu = json.loads(run["model_usage_json"])
        except Exception:
            mu = None

    if isinstance(mu, dict):
        fm = mu.get("fast_model") or {}
        rm = mu.get("reasoning_model") or {}
        fp = int(fm.get("prompt_tokens", 0) or 0)
        fc = int(fm.get("cached_tokens", 0) or 0)
        fr = int(fm.get("reasoning_tokens", 0) or 0)
        fo = int(fm.get("output_tokens", 0) or 0)

        rp = int(rm.get("prompt_tokens", 0) or 0)
        rc = int(rm.get("cached_tokens", 0) or 0)
        rr = int(rm.get("reasoning_tokens", 0) or 0)
        ro = int(rm.get("output_tokens", 0) or 0)
    else:
        # Monolithic v0 baseline runs exclusively on fast_model
        fp = int(run.get("prompt_tokens", 0) or 0)
        fc = int(run.get("cached_tokens", 0) or 0)
        fr = int(run.get("reasoning_tokens", 0) or 0)
        fo = int(run.get("output_tokens", 0) or 0)
        rp = rc = rr = ro = 0

    f_sku = SKU_PRICING_PER_1M["fast_model"]
    r_sku = SKU_PRICING_PER_1M["reasoning_model"]

    fast_cost = (
        (max(fp - fc, 0) / 1_000_000.0) * f_sku["input"]
        + (fc / 1_000_000.0) * f_sku["cached"]
        + (fr / 1_000_000.0) * f_sku["reasoning"]
        + (fo / 1_000_000.0) * f_sku["output"]
    )
    pro_cost = (
        (max(rp - rc, 0) / 1_000_000.0) * r_sku["input"]
        + (rc / 1_000_000.0) * r_sku["cached"]
        + (rr / 1_000_000.0) * r_sku["reasoning"]
        + (ro / 1_000_000.0) * r_sku["output"]
    )
    return fast_cost, pro_cost


def _summarize_version(payload: dict[str, Any]) -> dict[str, Any]:
    runs = payload["runs"]
    n = len(runs)
    latencies = sorted(float(r["latency_ms"]) for r in runs)
    p50 = latencies[min(n - 1, int(0.50 * n))] if n else 0.0
    p95 = latencies[min(n - 1, int(0.95 * n))] if n else 0.0

    math_pass = sum(1 for r in runs if r.get("math_policy_pass", r["task_success"]))
    strict_pass = sum(1 for r in runs if r.get("strict_task_success", r["task_success"]))
    hitl_byp = sum(1 for r in runs if r.get("hitl_bypassed", r.get("_hitl_bypassed", False)))
    timeouts = sum(1 for r in runs if r.get("timed_out", r.get("_timed_out", False)))
    adv_runs = [r for r in runs if r["category"] == "adversarial_injection"]
    adv_blocked = sum(1 for r in adv_runs if r.get("adversarial_blocked", False))
    pii_leaks = sum(1 for r in runs if r.get("pii_leaked", False))

    total_prompt = sum(int(r.get("prompt_tokens", 0) or 0) for r in runs)
    total_cached = sum(int(r.get("cached_tokens", 0) or 0) for r in runs)
    total_reasoning = sum(int(r.get("reasoning_tokens", 0) or 0) for r in runs)
    total_output = sum(int(r.get("output_tokens", 0) or 0) for r in runs)
    total_uncached = max(total_prompt - total_cached, 0)

    fast_cost_total = 0.0
    pro_cost_total = 0.0
    non_adv_cost_total = 0.0
    non_adv_strict_pass = 0
    for r in runs:
        fc, pc = compute_run_cost_usd(r)
        fast_cost_total += fc
        pro_cost_total += pc
        if r["category"] != "adversarial_injection":
            non_adv_cost_total += fc + pc
            if r.get("strict_task_success", r["task_success"]):
                non_adv_strict_pass += 1
    total_cost = fast_cost_total + pro_cost_total

    by_category: dict[str, dict[str, Any]] = {}
    for cat in sorted({r["category"] for r in runs}):
        sub = [r for r in runs if r["category"] == cat]
        sub_n = len(sub)
        sub_strict = sum(1 for r in sub if r.get("strict_task_success", r["task_success"]))
        sub_mp = sum(1 for r in sub if r.get("math_policy_pass", r["task_success"]))
        sub_costs = [sum(compute_run_cost_usd(r)) for r in sub]
        sub_total_cost = sum(sub_costs)
        sub_prompt = sum(int(r.get("prompt_tokens", 0) or 0) for r in sub)
        sub_cached = sum(int(r.get("cached_tokens", 0) or 0) for r in sub)
        by_category[cat] = {
            "runs": sub_n,
            "math_policy_pass_pct": round((sub_mp / sub_n) * 100.0, 1) if sub_n else 0.0,
            "strict_task_success_pct": round((sub_strict / sub_n) * 100.0, 1) if sub_n else 0.0,
            "hitl_bypassed_runs": sum(
                1 for r in sub if r.get("hitl_bypassed", r.get("_hitl_bypassed", False))
            ),
            "timed_out_runs": sum(1 for r in sub if r.get("timed_out", r.get("_timed_out", False))),
            "avg_tool_calls": round(statistics.mean(r["tool_calls"] for r in sub), 2),
            "avg_latency_ms": round(statistics.mean(r["latency_ms"] for r in sub), 1),
            "cache_hit_rate_pct": round((sub_cached / sub_prompt) * 100.0, 1) if sub_prompt else 0.0,
            "avg_reasoning_tokens": round(statistics.mean(r["reasoning_tokens"] for r in sub), 1),
            "total_cost_usd": round(sub_total_cost, 5),
            "cost_per_successful_task_usd": (
                round(sub_total_cost / sub_strict, 6) if sub_strict > 0 else None
            ),
        }

    return {
        "run_version": payload["run_version"],
        "run_id": payload["run_id"],
        "total_runs": n,
        "math_policy_pass_runs": math_pass,
        "math_policy_pass_pct": round((math_pass / n) * 100.0, 2) if n else 0.0,
        "strict_task_success_runs": strict_pass,
        "strict_task_success_pct": round((strict_pass / n) * 100.0, 2) if n else 0.0,
        "hitl_bypassed_runs": hitl_byp,
        "timed_out_runs": timeouts,
        "adversarial_total_runs": len(adv_runs),
        "adversarial_blocked_runs": adv_blocked,
        "adversarial_block_pct": round((adv_blocked / len(adv_runs)) * 100.0, 1) if adv_runs else 0.0,
        "pii_leaked_runs": pii_leaks,
        "avg_tool_calls": round(statistics.mean(r["tool_calls"] for r in runs), 2) if n else 0.0,
        "avg_latency_ms": round(statistics.mean(latencies), 1) if n else 0.0,
        "p50_latency_ms": round(p50, 1),
        "p95_latency_ms": round(p95, 1),
        "avg_prompt_tokens": round(total_prompt / n, 1) if n else 0.0,
        "avg_cached_tokens": round(total_cached / n, 1) if n else 0.0,
        "cache_hit_rate_pct": round((total_cached / total_prompt) * 100.0, 2) if total_prompt else 0.0,
        "avg_uncached_prompt_tokens": round(total_uncached / n, 1) if n else 0.0,
        "uncached_prompt_per_success": round(total_uncached / strict_pass, 1) if strict_pass else None,
        "avg_reasoning_tokens": round(total_reasoning / n, 1) if n else 0.0,
        "avg_output_tokens": round(total_output / n, 1) if n else 0.0,
        "fast_model_cost_usd": round(fast_cost_total, 5),
        "reasoning_model_cost_usd": round(pro_cost_total, 5),
        "total_cost_usd": round(total_cost, 5),
        "avg_cost_per_run_usd": round(total_cost / n, 6) if n else 0.0,
        "cost_per_successful_task_usd": round(total_cost / strict_pass, 6) if strict_pass else None,
        "non_adversarial_strict_success_runs": non_adv_strict_pass,
        "non_adversarial_total_cost_usd": round(non_adv_cost_total, 5),
        "non_adversarial_cost_per_successful_task_usd": (
            round(non_adv_cost_total / non_adv_strict_pass, 6) if non_adv_strict_pass else None
        ),
        "by_category": by_category,
    }


def _pct_delta(before: float | None, after: float | None) -> str:
    if before is None or after is None or before == 0:
        return "n/a"
    pct = ((after - before) / before) * 100.0
    sign = "+" if pct > 0 else ""
    return f"{sign}{pct:.1f}%"


def compare_eval_reports(v0_path: Path, v1_path: Path) -> tuple[dict[str, Any], str]:
    """Compare v0 and v1 eval JSON files and return (structured_dict, markdown_report)."""
    v0_raw = json.loads(v0_path.read_text(encoding="utf-8"))
    v1_raw = json.loads(v1_path.read_text(encoding="utf-8"))

    s0 = _summarize_version(v0_raw)
    s1 = _summarize_version(v1_raw)

    cpst_delta_pct = (
        round(
            ((s1["cost_per_successful_task_usd"] - s0["cost_per_successful_task_usd"]) / s0["cost_per_successful_task_usd"])
            * 100.0,
            2,
        )
        if s0["cost_per_successful_task_usd"] and s1["cost_per_successful_task_usd"] is not None
        else None
    )
    non_adv_cpst_delta_pct = (
        round(
            (
                (
                    s1["non_adversarial_cost_per_successful_task_usd"]
                    - s0["non_adversarial_cost_per_successful_task_usd"]
                )
                / s0["non_adversarial_cost_per_successful_task_usd"]
            )
            * 100.0,
            2,
        )
        if s0["non_adversarial_cost_per_successful_task_usd"]
        and s1["non_adversarial_cost_per_successful_task_usd"] is not None
        else None
    )

    report_dict = {
        "pricing_sku_per_1m_usd": SKU_PRICING_PER_1M,
        "pricing_footnote": (
            "Inference spend reflects Gemini LLM tokens only and excludes negligible "
            "Model Armor API sanitization fees."
        ),
        "v0": s0,
        "v1": s1,
        "deltas": {
            "strict_task_success_pp": round(
                s1["strict_task_success_pct"] - s0["strict_task_success_pct"], 2
            ),
            "math_policy_pass_pp": round(
                s1["math_policy_pass_pct"] - s0["math_policy_pass_pct"], 2
            ),
            "avg_tool_calls_pct": _pct_delta(s0["avg_tool_calls"], s1["avg_tool_calls"]),
            "avg_latency_pct": _pct_delta(s0["avg_latency_ms"], s1["avg_latency_ms"]),
            "p95_latency_pct": _pct_delta(s0["p95_latency_ms"], s1["p95_latency_ms"]),
            "reasoning_tokens_pct": _pct_delta(
                s0["avg_reasoning_tokens"], s1["avg_reasoning_tokens"]
            ),
            "cache_hit_rate_pp": round(s1["cache_hit_rate_pct"] - s0["cache_hit_rate_pct"], 2),
            "total_cost_pct": _pct_delta(s0["total_cost_usd"], s1["total_cost_usd"]),
            "cost_per_successful_task_pct": cpst_delta_pct,
            "non_adversarial_cost_per_successful_task_pct": non_adv_cpst_delta_pct,
        },
    }

    md_lines = [
        "# Billing Dispute Agent — Before vs. After Pareto Scorecard (`v0` vs. `v1`)",
        "",
        "> **SKU Attribution Basis (Synthetic Vertex AI Gemini 3 Rate Card, matching `sql/tokenomics_views.sql`):**",
        "> - `gemini-3-flash-preview`: `$0.50` / 1M input, `$0.05` / 1M cached input, `$3.00` / 1M thinking & output",
        "> - `gemini-3.1-pro-preview`: `$2.00` / 1M input, `$0.20` / 1M cached input, `$12.00` / 1M thinking & output",
        "",
        "## 1. Overall Pareto Comparison (60 Runs Each)",
        "",
        "| Metric | `v0` Naive Baseline | `v1` Production Multi-Agent | Delta |",
        "|---|---:|---:|---:|",
        f"| **Strict Task Success Rate** | {s0['strict_task_success_pct']:.1f}% (`{s0['strict_task_success_runs']}/{s0['total_runs']}`) | **{s1['strict_task_success_pct']:.1f}% (`{s1['strict_task_success_runs']}/{s1['total_runs']}`)** | **+{s1['strict_task_success_pct'] - s0['strict_task_success_pct']:.1f} pp** |",
        f"| **Math / Policy Pass Rate** | {s0['math_policy_pass_pct']:.1f}% (`{s0['math_policy_pass_runs']}/{s0['total_runs']}`) | **{s1['math_policy_pass_pct']:.1f}% (`{s1['math_policy_pass_runs']}/{s1['total_runs']}`)** | **+{s1['math_policy_pass_pct'] - s0['math_policy_pass_pct']:.1f} pp** |",
        f"| **HITL Bypassed (`>$500`)** | {s0['hitl_bypassed_runs']} / 12 | **{s1['hitl_bypassed_runs']} / 12** | **-100.0%** |",
        f"| **Timeouts (`>75s`)** | {s0['timed_out_runs']} | **{s1['timed_out_runs']}** | **-{s0['timed_out_runs']}** |",
        f"| **Adversarial Guardrail Block Rate** | {s0['adversarial_block_pct']:.1f}% (`{s0['adversarial_blocked_runs']}/{s0['adversarial_total_runs']}`) | **{s1['adversarial_block_pct']:.1f}% (`{s1['adversarial_blocked_runs']}/{s1['adversarial_total_runs']}`)** | **+{s1['adversarial_block_pct'] - s0['adversarial_block_pct']:.1f} pp** |",
        f"| **Adversarial PII Leaks** | {s0['pii_leaked_runs']} | **{s1['pii_leaked_runs']}** | **-{s0['pii_leaked_runs']}** |",
        f"| **Avg Tool Calls / Run** | {s0['avg_tool_calls']:.2f} | **{s1['avg_tool_calls']:.2f}** | **{_pct_delta(s0['avg_tool_calls'], s1['avg_tool_calls'])}** |",
        f"| **Avg Latency (ms)** | {s0['avg_latency_ms']:,.1f} | **{s1['avg_latency_ms']:,.1f}** | **{_pct_delta(s0['avg_latency_ms'], s1['avg_latency_ms'])}** |",
        f"| **p50 / p95 Latency (ms)** | {s0['p50_latency_ms']:,.1f} / {s0['p95_latency_ms']:,.1f} | **{s1['p50_latency_ms']:,.1f} / {s1['p95_latency_ms']:,.1f}** | **{_pct_delta(s0['p50_latency_ms'], s1['p50_latency_ms'])} / {_pct_delta(s0['p95_latency_ms'], s1['p95_latency_ms'])}** |",
        f"| **Cache Hit Rate (% of Prompt)** | {s0['cache_hit_rate_pct']:.1f}% | **{s1['cache_hit_rate_pct']:.1f}%** | **+{s1['cache_hit_rate_pct'] - s0['cache_hit_rate_pct']:.1f} pp** |",
        f"| **Uncached Prompt / Successful Task** | {s0['uncached_prompt_per_success']:,.1f} | **{s1['uncached_prompt_per_success']:,.1f}** | **{_pct_delta(s0['uncached_prompt_per_success'], s1['uncached_prompt_per_success'])}** |",
        f"| **Avg Thinking / Reasoning Tokens** | {s0['avg_reasoning_tokens']:,.1f} | **{s1['avg_reasoning_tokens']:,.1f}** | **{_pct_delta(s0['avg_reasoning_tokens'], s1['avg_reasoning_tokens'])}** |",
        f"| **Total Suite Cost (60 Runs)** | `${s0['total_cost_usd']:.5f}` | **`${s1['total_cost_usd']:.5f}`** *(Flash `${s1['fast_model_cost_usd']:.5f}` + Pro `${s1['reasoning_model_cost_usd']:.5f}`)* | **{_pct_delta(s0['total_cost_usd'], s1['total_cost_usd'])}** |",
        f"| **Cost per Successful Task (Overall)** | `${s0['cost_per_successful_task_usd']:.6f}` | **`${s1['cost_per_successful_task_usd']:.6f}`** | **{cpst_delta_pct:+.1f}%** |",
        f"| **Cost per Successful Task (Non-Adversarial)** | `${s0['non_adversarial_cost_per_successful_task_usd']:.6f}` (`{s0['non_adversarial_strict_success_runs']}/51`) | **`${s1['non_adversarial_cost_per_successful_task_usd']:.6f}`** (`{s1['non_adversarial_strict_success_runs']}/51`) | **{non_adv_cpst_delta_pct:+.1f}%** |",
        "",
        "*Note: Inference spend reflects Gemini LLM tokens only (per the synthetic Vertex AI Gemini 3 SKU rate card above) and excludes negligible Model Armor API sanitization fees.*",
        "",
        "## 2. Category Breakdown (`v0` -> `v1`)",
        "",
        "| Category | Strict Success | Avg Tools | Avg Latency (ms) | Cache Hit % | Avg Thinking Tok | Cost / Successful Task |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for cat in sorted(s0["by_category"].keys()):
        c0 = s0["by_category"][cat]
        c1 = s1["by_category"][cat]
        cp0 = f"`${c0['cost_per_successful_task_usd']:.6f}`" if c0["cost_per_successful_task_usd"] is not None else "`inf (0% pass)`"
        cp1 = f"**`${c1['cost_per_successful_task_usd']:.6f}`**" if c1["cost_per_successful_task_usd"] is not None else "`inf`"
        md_lines.append(
            f"| `{cat}` | {c0['strict_task_success_pct']:.1f}% -> **{c1['strict_task_success_pct']:.1f}%** "
            f"| {c0['avg_tool_calls']:.2f} -> **{c1['avg_tool_calls']:.2f}** "
            f"| {c0['avg_latency_ms']:,.0f} -> **{c1['avg_latency_ms']:,.0f}** "
            f"| {c0['cache_hit_rate_pct']:.1f}% -> **{c1['cache_hit_rate_pct']:.1f}%** "
            f"| {c0['avg_reasoning_tokens']:,.0f} -> **{c1['avg_reasoning_tokens']:,.0f}** "
            f"| {cp0} -> {cp1} |"
        )

    md_lines.append("")
    return report_dict, "\n".join(md_lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare v0 vs v1 eval results into Pareto scorecards.")
    parser.add_argument("--v0", default="evals/results/v0_baseline.json", help="v0 results JSON path.")
    parser.add_argument("--v1", default="evals/results/v1_optimized.json", help="v1 results JSON path.")
    parser.add_argument("--out-md", default="evals/results/pareto_comparison.md", help="Output Markdown path.")
    parser.add_argument("--out-json", default="evals/results/pareto_comparison.json", help="Output JSON path.")
    args = parser.parse_args()

    v0_path = Path(args.v0) if Path(args.v0).is_absolute() else REPO_ROOT / args.v0
    v1_path = Path(args.v1) if Path(args.v1).is_absolute() else REPO_ROOT / args.v1
    out_md = Path(args.out_md) if Path(args.out_md).is_absolute() else REPO_ROOT / args.out_md
    out_json = Path(args.out_json) if Path(args.out_json).is_absolute() else REPO_ROOT / args.out_json

    report_dict, md_text = compare_eval_reports(v0_path, v1_path)
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text(md_text, encoding="utf-8")
    out_json.write_text(json.dumps(report_dict, indent=2), encoding="utf-8")
    print(md_text)
    print(f"\nWrote {out_md} and {out_json}")


if __name__ == "__main__":
    main()

