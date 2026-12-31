"""Catalog paths, output bounds, and default role instructions for model checks."""

from __future__ import annotations

from pathlib import Path

DEFAULT_MODELS_CATALOG_PATH = Path("catalogs/models.json")
DEFAULT_ROUTERS_CATALOG_PATH = Path("catalogs/routers.json")
DEFAULT_SECRETS_CATALOG_PATH = Path("catalogs/secrets.json")
DEFAULT_HARNESSES_CATALOG_PATH = Path("catalogs/harnesses.json")
MAX_MODEL_CHECK_OUTPUT_CHARS = 20_000

DEFAULT_ROLE_SYSTEM_INSTRUCTIONS: dict[str, str] = {
    "drafter": (
        "Produce a clear, concise, positively framed draft strictly grounded in the supplied input."
    ),
    "mismatch_checker": (
        "Compare the supplied draft against the requirements and input text; report concrete "
        "mismatches, omissions, or confirmation clearly and concisely."
    ),
}

DEFAULT_CHECKER_PROMPT = (
    "Inspect the draft against the prompt and input text and list any mismatches."
)
CLI_BOOL_FLAGS: tuple[tuple[str, str], ...] = (
    ("--list-slots", "List catalog slots and labels."),
    ("--doctor", "Run redacted runtime discovery, secret diagnostics, and live usage snapshot."),
    ("--show-paused", "Show every paused slot with upstream model and reason in --doctor."),
    (
        "--show-watchlist",
        "Show temporarily_unavailable outage watchlist entries and re-probe windows in --doctor.",
    ),
    (
        "--probe-watchlist",
        "Probe due temporarily_unavailable outage watchlist models on demand in --doctor.",
    ),
    (
        "--show-deferred",
        "Show deferred_modality holding pen models and required eval harnesses in --doctor.",
    ),
    (
        "--show-discovered",
        "Show per-provider cloud discovery accounting breakdown in --doctor.",
    ),
    ("--refresh-models", "Refresh the 24h cloud provider /models discovery cache in --doctor."),
    ("--compute-cloud", "Render the read-only Compute Cloud Bench summary in --doctor."),
    ("--quota", "Render the unified SQLite quota engine status table in --doctor."),
    (
        "--show-billing-gated",
        "Expand billing-gated (tier_unavailable) quota rows in --doctor --quota.",
    ),
    ("--no-prompt", "Disable interactive secret-backend prompts."),
    ("--setup", "Run interactive catalog-driven guided setup for local runtimes and secrets."),
    ("--expect-json", "Request JSON object output."),
    ("--probe-first", "Run GET probe before chat."),
    ("--probe-only", "Run GET probe only."),
    ("--gate-loop", "Run unified Drafter-Checker-Gate loop emitting redacted metrics/trajectory."),
    ("--auto-probe", "Probe runtimes and secrets into a live usage_snapshot before --gate-loop."),
    ("--expect-step-decision", "Validate draft JSON against step_decision.json in --gate-loop."),
    (
        "--expect-audit-verdict",
        "Require strict AuditVerdict JSON from the mismatch checker in --gate-loop.",
    ),
    (
        "--allow-same-family",
        "Explicitly opt in to same-provider or same-model-family Drafter/Checker pairing.",
    ),
    (
        "--verbose",
        "Show full Quota governor pool and bucket lines even when zero pools are cooling.",
    ),
)
CLI_STRING_FLAGS: tuple[tuple[str, str | None, str], ...] = (
    ("--slot", None, "Primary model_id from catalogs/models.json."),
    ("--checker-slot", None, "Optional second slot_id for mismatch checking."),
    ("--role", None, "Role label or workflow_role filter."),
    ("--runtime-class", None, "Optional runtime_class filter for --list-slots."),
    ("--provider-family", None, "Optional provider_family filter for list mode."),
    ("--prompt", "", "Inline prompt text."),
    ("--prompt-file", None, "Path to a UTF-8 file containing prompt text."),
    ("--input-text", "", "Inline input text."),
    ("--input-file", None, "Path to a UTF-8 file containing input text."),
    ("--checker-prompt", "", "Custom prompt for --checker-slot."),
    ("--output", None, "Optional output JSON report path outside catalogs/."),
    (
        "--trajectory-log",
        None,
        "Optional JSONL trajectory log path outside catalogs/ for --gate-loop.",
    ),
    (
        "--routing-feedback",
        None,
        "Optional empirical routing_feedback.json path for dynamic --auto-probe candidate ranking.",
    ),
    ("--endpoint", None, "Optional endpoint_url override."),
    ("--upstream-model", None, "Optional upstream_model override."),
    ("--secret-ref", None, "Optional secret:// reference override."),
    ("--user-agent", None, "Optional HTTP User-Agent override."),
    ("--checker-endpoint", None, "Optional endpoint_url override for the mismatch checker."),
    ("--checker-upstream-model", None, "Optional upstream_model override for mismatch checker."),
    ("--checker-secret-ref", None, "Optional secret:// reference override for mismatch checker."),
    ("--checker-user-agent", None, "Optional HTTP User-Agent override for the mismatch checker."),
    ("--secret-backend", None, "Optional active secret backend from catalogs/secrets.json."),
    (
        "--unlock-billing-provider",
        None,
        "Clear persisted tier_unavailable billing flags for PROVIDER in runtime_state.sqlite.",
    ),
    ("--harness-id", "dev", "Harness profile ID for --gate-loop."),
    ("--step-name", "drafter_checker_gate", "Step name recorded on emitted RL trajectory records."),
    ("--delegation-tier", None, "Optional delegation_tier hint for --gate-loop slot resolution."),
    ("--goal-complexity", "standard", "Goal complexity (minimal, standard, high_stakes)."),
)
CLI_CATALOG_PATH_FLAGS: tuple[tuple[str, str], ...] = (
    ("--models-catalog", "DEFAULT_MODELS_CATALOG_PATH"),
    ("--routers-catalog", "DEFAULT_ROUTERS_CATALOG_PATH"),
    ("--secrets-catalog", "DEFAULT_SECRETS_CATALOG_PATH"),
    ("--model-capabilities", "DEFAULT_MODEL_CAPABILITIES_CATALOG_PATH"),
    ("--onboarding-profiles", "DEFAULT_ONBOARDING_PROFILES_CATALOG_PATH"),
)
