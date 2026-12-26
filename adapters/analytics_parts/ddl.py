"""ANSI SQL DDL and versioned views shared by SQLite and DuckDB backends."""

from __future__ import annotations

TABLE_DDL: tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS ingest_events ("
    "event_hash TEXT PRIMARY KEY, ingested_at_utc TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS sk_counters ("
    "counter_name TEXT PRIMARY KEY, next_value INTEGER NOT NULL CHECK (next_value >= 1))",
    """
    CREATE TABLE IF NOT EXISTS dim_models (
      model_sk INTEGER PRIMARY KEY,
      slot_id TEXT NOT NULL,
      provider TEXT NOT NULL,
      upstream_model TEXT NOT NULL,
      canonical_lineage TEXT NOT NULL DEFAULT '',
      runtime_host TEXT NOT NULL DEFAULT '',
      provider_listing_hash TEXT NOT NULL,
      quantization TEXT NOT NULL,
      context_window INTEGER NOT NULL,
      effective_from_utc TEXT NOT NULL,
      effective_to_utc TEXT,
      is_current INTEGER NOT NULL CHECK (is_current IN (0, 1))
    )
    """,
    "CREATE TABLE IF NOT EXISTS dim_artifacts ("
    "artifact_sk INTEGER PRIMARY KEY, content_sha256 TEXT NOT NULL UNIQUE, "
    "artifact_type TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS dim_cases ("
    "case_sk INTEGER PRIMARY KEY, case_id TEXT NOT NULL, suite_id TEXT NOT NULL, "
    "split TEXT NOT NULL CHECK (split IN ('dev', 'held_out', 'canary_poisoned', 'canary_clean')), "
    "UNIQUE (case_id, suite_id, split))",
    "CREATE TABLE IF NOT EXISTS dim_payloads ("
    "payload_sha256 TEXT PRIMARY KEY, payload_text TEXT NOT NULL, ingested_at_utc TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS fact_runs ("
    "run_sk INTEGER PRIMARY KEY, event_hash TEXT NOT NULL UNIQUE, run_id TEXT NOT NULL, "
    "started_at_utc TEXT NOT NULL, model_sk INTEGER NOT NULL, case_sk INTEGER, "
    "status TEXT NOT NULL)",
    """
    CREATE TABLE IF NOT EXISTS fact_trials (
      trial_sk INTEGER PRIMARY KEY,
      event_hash TEXT NOT NULL UNIQUE,
      run_sk INTEGER NOT NULL,
      model_sk INTEGER NOT NULL,
      case_sk INTEGER,
      trial_index INTEGER NOT NULL CHECK (trial_index >= 1),
      ttft_ms INTEGER NOT NULL CHECK (ttft_ms >= 0),
      total_latency_ms INTEGER NOT NULL CHECK (total_latency_ms >= ttft_ms),
      output_tokens INTEGER NOT NULL CHECK (output_tokens >= 0),
      cost_usd REAL NOT NULL CHECK (cost_usd >= 0),
      verbosity_ratio REAL,
      passed INTEGER NOT NULL CHECK (passed IN (0, 1)),
      verdict_status TEXT NOT NULL,
      observed_at_utc TEXT NOT NULL,
      payload_sha256 TEXT,
      is_capability_trial INTEGER NOT NULL DEFAULT 1 CHECK (is_capability_trial IN (0, 1)),
      is_infra_fault INTEGER NOT NULL DEFAULT 0 CHECK (is_infra_fault IN (0, 1)),
      infra_fault_class TEXT NOT NULL DEFAULT '',
      excluded_from_capability INTEGER NOT NULL DEFAULT 0
        CHECK (excluded_from_capability IN (0, 1)),
      local_load_state TEXT,
      local_cold_load INTEGER NOT NULL DEFAULT 0 CHECK (local_cold_load IN (0, 1)),
      cold_load_overhead_ms INTEGER,
      input_format_id TEXT,
      output_format_id TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bridge_trial_skills (
      trial_sk INTEGER NOT NULL,
      skill_id TEXT NOT NULL,
      PRIMARY KEY (trial_sk, skill_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fact_tool_calls (
      tool_call_sk INTEGER PRIMARY KEY,
      trial_sk INTEGER NOT NULL,
      tool_id TEXT NOT NULL,
      call_index INTEGER NOT NULL CHECK (call_index >= 1),
      latency_ms INTEGER CHECK (latency_ms IS NULL OR latency_ms >= 0),
      payload_sha256 TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fact_reviews (
      review_sk INTEGER PRIMARY KEY,
      trial_sk INTEGER NOT NULL,
      reviewer_model_sk INTEGER,
      agreement_status TEXT NOT NULL,
      verdict_status TEXT NOT NULL,
      latency_ms INTEGER CHECK (latency_ms IS NULL OR latency_ms >= 0)
    )
    """,
)

VIEW_NAMES: tuple[str, ...] = (
    "v_model_daily_drift",
    "v_pass_consistency",
    "v_skill_lift_pairs",
    "v_model_behavior_dossier",
    "v_infra_fault_counts",
)

ADDITIVE_DIM_MODEL_COLUMNS: tuple[tuple[str, str], ...] = (
    ("canonical_lineage", "TEXT NOT NULL DEFAULT ''"),
    ("runtime_host", "TEXT NOT NULL DEFAULT ''"),
)
ADDITIVE_FACT_TRIAL_COLUMNS: tuple[tuple[str, str], ...] = (
    ("is_capability_trial", "INTEGER NOT NULL DEFAULT 1"),
    ("is_infra_fault", "INTEGER NOT NULL DEFAULT 0"),
    ("infra_fault_class", "TEXT NOT NULL DEFAULT ''"),
    ("excluded_from_capability", "INTEGER NOT NULL DEFAULT 0"),
    ("local_load_state", "TEXT"),
    ("local_cold_load", "INTEGER NOT NULL DEFAULT 0"),
    ("cold_load_overhead_ms", "INTEGER"),
    ("input_format_id", "TEXT"),
    ("output_format_id", "TEXT"),
)
_COLD_WHERE = " AND (t2.local_load_state = 'cold_load' OR COALESCE(t2.local_cold_load, 0) = 1)"
_WARM_WHERE = " AND t2.local_load_state = 'preloaded_warm'"


def _p50_subquery(extra_where: str, alias: str) -> str:
    return (
        "(\n"
        "          SELECT AVG(ranked.total_latency_ms)\n"
        "          FROM (\n"
        "            SELECT\n"
        "              t2.total_latency_ms AS total_latency_ms,\n"
        "              ROW_NUMBER() OVER (ORDER BY t2.total_latency_ms) AS rn,\n"
        "              COUNT(*) OVER () AS cnt\n"
        "            FROM fact_trials t2\n"
        "            JOIN dim_models m2 ON m2.model_sk = t2.model_sk AND m2.is_current = 1\n"
        "            WHERE m2.slot_id = m.slot_id\n"
        "              AND m2.upstream_model = m.upstream_model\n"
        "              AND COALESCE(t2.is_capability_trial, 1) = 1\n"
        "              AND COALESCE(t2.excluded_from_capability, 0) = 0\n"
        f"              AND t2.passed = 1{extra_where}\n"
        "          ) ranked\n"
        "          WHERE ranked.rn * 2 >= ranked.cnt AND ranked.rn * 2 <= ranked.cnt + 2\n"
        f"        ) AS {alias}"
    )


VIEW_DDL: tuple[str, ...] = (
    """
    CREATE VIEW v_model_daily_drift AS
    SELECT
      m.slot_id AS slot_id,
      m.upstream_model AS upstream_model,
      substr(t.observed_at_utc, 1, 10) AS day_utc,
      COUNT(*) AS trial_count,
      AVG(t.passed) AS pass_rate,
      AVG(t.total_latency_ms) AS avg_latency_ms,
      AVG(t.cost_usd) AS avg_cost_usd
    FROM fact_trials t
    JOIN dim_models m ON m.model_sk = t.model_sk
    WHERE COALESCE(t.is_capability_trial, 1) = 1
      AND COALESCE(t.excluded_from_capability, 0) = 0
    GROUP BY m.slot_id, m.upstream_model, substr(t.observed_at_utc, 1, 10)
    """,
    """
    CREATE VIEW v_pass_consistency AS
    SELECT
      m.slot_id AS slot_id,
      c.case_id AS case_id,
      COUNT(*) AS trial_count,
      SUM(t.passed) AS pass_count,
      CASE WHEN MIN(t.passed) = MAX(t.passed) THEN 1 ELSE 0 END AS is_consistent
    FROM fact_trials t
    JOIN dim_models m ON m.model_sk = t.model_sk
    LEFT JOIN dim_cases c ON c.case_sk = t.case_sk
    WHERE COALESCE(t.is_capability_trial, 1) = 1
      AND COALESCE(t.excluded_from_capability, 0) = 0
    GROUP BY m.slot_id, c.case_id
    """,
    """
    CREATE VIEW v_skill_lift_pairs AS
    SELECT
      assisted.slot_id AS slot_id,
      assisted.upstream_model AS upstream_model,
      assisted.skill_id AS skill_id,
      AVG(assisted.pass_rate) AS skill_pass_rate,
      AVG(baseline.pass_rate) AS baseline_pass_rate,
      AVG(assisted.pass_rate - baseline.pass_rate) AS skill_lift_delta
    FROM (
      SELECT
        slot_id,
        upstream_model,
        skill_id,
        base_case_id,
        AVG(passed) AS pass_rate
      FROM (
        SELECT
          m.slot_id AS slot_id,
          m.upstream_model AS upstream_model,
          b.skill_id AS skill_id,
          CASE
            WHEN c.case_id LIKE 'canary:skill_assisted:%' THEN substr(c.case_id, 23)
            WHEN c.case_id LIKE 'canary:baseline:%' THEN substr(c.case_id, 17)
            ELSE c.case_id
          END AS base_case_id,
          t.passed AS passed
        FROM bridge_trial_skills b
        JOIN fact_trials t ON t.trial_sk = b.trial_sk
        JOIN dim_models m ON m.model_sk = t.model_sk
        JOIN dim_cases c ON c.case_sk = t.case_sk
        WHERE COALESCE(t.is_capability_trial, 1) = 1
          AND COALESCE(t.excluded_from_capability, 0) = 0
      ) assisted_rows
      GROUP BY slot_id, upstream_model, skill_id, base_case_id
    ) assisted
    JOIN (
      SELECT
        slot_id,
        upstream_model,
        base_case_id,
        AVG(passed) AS pass_rate
      FROM (
        SELECT
          m.slot_id AS slot_id,
          m.upstream_model AS upstream_model,
          CASE
            WHEN c.case_id LIKE 'canary:baseline:%' THEN substr(c.case_id, 17)
            WHEN c.case_id LIKE 'canary:skill_assisted:%' THEN substr(c.case_id, 23)
            ELSE c.case_id
          END AS base_case_id,
          t.passed AS passed
        FROM fact_trials t
        JOIN dim_models m ON m.model_sk = t.model_sk
        JOIN dim_cases c ON c.case_sk = t.case_sk
        WHERE t.trial_sk NOT IN (SELECT trial_sk FROM bridge_trial_skills)
          AND COALESCE(t.is_capability_trial, 1) = 1
          AND COALESCE(t.excluded_from_capability, 0) = 0
      ) baseline_rows
      GROUP BY slot_id, upstream_model, base_case_id
    ) baseline
      ON baseline.slot_id = assisted.slot_id
     AND baseline.upstream_model = assisted.upstream_model
     AND baseline.base_case_id = assisted.base_case_id
    GROUP BY assisted.slot_id, assisted.upstream_model, assisted.skill_id
    """,
    f"""
    CREATE VIEW v_model_behavior_dossier AS
    SELECT
      cap.slot_id AS slot_id,
      cap.provider AS provider,
      cap.runtime_host AS runtime_host,
      cap.upstream_model AS upstream_model,
      cap.canonical_lineage AS canonical_lineage,
      cap.trial_count AS trial_count,
      cap.pass_rate AS pass_rate,
      cap.avg_verbosity_ratio AS avg_verbosity_ratio,
      cap.avg_latency_ms AS avg_latency_ms,
      cap.p50_latency_ms AS p50_latency_ms,
      cap.warm_runs AS warm_runs,
      cap.cold_load_runs AS cold_load_runs,
      cap.warm_p50_ms AS warm_p50_ms,
      cap.cold_load_p50_ms AS cold_load_p50_ms,
      cap.total_cost_usd AS total_cost_usd,
      COALESCE(infra.infra_fault_count, 0) AS infra_fault_count
    FROM (
      SELECT
        m.slot_id AS slot_id,
        m.provider AS provider,
        COALESCE(NULLIF(m.runtime_host, ''), m.provider) AS runtime_host,
        m.upstream_model AS upstream_model,
        COALESCE(m.canonical_lineage, '') AS canonical_lineage,
        COUNT(*) AS trial_count,
        AVG(t.passed) AS pass_rate,
        AVG(t.verbosity_ratio) AS avg_verbosity_ratio,
        AVG(t.total_latency_ms) AS avg_latency_ms,
        {_p50_subquery("", "p50_latency_ms")},
        SUM(CASE WHEN t.local_load_state = 'preloaded_warm' THEN 1 ELSE 0 END) AS warm_runs,
        SUM(
          CASE
            WHEN t.local_load_state = 'cold_load' OR COALESCE(t.local_cold_load, 0) = 1
            THEN 1 ELSE 0
          END
        ) AS cold_load_runs,
        {_p50_subquery(_WARM_WHERE, "warm_p50_ms")},
        {_p50_subquery(_COLD_WHERE, "cold_load_p50_ms")},
        SUM(t.cost_usd) AS total_cost_usd
      FROM fact_trials t
      JOIN dim_models m ON m.model_sk = t.model_sk AND m.is_current = 1
      WHERE COALESCE(t.is_capability_trial, 1) = 1
        AND COALESCE(t.excluded_from_capability, 0) = 0
      GROUP BY m.slot_id, m.provider, m.runtime_host, m.upstream_model, m.canonical_lineage
    ) cap
    LEFT JOIN (
      SELECT
        m.slot_id AS slot_id,
        m.upstream_model AS upstream_model,
        COUNT(*) AS infra_fault_count
      FROM fact_trials t
      JOIN dim_models m ON m.model_sk = t.model_sk AND m.is_current = 1
      WHERE COALESCE(t.is_infra_fault, 0) = 1
      GROUP BY m.slot_id, m.upstream_model
    ) infra
      ON infra.slot_id = cap.slot_id
     AND infra.upstream_model = cap.upstream_model
    """,
    """
    CREATE VIEW v_infra_fault_counts AS
    SELECT
      m.slot_id AS slot_id,
      m.upstream_model AS upstream_model,
      t.infra_fault_class AS infra_fault_class,
      COUNT(*) AS infra_fault_count
    FROM fact_trials t
    JOIN dim_models m ON m.model_sk = t.model_sk
    WHERE COALESCE(t.is_infra_fault, 0) = 1
    GROUP BY m.slot_id, m.upstream_model, t.infra_fault_class
    """,
)

TABLE_NAMES: tuple[str, ...] = (
    "ingest_events",
    "sk_counters",
    "dim_models",
    "dim_artifacts",
    "dim_cases",
    "dim_payloads",
    "fact_runs",
    "fact_trials",
    "bridge_trial_skills",
    "fact_tool_calls",
    "fact_reviews",
)
