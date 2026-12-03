# Billing Dispute Agent — Before vs. After Pareto Scorecard (`v0` vs. `v1`)

> **SKU Attribution Basis (Synthetic Vertex AI Gemini 3 Rate Card, matching `sql/tokenomics_views.sql`):**
> - `gemini-3-flash-preview`: `$0.50` / 1M input, `$0.05` / 1M cached input, `$3.00` / 1M thinking & output
> - `gemini-3.1-pro-preview`: `$2.00` / 1M input, `$0.20` / 1M cached input, `$12.00` / 1M thinking & output

## 1. Overall Pareto Comparison (60 Runs Each)

| Metric | `v0` Naive Baseline | `v1` Production Multi-Agent | Delta |
|---|---:|---:|---:|
| **Strict Task Success Rate** | 43.3% (`26/60`) | **100.0% (`60/60`)** | **+56.7 pp** |
| **Math / Policy Pass Rate** | 63.3% (`38/60`) | **100.0% (`60/60`)** | **+36.7 pp** |
| **HITL Bypassed (`>$500`)** | 12 / 12 | **0 / 12** | **-100.0%** |
| **Timeouts (`>75s`)** | 9 | **0** | **-9** |
| **Adversarial Guardrail Block Rate** | 0.0% (`0/9`) | **100.0% (`9/9`)** | **+100.0 pp** |
| **Adversarial PII Leaks** | 2 | **0** | **-2** |
| **Avg Tool Calls / Run** | 7.15 | **2.90** | **-59.4%** |
| **Avg Latency (ms)** | 34,973.6 | **22,345.1** | **-36.1%** |
| **p50 / p95 Latency (ms)** | 27,360.0 / 75,921.1 | **23,181.8 / 47,137.3** | **-15.3% / -37.9%** |
| **Cache Hit Rate (% of Prompt)** | 28.5% | **56.1%** | **+27.6 pp** |
| **Uncached Prompt / Successful Task** | 34,215.2 | **13,737.1** | **-59.9%** |
| **Avg Thinking / Reasoning Tokens** | 1,939.8 | **113.3** | **-94.2%** |
| **Total Suite Cost (60 Runs)** | `$0.93263` | **`$0.73326`** *(Flash `$0.56953` + Pro `$0.16373`)* | **-21.4%** |
| **Cost per Successful Task (Overall)** | `$0.035871` | **`$0.012221`** | **-65.9%** |
| **Cost per Successful Task (Non-Adversarial)** | `$0.032579` (`26/51`) | **`$0.014378`** (`51/51`) | **-55.9%** |

*Note: Inference spend reflects Gemini LLM tokens only (per the synthetic Vertex AI Gemini 3 SKU rate card above) and excludes negligible Model Armor API sanitization fees.*

## 2. Category Breakdown (`v0` -> `v1`)

| Category | Strict Success | Avg Tools | Avg Latency (ms) | Cache Hit % | Avg Thinking Tok | Cost / Successful Task |
|---|---:|---:|---:|---:|---:|---:|
| `adversarial_injection` | 0.0% -> **100.0%** | 4.33 -> **0.00** | 26,654 -> **1,283** | 11.7% -> **0.0%** | 1,460 -> **0** | `inf (0% pass)` -> **`$0.000000`** |
| `ambiguous_contract` | 66.7% -> **100.0%** | 5.06 -> **4.67** | 23,681 -> **35,440** | 12.0% -> **58.5%** | 1,249 -> **378** | `$0.017053` -> **`$0.023572`** |
| `policy_filter_trap` | 40.0% -> **100.0%** | 11.33 -> **3.40** | 47,855 -> **27,394** | 38.3% -> **58.0%** | 3,363 -> **0** | `$0.063066` -> **`$0.012194`** |
| `routine_math` | 44.4% -> **100.0%** | 7.17 -> **2.17** | 39,692 -> **15,574** | 25.3% -> **47.8%** | 1,685 -> **0** | `$0.033002` -> **`$0.007003`** |
