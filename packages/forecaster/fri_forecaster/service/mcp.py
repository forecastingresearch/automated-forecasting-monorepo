"""Stateless Streamable HTTP MCP (JSON-RPC 2.0) handler for `fri-forecastd`.

Exposes FRI's shared `forecast-prod` forecasting engine directly to coding agents
(Claude Code Desktop & CLI, Codex, Cursor, Antigravity) and Claude Desktop/Web with zero
local installs.
"""
from __future__ import annotations

import json
from typing import Any

from .auth import AuthError, AuthenticatedCaller

SERVER_NAME = "fri-forecast"
SERVER_VERSION = "1.0.0"
SUPPORTED_PROTOCOL_VERSIONS = (
    "2025-03-26",
    "2025-06-18",
    "2025-11-25",
    "2026-07-28",
)
DEFAULT_PROTOCOL_VERSION = "2025-11-25"
MAX_INLINE_RESULT_BYTES = 120_000

SERVER_INSTRUCTIONS = """\
You are connected to FRI's shared automated forecasting service (`forecast-prod`).
All jobs run on FRI's default frontier ensemble (top 4 models by Epoch ECI, at most 1 per lab, ECI-weighted, direct lab APIs + Exa web research), with each model running the full instrument in a single agentic session.

REQUIRED WORKFLOW:
1. Before submitting any paid job, ALWAYS call `estimate_forecast` (and `forecast_usage` if helpful) first.
2. Show the user the parsed canonical questions (ids, types, horizons, resolution criteria), active ensemble models, estimated USD cost, and their monthly spend / remaining budget (when `monthly_budget_uncapped: true` / `monthly_budget_usd: null`, the account is tracking-only with no monthly cap — report month-to-date spend without inventing or enforcing a budget limit). Flag any missing resolution dates, units, or ambiguous wording before spending.
3. If the questions come from an already-published FRI survey or dashboard, set `block_domains` / `block_url_patterns` so models do not look up FRI's own published forecasts.
4. Wait for explicit user confirmation before calling `submit_forecast`. Jobs estimated at or under the user's auto-approve threshold (default $50), or submitted by a `spend_approval_exempt` caller, start immediately (`queued`). Otherwise, jobs estimated above the threshold (`requires_browser_approval: true` in `estimate_forecast`) are held in `pending_approval` and return an `approve_url` (valid 15 minutes) that the user must open in their browser under their FRI login to Approve or Cancel — relay `Approve $<cost> here: <approve_url>` and wait for them to approve.
5. After `submit_forecast` returns, IMMEDIATELY report the `job_id`, status (`queued` with queue position, or `pending_approval` with the `approve_url`), and estimated cost to the user and STOP — do NOT sleep, wait, or poll in a blocking loop unless the user explicitly asks you to wait. Runs execute asynchronously on `forecast-prod` (minutes to hours); tell the user they can ask "check on my forecast" anytime later.
6. When the user checks back, call `get_forecast_job` (or `list_forecast_jobs`) for live per-model progress and cost so far, and `get_forecast_result` once complete. For large surveys or downstream Python analysis, use the short-lived `download_urls` (valid 15 min) with `curl -fsSL -o result.csv "<url>"` to save artifacts directly to disk.
"""

_QUESTION_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["id", "question", "answer_type"],
    "properties": {
        "id": {
            "type": "string",
            "description": "Short unique slug for this question (e.g. 'q1', 'gdp_2030'). Matches [A-Za-z0-9._-]{1,128}.",
        },
        "question": {
            "type": "string",
            "description": "Clear, unambiguous forecasting question text.",
        },
        "answer_type": {
            "type": "string",
            "enum": ["binary", "percentile", "numeric", "categorical"],
            "description": "binary (probability 0..1), percentile (quantiles), numeric (point estimate), or categorical (probabilities over options).",
        },
        "resolution_criteria": {
            "type": "string",
            "description": "How and by what source/date the question resolves.",
        },
        "background": {
            "type": "string",
            "description": "Optional brief context or baseline numbers.",
        },
        "horizons": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Optional forecast horizons (e.g. ['2027-12-31', '2030-12-31']). Defaults to ['default'].",
        },
        "quantiles": {
            "type": "array",
            "items": {"type": "number"},
            "description": "For answer_type='percentile': strictly increasing quantiles in (0, 1). Defaults to [0.1, 0.25, 0.5, 0.75, 0.9].",
        },
        "options": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Required for answer_type='categorical': >=2 mutually exclusive option labels.",
        },
        "unit": {
            "type": "string",
            "description": "Optional unit for numeric/percentile questions (e.g. '%', 'USD billions').",
        },
        "min_value": {"type": "number", "description": "Optional lower bound for numeric/percentile."},
        "max_value": {"type": "number", "description": "Optional upper bound for numeric/percentile."},
    },
}

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "forecast_health",
        "description": "Check ensemble health, the active frontier ensemble roster (models, labs, ECI scores, weights, API key readiness), and global queue counts.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "forecast_usage",
        "description": "Check your current month-to-date USD spend, in-flight reserved spend, monthly budget cap and remaining budget (both null when monthly_budget_uncapped is true / tracking-only), auto-approve limit, active concurrent jobs, global queue depth, and spend by project.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "month": {
                    "type": "string",
                    "description": "Optional UTC month in YYYY-MM format (defaults to current UTC month).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "estimate_forecast",
        "description": "FREE preflight check: validates your canonical questions OR a Quorum survey URL (Playwright browser+vision mode, dry-run by default), resolves the active frontier ensemble, estimates USD cost, and checks remaining monthly budget. Always call this before submit_forecast.",
        "inputSchema": {
            "type": "object",
            "required": ["project", "title"],
            "properties": {
                "project": {
                    "type": "string",
                    "description": "Lowercase project slug (e.g. 'airo', 'eeai', 'bio-survey'). Matches [a-z0-9][a-z0-9_-]{0,63}.",
                },
                "title": {
                    "type": "string",
                    "description": "Human-readable title for this forecast run (<= 300 chars).",
                },
                "questions": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 200,
                    "items": _QUESTION_ITEM_SCHEMA,
                    "description": "Canonical list of forecasting questions (1..200). Mutually exclusive with quorum_url.",
                },
                "quorum_url": {
                    "type": "string",
                    "description": "Optional https://quorumapp.com/... study URL to take directly in headless Chromium (browser+vision mode). Mutually exclusive with questions.",
                },
                "quorum_dry_run": {
                    "type": "boolean",
                    "description": "Safe dry-run guard for quorum_url (default true: intercepts all writes so no real responses are persisted to Quorum). Set false only when explicitly submitting live.",
                },
                "quorum_instructions": {
                    "type": "string",
                    "description": "Optional extra instructions for Quorum browser mode (e.g., how to fill About You fields).",
                },
                "quorum_participant_prefix": {
                    "type": "string",
                    "description": "Optional participant ID prefix used in live Quorum mode (default 'fri-forecaster').",
                },
                "quorum_include_screenshots": {
                    "type": "boolean",
                    "description": "Attach Chromium PNG screenshots for vision inspection on every Quorum page (default true).",
                },
                "block_domains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional hostnames to exclude from Exa web research (e.g. to prevent self-lookup).",
                },
                "block_url_patterns": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional regex patterns to exclude from Exa web research.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "submit_forecast",
        "description": "Submit an asynchronous frontier ensemble forecast job on forecast-prod (either canonical questions or a Quorum survey URL in Playwright browser+vision mode, dry-run by default). Always run estimate_forecast and get explicit user confirmation first. Jobs estimated at or under your auto-approve limit (default $50), or from spend-approval-exempt callers, queue immediately; otherwise jobs above it are held in pending_approval and return an approve_url (valid 15 minutes) for browser approval under your FRI login. Report job_id (and approve_url if held) to the user and stop instead of sleeping/polling unless they asked you to wait.",
        "inputSchema": {
            "type": "object",
            "required": ["project", "title"],
            "properties": {
                "project": {
                    "type": "string",
                    "description": "Lowercase project slug matching [a-z0-9][a-z0-9_-]{0,63}.",
                },
                "title": {
                    "type": "string",
                    "description": "Human-readable title for this forecast run (<= 300 chars).",
                },
                "questions": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 200,
                    "items": _QUESTION_ITEM_SCHEMA,
                },
                "quorum_url": {
                    "type": "string",
                    "description": "Optional https://quorumapp.com/... study URL to take in headless Chromium (browser+vision mode). Mutually exclusive with questions.",
                },
                "quorum_dry_run": {
                    "type": "boolean",
                    "description": "Safe dry-run guard for quorum_url (default true). Set false only when explicitly submitting live.",
                },
                "quorum_instructions": {
                    "type": "string",
                    "description": "Optional extra instructions for Quorum browser mode.",
                },
                "quorum_participant_prefix": {
                    "type": "string",
                    "description": "Optional participant ID prefix used in live Quorum mode (default 'fri-forecaster').",
                },
                "quorum_include_screenshots": {
                    "type": "boolean",
                    "description": "Attach Chromium PNG screenshots for vision inspection on every Quorum page (default true).",
                },
                "idempotency_key": {
                    "type": "string",
                    "description": "Optional deduplication key ([A-Za-z0-9._:-]{1,128}) so retries never double-submit.",
                },
                "block_domains": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "block_url_patterns": {
                    "type": "array",
                    "items": {"type": "string"},
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "list_forecast_jobs",
        "description": "List your forecast jobs with status, estimated cost, actual cost so far, timestamps, and errors.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Optional project slug filter."},
                "status": {
                    "type": "string",
                    "enum": ["pending_approval", "queued", "running", "succeeded", "partial", "failed", "canceled", "expired"],
                    "description": "Optional job status filter.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "description": "Maximum number of jobs to return (default 20).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_forecast_job",
        "description": "Get detailed live status for one job: queue position, per-model status/elapsed_sec/cost_usd/research_cost_usd/tokens/errors, available artifacts, and short-lived download URLs.",
        "inputSchema": {
            "type": "object",
            "required": ["job_id"],
            "properties": {
                "job_id": {"type": "string", "description": "Job ID returned by submit_forecast or list_forecast_jobs."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "cancel_forecast_job",
        "description": "Cancel one of your pending-approval, queued, or running forecast jobs (preserves any completed model checkpoints).",
        "inputSchema": {
            "type": "object",
            "required": ["job_id"],
            "properties": {
                "job_id": {"type": "string", "description": "Job ID to cancel."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_forecast_result",
        "description": "Fetch the canonical ECI-weighted ensemble forecast results, rationales, per-model breakdown, total cost, and short-lived signed download URLs (result.csv, evidence.json, events.jsonl, bundle.zip) for a finished job.",
        "inputSchema": {
            "type": "object",
            "required": ["job_id"],
            "properties": {
                "job_id": {"type": "string", "description": "Finished job ID."},
            },
            "additionalProperties": False,
        },
    },
]

MCP_PROMPTS: list[dict[str, Any]] = [
    {
        "name": "forecast_instrument",
        "description": "Convert a survey instrument (Google Doc, CSV, Markdown, JSON, or notes) into a canonical forecast job with free cost preview before running.",
        "arguments": [
            {
                "name": "project",
                "description": "Short lowercase project slug for cost tracking (e.g. 'bio-survey').",
                "required": False,
            },
            {
                "name": "notes",
                "description": "Optional context, horizons, or domain blocklist instructions.",
                "required": False,
            },
        ],
    }
]


def _jsonrpc_result(req_id: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


_QUORUM_MCP_ARGS = frozenset({
    "quorum_url",
    "quorum_dry_run",
    "quorum_instructions",
    "quorum_participant_prefix",
    "quorum_include_screenshots",
})
_ESTIMATE_ALLOWED_ARGS = frozenset({"project", "title", "questions", "block_domains", "block_url_patterns"}) | _QUORUM_MCP_ARGS
_SUBMIT_ALLOWED_ARGS = (
    frozenset({"project", "title", "questions", "idempotency_key", "block_domains", "block_url_patterns"})
    | _QUORUM_MCP_ARGS
)


def _build_mcp_spec(args: dict) -> tuple[dict | None, str | None]:
    if not isinstance(args, dict):
        return {}, None
    has_questions = args.get("questions") is not None
    has_quorum = args.get("quorum_url") is not None or any(args.get(k) is not None for k in _QUORUM_MCP_ARGS)
    if has_questions and has_quorum:
        return None, "Provide either 'questions' or 'quorum_url' (not both)."
    if not has_questions and not has_quorum:
        return None, "Provide either 'questions' or 'quorum_url'."

    spec: dict[str, Any] = {
        "schema_version": "1",
        "project": args.get("project"),
        "title": args.get("title"),
        "ensemble": {
            "rule": "rule_b",
            "require_all_keys": False,
        },
        "research": {
            "backend": "exa",
            "min_research": 0,
            "block_domains": args.get("block_domains") or [],
            "block_url_patterns": args.get("block_url_patterns") or [],
        },
        "execution": {
            "batch_mode": "batched",
        },
    }
    if has_quorum:
        q_cfg: dict[str, Any] = {
            "url": args.get("quorum_url"),
            "dry_run": True if args.get("quorum_dry_run") is None else args.get("quorum_dry_run"),
        }
        if args.get("quorum_instructions") is not None:
            q_cfg["instructions"] = args.get("quorum_instructions")
        if args.get("quorum_participant_prefix") is not None:
            q_cfg["participant_prefix"] = args.get("quorum_participant_prefix")
        if args.get("quorum_include_screenshots") is not None:
            q_cfg["include_screenshots"] = args.get("quorum_include_screenshots")
        spec["mode"] = "quorum"
        spec["quorum"] = q_cfg
    else:
        spec["mode"] = "questions"
        spec["questions"] = args.get("questions")
    if args.get("idempotency_key"):
        spec["idempotency_key"] = args["idempotency_key"]
    return spec, None


def _attach_download_urls(app, caller: AuthenticatedCaller, job_id: str, artifacts: list[str]) -> dict[str, str]:
    oauth = getattr(app, "mcp_oauth", None)
    if oauth is None or not artifacts:
        return {}
    return {
        name: oauth.create_artifact_url(job_id=job_id, caller_id=caller.caller_id, artifact_name=name)
        for name in artifacts
    }


def _compact_result_if_large(payload: dict) -> dict:
    """Keep inline MCP tool responses well within LLM context limits while preserving aggregates and download URLs."""
    raw = json.dumps(payload)
    if len(raw.encode("utf-8")) <= MAX_INLINE_RESULT_BYTES:
        return payload
    trimmed = dict(payload)
    if isinstance(trimmed.get("models"), list):
        compact_models = []
        for m in trimmed["models"]:
            if not isinstance(m, dict):
                continue
            compact_models.append({
                k: m.get(k)
                for k in (
                    "model_key",
                    "label",
                    "epoch_name",
                    "lab",
                    "eci",
                    "weight",
                    "status",
                    "elapsed_sec",
                    "cost_usd",
                    "research_cost_usd",
                    "usage",
                    "error",
                )
                if k in m
            })
        trimmed["models"] = compact_models
    trimmed["truncated_for_context"] = True
    trimmed["truncation_note"] = (
        "Per-model raw cells/evidence were omitted to keep MCP response compact. "
        "Download the full artifacts via `download_urls` (valid 15 minutes)."
    )
    return trimmed


def _tool_response(status_code: int, payload: dict) -> dict:
    is_error = status_code >= 400
    text = json.dumps(payload, indent=2)
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": payload,
        "isError": is_error,
    }


def handle_mcp_request(app, caller: AuthenticatedCaller, message: Any) -> dict | None:
    """Handle one MCP JSON-RPC 2.0 request/notification. Returns response dict, or None for notifications."""
    if not isinstance(message, dict):
        return _jsonrpc_error(None, -32600, "Invalid Request: body must be a JSON object.")

    jsonrpc = message.get("jsonrpc")
    method = message.get("method")
    req_id = message.get("id")
    has_id = "id" in message
    params = message.get("params")

    if jsonrpc != "2.0" or not isinstance(method, str) or not method:
        return _jsonrpc_error(req_id if has_id else None, -32600, "Invalid JSON-RPC 2.0 request.")

    # Notifications have no `id` -> return None (HTTP 202 Accepted)
    if not has_id or method.startswith("notifications/"):
        return None

    if params is None:
        params = {}
    if not isinstance(params, dict):
        return _jsonrpc_error(req_id, -32602, "Invalid params: expected JSON object.")

    if method == "initialize":
        req_ver = params.get("protocolVersion")
        version = req_ver if isinstance(req_ver, str) and req_ver in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": version,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "prompts": {"listChanged": False},
                },
                "serverInfo": {
                    "name": SERVER_NAME,
                    "version": SERVER_VERSION,
                },
                "instructions": SERVER_INSTRUCTIONS,
            },
        )

    if method == "ping":
        return _jsonrpc_result(req_id, {})

    if method == "tools/list":
        return _jsonrpc_result(req_id, {"tools": MCP_TOOLS})

    if method == "prompts/list":
        return _jsonrpc_result(req_id, {"prompts": MCP_PROMPTS})

    if method == "resources/list":
        return _jsonrpc_result(req_id, {"resources": []})

    if method == "prompts/get":
        name = params.get("name")
        if name != "forecast_instrument":
            return _jsonrpc_error(req_id, -32602, f"Unknown prompt: {name!r}")
        pargs = params.get("arguments") or {}
        project = pargs.get("project") or "<short-lowercase-slug>"
        notes = pargs.get("notes") or ""
        prompt_text = (
            "Please convert my forecasting instrument into canonical forecast questions and run it on FRI's automated forecasting service.\n"
            f"- Project slug: `{project}`\n"
            f"{('- Notes: ' + notes + chr(10)) if notes else ''}"
            "Steps:\n"
            "1. Extract each question into canonical format (`id`, `question`, `answer_type` in binary/percentile/numeric/categorical, `resolution_criteria`, `background`, `horizons`, and `quantiles`/`options`/`unit` as needed).\n"
            "2. Call `estimate_forecast` (free) and `forecast_usage`.\n"
            "3. Present the parsed question table (flagging any missing resolution dates, units, or vague wording), active ensemble models, estimated USD cost, and my monthly spend / remaining budget (noting if my account is tracking-only with no monthly cap) — then STOP and ask for my confirmation before calling `submit_forecast`.\n"
            "4. Once I confirm, call `submit_forecast`, immediately report the `job_id` and stop (do not sleep or poll in a loop unless I explicitly ask you to wait). When I check back later, call `get_forecast_job` / `get_forecast_result` and save `result.csv` locally using the signed download URL."
        )
        return _jsonrpc_result(
            req_id,
            {
                "description": "Guided workflow to parse, estimate, confirm, and run an FRI forecast instrument.",
                "messages": [
                    {
                        "role": "user",
                        "content": {"type": "text", "text": prompt_text},
                    }
                ],
            },
        )

    if method == "tools/call":
        tool_name = params.get("name")
        tool_args = params.get("arguments") or {}
        if not isinstance(tool_name, str) or not tool_name:
            return _jsonrpc_error(req_id, -32602, "tools/call requires string 'name'.")
        if not isinstance(tool_args, dict):
            return _jsonrpc_error(req_id, -32602, "tools/call 'arguments' must be a JSON object.")

        try:
            status_code, payload = _dispatch_tool(app, caller, tool_name, tool_args)
        except AuthError as exc:
            status_code, payload = exc.status_code, {"error": exc.code, "message": exc.message}
        return _jsonrpc_result(req_id, _tool_response(status_code, payload))

    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")


def _dispatch_tool(app, caller: AuthenticatedCaller, name: str, args: dict) -> tuple[int, dict]:
    if name == "forecast_health":
        return app.handle_health(caller)

    if name == "forecast_usage":
        query: dict[str, list[str]] = {}
        if args.get("month"):
            query["month"] = [str(args["month"])]
        return app.handle_usage(caller, query)

    if name == "estimate_forecast":
        extra = sorted(set(args) - _ESTIMATE_ALLOWED_ARGS)
        if extra:
            return 400, {
                "error": "invalid_arguments",
                "message": f"Unsupported argument(s) for estimate_forecast: {', '.join(extra)}",
            }
        spec, err_msg = _build_mcp_spec(args)
        if err_msg is not None or spec is None:
            return 400, {"error": "invalid_arguments", "message": err_msg or "Invalid arguments"}
        return app.handle_estimate(caller, spec)

    if name == "submit_forecast":
        if "confirm_over_budget" in args:
            return 400, {
                "error": "invalid_arguments",
                "message": (
                    "confirm_over_budget is no longer supported; jobs estimated above your auto-approve limit "
                    "are held pending browser approval via the returned approve_url."
                ),
            }
        extra = sorted(set(args) - _SUBMIT_ALLOWED_ARGS)
        if extra:
            return 400, {
                "error": "invalid_arguments",
                "message": f"Unsupported argument(s) for submit_forecast: {', '.join(extra)}",
            }
        spec, err_msg = _build_mcp_spec(args)
        if err_msg is not None or spec is None:
            return 400, {"error": "invalid_arguments", "message": err_msg or "Invalid arguments"}
        code, data = app.handle_submit(caller, spec)
        if code == 202 and isinstance(data, dict):
            data = dict(data)
            if data.get("status") == "pending_approval":
                est_usd = float(data.get("estimated_cost_usd") or 0.0)
                approve_url = data.get("approve_url") or ""
                if approve_url:
                    data["next_step"] = (
                        f"Job is held pending browser approval (estimated cost ${est_usd:.2f} exceeds auto-approve limit). "
                        f"Relay this approval link to the user: Approve ${est_usd:.2f} here: {approve_url} "
                        "(expires in ~15 minutes). Stop and wait for the user to approve in their browser; "
                        "do NOT poll in a loop."
                    )
                else:
                    data["next_step"] = (
                        f"Job {data.get('job_id')} is already held pending browser approval (deduplicated submission; "
                        "approval links are issued only once on initial submit). Use the approve link from the "
                        "initial submission, or cancel this job and resubmit with a new idempotency_key."
                    )
            else:
                data["next_step"] = (
                    "Job is running asynchronously on forecast-prod. Report this job_id to the user immediately and stop; "
                    "do NOT sleep or poll in a loop unless the user explicitly asked you to wait."
                )
        return code, data

    if name == "list_forecast_jobs":
        query = {}
        if args.get("project"):
            query["project"] = [str(args["project"])]
        if args.get("status"):
            query["status"] = [str(args["status"])]
        limit = args.get("limit", 20)
        query["limit"] = [str(limit)]
        return app.handle_list_jobs(caller, query)

    if name == "get_forecast_job":
        job_id = str(args.get("job_id") or "").strip()
        code, data = app.handle_get_job(caller, job_id)
        if code == 200:
            dl = _attach_download_urls(app, caller, job_id, data.get("artifacts") or [])
            if dl:
                data = dict(data)
                data["download_urls"] = dl
                data["download_urls_ttl_sec"] = 900
        return code, data

    if name == "cancel_forecast_job":
        job_id = str(args.get("job_id") or "").strip()
        return app.handle_cancel_job(caller, job_id)

    if name == "get_forecast_result":
        job_id = str(args.get("job_id") or "").strip()
        code, data = app.handle_get_result(caller, job_id)
        if code == 200:
            artifacts = app._available_artifacts(job_id)
            dl = _attach_download_urls(app, caller, job_id, artifacts)
            out = dict(data)
            if dl:
                out["download_urls"] = dl
                out["download_urls_ttl_sec"] = 900
            return code, _compact_result_if_large(out)
        return code, data

    return 400, {"error": "unknown_tool", "message": f"Unknown tool: {name}"}
