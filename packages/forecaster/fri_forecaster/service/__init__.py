"""Shared forecast-prod job submission service (`fri-forecastd`, worker, thin CLI).

Modules:
- auth: Cloudflare Access RS256 JWKS verification + `/etc/fri-forecaster/callers.json`
- panel_resolver: Rule B (top-4 <=1/lab, H=5 ECI-weighted) direct-lab-only key validation
- schema: ForecastJobSpec v1 validation, cost estimation, prompt compilation & aggregation
- store: SQLite WAL queue, per-model state, idempotency, and monthly spend ledger
- server: `fri-forecastd` local-only HTTP API daemon (127.0.0.1:8787)
- worker: `fri-forecast-worker` separate async execution lane (never holds worker-forecast.lock)
- client: standalone stdlib-only thin `fri-forecast` CLI (zero forecasting API keys)
"""

from .auth import AccessJWTVerifier, AuthError, AuthenticatedCaller, CallerPolicy, CallerRegistry, JWKSProvider
from .panel_resolver import (
    DIRECT_LAB_KEYS,
    ECI_WEIGHT_HALF_LIFE,
    MissingKeyError,
    PANEL_K,
    PANEL_SET_RULE_B,
    RULE_LAB,
    eci_weights,
    is_safe_model_segment,
    notify_missing_keys,
    resolve_explicit_models,
    resolve_rule_b_panel,
    validate_ensemble_keys,
    validate_explicit_model_spec,
    weighted_mean,
)
from .schema import SpecValidationError, aggregate_job_results, compile_job_call, estimate_job_cost, validate_job_spec
from .store import JobStore, TERMINAL_STATUSES

__all__ = [
    "AccessJWTVerifier",
    "AuthError",
    "AuthenticatedCaller",
    "CallerPolicy",
    "CallerRegistry",
    "DIRECT_LAB_KEYS",
    "ECI_WEIGHT_HALF_LIFE",
    "JWKSProvider",
    "JobStore",
    "MissingKeyError",
    "PANEL_K",
    "PANEL_SET_RULE_B",
    "RULE_LAB",
    "SpecValidationError",
    "TERMINAL_STATUSES",
    "aggregate_job_results",
    "compile_job_call",
    "eci_weights",
    "estimate_job_cost",
    "is_safe_model_segment",
    "notify_missing_keys",
    "resolve_explicit_models",
    "resolve_rule_b_panel",
    "validate_ensemble_keys",
    "validate_explicit_model_spec",
    "validate_job_spec",
    "weighted_mean",
]
