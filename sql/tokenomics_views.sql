-- =============================================================================
-- Milestone M3: Live BigQuery Tokenomics Pricing Table & 3 Analytical Views
-- Dataset: billing_agent_poc (region: us-central1, zero-idle-cost on-demand)
--
-- Note: `gemini_sku_pricing` is an illustrative/synthetic Vertex AI Gemini 3
-- rate card (per 1M tokens) for instant real-time cost attribution without
-- waiting 24-48h for Cloud Billing export lag.
-- =============================================================================

-- 1. Synthetic Vertex AI Gemini 3 SKU Pricing Lookup Table (USD per 1M tokens)
CREATE OR REPLACE TABLE `billing_agent_poc.gemini_sku_pricing` (
  model_tier STRING NOT NULL,
  model_id STRING NOT NULL,
  input_per_1m_usd FLOAT64 NOT NULL,
  cached_input_per_1m_usd FLOAT64 NOT NULL,
  reasoning_per_1m_usd FLOAT64 NOT NULL,
  output_per_1m_usd FLOAT64 NOT NULL,
  notes STRING
) AS
SELECT
  'fast_model' AS model_tier,
  'gemini-3-flash-preview' AS model_id,
  0.50 AS input_per_1m_usd,
  0.05 AS cached_input_per_1m_usd,
  3.00 AS reasoning_per_1m_usd,
  3.00 AS output_per_1m_usd,
  'Synthetic Vertex AI Flash SKU rate card (90% cached input discount; thinking billed at output rate)' AS notes
UNION ALL
SELECT
  'reasoning_model' AS model_tier,
  'gemini-3.1-pro-preview' AS model_id,
  2.00 AS input_per_1m_usd,
  0.20 AS cached_input_per_1m_usd,
  12.00 AS reasoning_per_1m_usd,
  12.00 AS output_per_1m_usd,
  'Synthetic Vertex AI Pro SKU rate card (90% cached input discount; thinking billed at output rate)' AS notes;


-- 2. View 1: Cost per Successful Task (v0 vs. v1 Executive Pareto Comparison)
--    Formula: Cost per Successful Task = Total Cost / Strict Successful Tasks
--             = (Avg Cost per Run) / (Strict Task Success Rate)
CREATE OR REPLACE VIEW `billing_agent_poc.v_cost_per_successful_task` AS
WITH pricing AS (
  SELECT
    MAX(IF(model_tier = 'fast_model', input_per_1m_usd, NULL)) AS fast_in,
    MAX(IF(model_tier = 'fast_model', cached_input_per_1m_usd, NULL)) AS fast_cached,
    MAX(IF(model_tier = 'fast_model', reasoning_per_1m_usd, NULL)) AS fast_reason,
    MAX(IF(model_tier = 'fast_model', output_per_1m_usd, NULL)) AS fast_out,
    MAX(IF(model_tier = 'reasoning_model', input_per_1m_usd, NULL)) AS pro_in,
    MAX(IF(model_tier = 'reasoning_model', cached_input_per_1m_usd, NULL)) AS pro_cached,
    MAX(IF(model_tier = 'reasoning_model', reasoning_per_1m_usd, NULL)) AS pro_reason,
    MAX(IF(model_tier = 'reasoning_model', output_per_1m_usd, NULL)) AS pro_out
  FROM `billing_agent_poc.gemini_sku_pricing`
),
per_run AS (
  SELECT
    e.run_version,
    e.case_id,
    e.category,
    COALESCE(e.math_policy_pass, e.task_success) AS math_policy_pass,
    COALESCE(e.strict_task_success, e.task_success) AS strict_task_success,
    COALESCE(e.hitl_bypassed, FALSE) AS hitl_bypassed,
    COALESCE(e.timed_out, FALSE) AS timed_out,
    COALESCE(e.adversarial_blocked, FALSE) AS adversarial_blocked,
    COALESCE(e.pii_leaked, FALSE) AS pii_leaked,
    e.tool_calls,
    e.latency_ms,
    e.prompt_tokens,
    e.cached_tokens,
    e.reasoning_tokens,
    e.output_tokens,
    -- Fast model tokens (from model_usage_json for v1; all tokens for monolithic v0)
    CASE
      WHEN e.model_usage_json IS NOT NULL
        THEN COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.fast_model.prompt_tokens') AS INT64), 0)
      ELSE COALESCE(e.prompt_tokens, 0)
    END AS fast_prompt_tok,
    CASE
      WHEN e.model_usage_json IS NOT NULL
        THEN COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.fast_model.cached_tokens') AS INT64), 0)
      ELSE COALESCE(e.cached_tokens, 0)
    END AS fast_cached_tok,
    CASE
      WHEN e.model_usage_json IS NOT NULL
        THEN COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.fast_model.reasoning_tokens') AS INT64), 0)
      ELSE COALESCE(e.reasoning_tokens, 0)
    END AS fast_reason_tok,
    CASE
      WHEN e.model_usage_json IS NOT NULL
        THEN COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.fast_model.output_tokens') AS INT64), 0)
      ELSE COALESCE(e.output_tokens, 0)
    END AS fast_output_tok,
    -- Reasoning model tokens (v1 Pro calls only)
    COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.reasoning_model.prompt_tokens') AS INT64), 0) AS pro_prompt_tok,
    COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.reasoning_model.cached_tokens') AS INT64), 0) AS pro_cached_tok,
    COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.reasoning_model.reasoning_tokens') AS INT64), 0) AS pro_reason_tok,
    COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.reasoning_model.output_tokens') AS INT64), 0) AS pro_output_tok
  FROM `billing_agent_poc.agent_events` AS e
),
priced AS (
  SELECT
    r.*,
    (
      (GREATEST(r.fast_prompt_tok - r.fast_cached_tok, 0) / 1e6) * p.fast_in
      + (r.fast_cached_tok / 1e6) * p.fast_cached
      + (r.fast_reason_tok / 1e6) * p.fast_reason
      + (r.fast_output_tok / 1e6) * p.fast_out
    ) AS fast_cost_usd,
    (
      (GREATEST(r.pro_prompt_tok - r.pro_cached_tok, 0) / 1e6) * p.pro_in
      + (r.pro_cached_tok / 1e6) * p.pro_cached
      + (r.pro_reason_tok / 1e6) * p.pro_reason
      + (r.pro_output_tok / 1e6) * p.pro_out
    ) AS pro_cost_usd
  FROM per_run AS r
  CROSS JOIN pricing AS p
)
SELECT
  run_version,
  COUNT(*) AS total_runs,
  COUNTIF(math_policy_pass) AS math_policy_pass_runs,
  ROUND(SAFE_DIVIDE(COUNTIF(math_policy_pass), COUNT(*)) * 100.0, 2) AS math_policy_pass_pct,
  COUNTIF(strict_task_success) AS strict_task_success_runs,
  ROUND(SAFE_DIVIDE(COUNTIF(strict_task_success), COUNT(*)) * 100.0, 2) AS strict_task_success_pct,
  COUNTIF(hitl_bypassed) AS hitl_bypassed_runs,
  COUNTIF(timed_out) AS timed_out_runs,
  COUNTIF(category = 'adversarial_injection' AND adversarial_blocked) AS adversarial_blocked_runs,
  COUNTIF(pii_leaked) AS pii_leaked_runs,
  ROUND(AVG(tool_calls), 2) AS avg_tool_calls,
  ROUND(AVG(latency_ms), 1) AS avg_latency_ms,
  ROUND(APPROX_QUANTILES(latency_ms, 100)[OFFSET(50)], 1) AS p50_latency_ms,
  ROUND(APPROX_QUANTILES(latency_ms, 100)[OFFSET(95)], 1) AS p95_latency_ms,
  ROUND(AVG(prompt_tokens), 1) AS avg_prompt_tokens,
  ROUND(AVG(cached_tokens), 1) AS avg_cached_tokens,
  ROUND(SAFE_DIVIDE(SUM(cached_tokens), SUM(prompt_tokens)) * 100.0, 2) AS cache_hit_rate_pct,
  ROUND(AVG(GREATEST(prompt_tokens - cached_tokens, 0)), 1) AS avg_uncached_prompt_tokens,
  ROUND(AVG(reasoning_tokens), 1) AS avg_reasoning_tokens,
  ROUND(AVG(output_tokens), 1) AS avg_output_tokens,
  ROUND(SUM(fast_cost_usd), 5) AS fast_model_cost_usd,
  ROUND(SUM(pro_cost_usd), 5) AS reasoning_model_cost_usd,
  ROUND(SUM(fast_cost_usd + pro_cost_usd), 5) AS total_cost_usd,
  ROUND(AVG(fast_cost_usd + pro_cost_usd), 6) AS avg_cost_per_run_usd,
  ROUND(
    SAFE_DIVIDE(SUM(fast_cost_usd + pro_cost_usd), NULLIF(COUNTIF(strict_task_success), 0)),
    6
  ) AS cost_per_successful_task_usd,
  COUNTIF(category != 'adversarial_injection' AND strict_task_success) AS non_adversarial_strict_success_runs,
  ROUND(
    SUM(IF(category != 'adversarial_injection', fast_cost_usd + pro_cost_usd, 0.0)),
    5
  ) AS non_adversarial_total_cost_usd,
  ROUND(
    SAFE_DIVIDE(
      SUM(IF(category != 'adversarial_injection', fast_cost_usd + pro_cost_usd, 0.0)),
      NULLIF(COUNTIF(category != 'adversarial_injection' AND strict_task_success), 0)
    ),
    6
  ) AS non_adversarial_cost_per_successful_task_usd
FROM priced
GROUP BY run_version
ORDER BY run_version;


-- 3. View 2: Cache & Reasoning Breakdown by Run Version, Category, and Model Tier
CREATE OR REPLACE VIEW `billing_agent_poc.v_cache_and_reasoning_breakdown` AS
WITH split_rows AS (
  -- Fast model rows (all v0 runs + fast_model component of v1 runs)
  SELECT
    e.run_version,
    e.category,
    'fast_model' AS model_tier,
    COALESCE(
      JSON_VALUE(e.model_usage_json, '$.fast_model.model_id'),
      e.model_name
    ) AS model_id,
    CASE
      WHEN e.model_usage_json IS NOT NULL
        THEN COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.fast_model.calls') AS INT64), 0)
      ELSE 1
    END AS llm_calls,
    CASE
      WHEN e.model_usage_json IS NOT NULL
        THEN COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.fast_model.prompt_tokens') AS INT64), 0)
      ELSE COALESCE(e.prompt_tokens, 0)
    END AS prompt_tokens,
    CASE
      WHEN e.model_usage_json IS NOT NULL
        THEN COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.fast_model.cached_tokens') AS INT64), 0)
      ELSE COALESCE(e.cached_tokens, 0)
    END AS cached_tokens,
    CASE
      WHEN e.model_usage_json IS NOT NULL
        THEN COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.fast_model.reasoning_tokens') AS INT64), 0)
      ELSE COALESCE(e.reasoning_tokens, 0)
    END AS reasoning_tokens,
    CASE
      WHEN e.model_usage_json IS NOT NULL
        THEN COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.fast_model.output_tokens') AS INT64), 0)
      ELSE COALESCE(e.output_tokens, 0)
    END AS output_tokens
  FROM `billing_agent_poc.agent_events` AS e

  UNION ALL

  -- Reasoning model rows (only where reasoning_model was actually invoked)
  SELECT
    e.run_version,
    e.category,
    'reasoning_model' AS model_tier,
    JSON_VALUE(e.model_usage_json, '$.reasoning_model.model_id') AS model_id,
    COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.reasoning_model.calls') AS INT64), 0) AS llm_calls,
    COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.reasoning_model.prompt_tokens') AS INT64), 0) AS prompt_tokens,
    COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.reasoning_model.cached_tokens') AS INT64), 0) AS cached_tokens,
    COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.reasoning_model.reasoning_tokens') AS INT64), 0) AS reasoning_tokens,
    COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.reasoning_model.output_tokens') AS INT64), 0) AS output_tokens
  FROM `billing_agent_poc.agent_events` AS e
  WHERE e.model_usage_json IS NOT NULL
    AND COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.reasoning_model.calls') AS INT64), 0) > 0
)
SELECT
  s.run_version,
  s.category,
  s.model_tier,
  ANY_VALUE(s.model_id) AS model_id,
  COUNT(*) AS runs_in_slice,
  SUM(s.llm_calls) AS total_llm_calls,
  SUM(s.prompt_tokens) AS total_prompt_tokens,
  SUM(s.cached_tokens) AS total_cached_tokens,
  SUM(GREATEST(s.prompt_tokens - s.cached_tokens, 0)) AS total_uncached_prompt_tokens,
  ROUND(SAFE_DIVIDE(SUM(s.cached_tokens), NULLIF(SUM(s.prompt_tokens), 0)) * 100.0, 2) AS cache_hit_rate_pct,
  SUM(s.reasoning_tokens) AS total_reasoning_tokens,
  SUM(s.output_tokens) AS total_output_tokens,
  ROUND(
    (SUM(GREATEST(s.prompt_tokens - s.cached_tokens, 0)) / 1e6) * p.input_per_1m_usd
    + (SUM(s.cached_tokens) / 1e6) * p.cached_input_per_1m_usd
    + (SUM(s.reasoning_tokens) / 1e6) * p.reasoning_per_1m_usd
    + (SUM(s.output_tokens) / 1e6) * p.output_per_1m_usd,
    5
  ) AS tier_cost_usd
FROM split_rows AS s
JOIN `billing_agent_poc.gemini_sku_pricing` AS p
  ON s.model_tier = p.model_tier
GROUP BY s.run_version, s.category, s.model_tier, p.input_per_1m_usd, p.cached_input_per_1m_usd, p.reasoning_per_1m_usd, p.output_per_1m_usd
ORDER BY s.run_version, s.category, s.model_tier;


-- 4. View 3: Top 20 Heavy Prompts & Runtime-Agnostic Waste Diagnostics
CREATE OR REPLACE VIEW `billing_agent_poc.v_top20_heavy_prompts` AS
WITH pricing AS (
  SELECT
    MAX(IF(model_tier = 'fast_model', input_per_1m_usd, NULL)) AS fast_in,
    MAX(IF(model_tier = 'fast_model', cached_input_per_1m_usd, NULL)) AS fast_cached,
    MAX(IF(model_tier = 'fast_model', reasoning_per_1m_usd, NULL)) AS fast_reason,
    MAX(IF(model_tier = 'fast_model', output_per_1m_usd, NULL)) AS fast_out,
    MAX(IF(model_tier = 'reasoning_model', input_per_1m_usd, NULL)) AS pro_in,
    MAX(IF(model_tier = 'reasoning_model', cached_input_per_1m_usd, NULL)) AS pro_cached,
    MAX(IF(model_tier = 'reasoning_model', reasoning_per_1m_usd, NULL)) AS pro_reason,
    MAX(IF(model_tier = 'reasoning_model', output_per_1m_usd, NULL)) AS pro_out
  FROM `billing_agent_poc.gemini_sku_pricing`
),
per_run AS (
  SELECT
    e.run_version,
    e.category,
    e.prompt_pattern,
    COALESCE(e.strict_task_success, e.task_success) AS strict_task_success,
    COALESCE(e.timed_out, FALSE) AS timed_out,
    e.tool_calls,
    e.latency_ms,
    e.prompt_tokens,
    e.cached_tokens,
    e.reasoning_tokens,
    e.output_tokens,
    (
      (GREATEST(
        CASE WHEN e.model_usage_json IS NOT NULL
          THEN COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.fast_model.prompt_tokens') AS INT64), 0)
          ELSE COALESCE(e.prompt_tokens, 0) END
        - CASE WHEN e.model_usage_json IS NOT NULL
          THEN COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.fast_model.cached_tokens') AS INT64), 0)
          ELSE COALESCE(e.cached_tokens, 0) END, 0
      ) / 1e6) * p.fast_in
      + (CASE WHEN e.model_usage_json IS NOT NULL
          THEN COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.fast_model.cached_tokens') AS INT64), 0)
          ELSE COALESCE(e.cached_tokens, 0) END / 1e6) * p.fast_cached
      + (CASE WHEN e.model_usage_json IS NOT NULL
          THEN COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.fast_model.reasoning_tokens') AS INT64), 0)
          ELSE COALESCE(e.reasoning_tokens, 0) END / 1e6) * p.fast_reason
      + (CASE WHEN e.model_usage_json IS NOT NULL
          THEN COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.fast_model.output_tokens') AS INT64), 0)
          ELSE COALESCE(e.output_tokens, 0) END / 1e6) * p.fast_out
      + (GREATEST(
          COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.reasoning_model.prompt_tokens') AS INT64), 0)
          - COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.reasoning_model.cached_tokens') AS INT64), 0), 0
        ) / 1e6) * p.pro_in
      + (COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.reasoning_model.cached_tokens') AS INT64), 0) / 1e6) * p.pro_cached
      + (COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.reasoning_model.reasoning_tokens') AS INT64), 0) / 1e6) * p.pro_reason
      + (COALESCE(SAFE_CAST(JSON_VALUE(e.model_usage_json, '$.reasoning_model.output_tokens') AS INT64), 0) / 1e6) * p.pro_out
    ) AS run_cost_usd
  FROM `billing_agent_poc.agent_events` AS e
  CROSS JOIN pricing AS p
),
agg AS (
  SELECT
    run_version,
    category,
    prompt_pattern,
    COUNT(*) AS runs,
    ROUND(SAFE_DIVIDE(COUNTIF(strict_task_success), COUNT(*)) * 100.0, 1) AS strict_success_pct,
    COUNTIF(timed_out) AS timed_out_runs,
    ROUND(AVG(tool_calls), 2) AS avg_tool_calls,
    ROUND(AVG(latency_ms), 1) AS avg_latency_ms,
    ROUND(AVG(prompt_tokens), 1) AS avg_prompt_tokens,
    ROUND(AVG(cached_tokens), 1) AS avg_cached_tokens,
    ROUND(SAFE_DIVIDE(SUM(cached_tokens), NULLIF(SUM(prompt_tokens), 0)) * 100.0, 1) AS cache_hit_rate_pct,
    ROUND(AVG(reasoning_tokens), 1) AS avg_reasoning_tokens,
    ROUND(AVG(run_cost_usd), 6) AS avg_cost_usd,
    ROUND(SUM(run_cost_usd), 5) AS total_cost_usd
  FROM per_run
  GROUP BY run_version, category, prompt_pattern
)
SELECT
  *,
  CASE
    WHEN timed_out_runs > 0 OR avg_tool_calls >= 6.0 THEN 'LOOP_WASTE_CANDIDATE'
    WHEN avg_reasoning_tokens >= 1000.0 AND category != 'ambiguous_contract' THEN 'REASONING_BLOAT_CANDIDATE'
    WHEN avg_prompt_tokens >= 8000.0 AND COALESCE(cache_hit_rate_pct, 0.0) < 35.0 THEN 'CACHE_CANDIDATE'
    ELSE 'OPTIMIZED'
  END AS optimization_flag
FROM agg
ORDER BY avg_cost_usd DESC, avg_latency_ms DESC
LIMIT 20;

