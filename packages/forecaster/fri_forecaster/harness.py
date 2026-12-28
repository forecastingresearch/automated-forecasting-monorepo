"""FRI Forecaster: one agentic forecasting call through pi.

Shared by AIRO (code/pi_harness/run_pi.py) and the ForecastBench driver. The caller supplies the prompt, the
shape of a forecast cell and which cells it wants; this module runs pi with
pi_tools.ts, then folds pi's JSON event stream into evidence and
usage and merges the submitted pieces with the final answer.

    res = run(model="openai/gpt-6-astra", system=SYS, prompt=P, workdir=W,
              cell_schema={...}, key_fields=["id", "resolution_date"],
              allowed_keys=["q1|2026-10-18", ...])
    res["cells"]    # {key: cell}, pieces first, final.json's cells override
    res["answer"]   # the submit_forecast arguments (rationale, key_sources, ...)

Nothing here knows about any one caller's questions or rows.
"""
import copy
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

from fri_forecaster.keys import KEY_FOR

HERE = os.path.dirname(os.path.abspath(__file__))
EXT = os.path.join(HERE, "pi_tools.ts")
TOOL_CLI = os.path.join(HERE, "tool_cli.py")
RESEARCH_TOOLS = ("web_search", "read_page")
# PINNED: pi 1.10.0, which knows the panel models (including native
# gpt-6.3-astra with xhigh reasoning support), fixes the 0.99.2 13k
# compaction-summary cap bug, and whose extension API pi_tools.ts is written
# against; older pis know none of the panel models and load a different
# typebox. package.json pins it: `npm ci` in a checkout puts it where REPO_PI
# looks. Override with FORECASTER_PI (a `pi` executable or a cli.js run under
# node). Never a `pi` from PATH: it is rarely this version.
PINNED_PI_VERSION = "1.10.0"
PI_PACKAGE_REL = os.path.join("node_modules", "@earendil-works", "pi-coding-agent")
PI_CLI_REL = os.path.join(PI_PACKAGE_REL, "dist", "bundle", "cli.js")
PI_PACKAGE_JSON_REL = os.path.join(PI_PACKAGE_REL, "package.json")
REPO_PI = os.path.join(os.path.dirname(HERE), PI_CLI_REL)
DEFAULT_PI = os.environ.get("FORECASTER_PI") or (REPO_PI if os.path.exists(REPO_PI) else None)
# Isolation: no built-in tools, no discovered extensions/skills/prompt
# templates, and no AGENTS.md/CLAUDE.md from the cwd or its parents, so the
# saved system.txt + prompt.txt are the whole prompt.
ISOLATION = ["--no-builtin-tools", "--no-session", "--no-extensions", "--no-skills",
             "--no-prompt-templates", "--no-context-files"]
# Billing: API keys only. pi takes a bearer or OAuth token from the environment
# over ANTHROPIC_API_KEY, and a `pi /login` leaves OAuth credentials in its
# agent directory (~/.pi/agent by default), which it also prefers -- a personal
# Claude subscription paid for a run that way (2026-10-15). So pi runs without
# these variables, in the agent directory the caller names (PI_CODING_AGENT_DIR)
# or an empty one of ours, and never in one that holds a login.
LOGIN_TOKENS = ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_OAUTH_TOKEN")
AMBIENT_AUTH_TOKENS = ("OPENAI_AUTH_TOKEN", *LOGIN_TOKENS)
DEFAULT_PI_RUNTIME_ENV = {
    "TZ": "UTC",
    "NODE_USE_ENV_PROXY": "1",
    "NO_PROXY": "localhost,127.0.0.1,::1",
    "no_proxy": "localhost,127.0.0.1,::1",
}
AGENT_DIR = os.path.join(tempfile.gettempdir(), "fri-forecaster-agent")
NEUTRAL_CWD = os.path.join(tempfile.gettempdir(), "w")


def repo_pi_cli(forecaster_root=None):
    """Canonical path to the pinned pi cli.js under a forecaster package root."""
    root = os.fspath(forecaster_root) if forecaster_root is not None else os.path.dirname(HERE)
    return os.path.join(root, PI_CLI_REL)


def installed_pi_version(forecaster_root=None):
    """Read the installed @earendil-works/pi-coding-agent version fast (no subprocess)."""
    root = os.fspath(forecaster_root) if forecaster_root is not None else os.path.dirname(HERE)
    pkg_json = os.path.join(root, PI_PACKAGE_JSON_REL)
    if os.path.isfile(pkg_json):
        try:
            ver = json.load(open(pkg_json, encoding="utf-8")).get("version")
            if isinstance(ver, str) and ver.strip():
                return ver.strip()
        except (OSError, ValueError):
            pass
    if DEFAULT_PI and os.path.exists(DEFAULT_PI) and not DEFAULT_PI.endswith(".js"):
        return pi_version(DEFAULT_PI)
    return None


def strip_ambient_secrets(env):
    """Return a copy of `env` without inherited `*_API_KEY` or consumer auth/login tokens."""
    cleaned = dict(env)
    for key in list(cleaned):
        if key.endswith("_API_KEY") or key in AMBIENT_AUTH_TOKENS:
            cleaned.pop(key, None)
    return cleaned


def agent_dir_for(env=None, *, default_dir=None):
    """Canonical PI_CODING_AGENT_DIR resolution: explicit `env`, then os.environ,
    then caller `default_dir`, then harness.AGENT_DIR."""
    if env and env.get("PI_CODING_AGENT_DIR"):
        return os.fspath(env["PI_CODING_AGENT_DIR"])
    if os.environ.get("PI_CODING_AGENT_DIR"):
        return os.environ["PI_CODING_AGENT_DIR"]
    if default_dir:
        return os.fspath(default_dir)
    return AGENT_DIR


def neutral_cwd(cwd=None, *, env=None):
    """Neutral empty working directory for pi subprocesses (pi puts cwd in its
    system prompt, so callers share one empty dir whose name says nothing about
    the project). Creates the directory and returns its path."""
    if cwd:
        path = os.fspath(cwd)
    else:
        path = None
        if env is not None:
            path = env.get("FORECASTER_PI_CWD") or env.get("REDLINES_PI_CWD")
        if not path and not isinstance(env, IsolatedEnv):
            path = os.environ.get("FORECASTER_PI_CWD") or os.environ.get("REDLINES_PI_CWD")
        path = path or NEUTRAL_CWD
    os.makedirs(path, exist_ok=True)
    return path


def pi_runtime_env(*, forecaster_root=None, agent_dir=None, base_env=None, require_pi_exists=False):
    """Shared base subprocess environment for production and forecast-service pi runs:
    strips ambient API keys and coding-provider login tokens, sets proxy/UTC defaults,
    and pins FORECASTER_PI and PI_CODING_AGENT_DIR from one source."""
    env = strip_ambient_secrets(os.environ if base_env is None else base_env)
    env.update(DEFAULT_PI_RUNTIME_ENV)
    if forecaster_root is not None:
        cli_path = repo_pi_cli(forecaster_root)
        if not require_pi_exists or os.path.exists(cli_path):
            env["FORECASTER_PI"] = cli_path
    if agent_dir is not None:
        env["PI_CODING_AGENT_DIR"] = os.fspath(agent_dir)
    return env
# A provider error ends pi's turn with exit 0 and no cells (Anthropic's
# "out of extra usage" 400 on bursts, 2026-10-14). Retries wait this many
# seconds times the attempt number.
RETRY_BACKOFF = 20
# What pi gives a model that a models.json entry defines without
# contextWindow and maxTokens (provider-composer.js, modelFromJson). A model pi
# does not know at all, named with --model and no entry, is given the limits of
# its provider's default model instead (model-resolver.js, buildFallbackModel).
PI_FALLBACK_LIMITS = (128000, 16384)


# ...but not when the provider refused the key: that is the key's fault, not
# the moment's, and no wait mends it (2026-11-08: a rotated Anthropic key,
# 500 questions, four attempts each).
AUTH_ERRORS = ("authentication_error", "invalid x-api-key", "invalid_api_key", "incorrect api key")


def auth_error(usage):
    """Did the call end because the provider refused the API key?"""
    e = (usage.get("api_error") or "").lower()
    return e.startswith("401") or any(s in e for s in AUTH_ERRORS)


# A reply the provider's safety system refused or cut off is not an ordinary
# provider error: no wait mends it, and Anthropic's advice is a changed prompt
# or a fresh context, not the same request again. pi 0.99.2 hands it on as
# stopReason "error" with the provider's own stop reason in rawStopReason
# (Anthropic "refusal" and "sensitive", OpenAI "content_filter", Gemini "SAFETY"
# and its kin); pi_tools.ts (isRefusal) reads it the same way.
REFUSAL_STOPS = {"refusal", "sensitive", "content_filter", "safety", "prohibited_content", "blocklist", "spii",
                 "recitation"}
REFUSAL_TEXT = re.compile(r"the model refused to complete|finish_reason: content_filter|"
                          r"stopped with: (sensitive|safety|prohibited_content|blocklist|spii|recitation)\b", re.I)


def is_refusal(message):
    """Is this assistant message (pi's, from the trace) a reply the provider refused?"""
    if message.get("stopReason") != "error":
        return False
    raw = str(message.get("rawStopReason") or "").lower().rpartition(".")[2]
    return raw in REFUSAL_STOPS or bool(REFUSAL_TEXT.search(message.get("errorMessage") or ""))


def refusal_record(usage):
    """(count, details) of the refusals in `usage`. A malformed count reads as 0
    and malformed details as none: this feeds failure messages and must not
    raise over the error being reported."""
    if not isinstance(usage, dict):
        return 0, []
    try:
        count = max(int(usage.get("refusals") or 0), 0)
    except (TypeError, ValueError, OverflowError):
        count = 0
    details = usage.get("refusal_details")
    return count, [d for d in details if isinstance(d, dict)] if isinstance(details, (list, tuple)) else []


def refusal_categories(details):
    """The category of each refusal in `details` that names one, in order."""
    out = []
    for det in details:
        sd = det.get("stop_details") if isinstance(det.get("stop_details"), dict) else {}
        cat = det.get("stop_details_category") or sd.get("category") or sd.get("finishReason")
        if not cat:
            sr = str(det.get("stop_reason") or "").strip()
            if sr and sr.lower() != "refusal":
                cat = sr
        if cat:
            out.append(str(cat).strip())
    return out


def refusal_explanations(details):
    """Any provider-supplied plain-text refusal explanation in `details`, in order."""
    out = []
    for det in details:
        sd = det.get("stop_details") if isinstance(det.get("stop_details"), dict) else {}
        text = det.get("stop_details_explanation") or sd.get("explanation")
        if isinstance(text, str) and text.strip():
            out.append(text.strip())
    return out


def refusal_summary(usage, *, model=None):
    """Summarize provider safety refusals recorded in `usage` by model, count,
    and category; returns None when the call recorded no refusals."""
    if not isinstance(usage, dict):
        return None
    count, details = refusal_record(usage)
    count = max(count, len(details), 1 if usage.get("refused") else 0)
    if count <= 0:
        return None
    cat_counts = {}
    for cat in refusal_categories(details):
        cat_counts[cat] = cat_counts.get(cat, 0) + 1
    if not cat_counts:
        cat_text = "category: unknown"
    elif len(cat_counts) == 1:
        cat_text = f"category: {next(iter(cat_counts))}"
    else:
        cat_text = "categories: " + ", ".join(
            f"{k} ({n})" if n > 1 else k for k, n in cat_counts.items()
        )
    noun = "reply" if count == 1 else "replies"
    who = f" from {model}" if model else ""
    return f"provider refused {count} {noun}{who} ({cat_text})"


def format_call_failure(result, *, model=None, reason=None):
    """Format a harness/workspace call failure, placing provider refusals
    (model, count, category) ahead of downstream validator or missing-output text."""
    res = result if isinstance(result, dict) else {}
    usage = res.get("usage") if isinstance(res.get("usage"), dict) else {}
    parts = []
    ref = refusal_summary(usage, model=model)
    if ref:
        parts.append(ref)
    if reason:
        parts.append(str(reason))
    rc = res.get("rc")
    if rc not in (0, None):
        parts.append(f"pi exit {rc}")
    fatal = res.get("fatal")
    if fatal:
        parts.append(f"fatal: {fatal}")
    api_err = usage.get("api_error")
    if api_err and (not fatal or str(api_err) not in str(fatal)):
        parts.append(f"api_error: {api_err}")
    trace = res.get("trace")
    if trace is not None:
        parts.append(f"trace: {trace}")
    return "; ".join(parts)


def key_of(cell, key_fields):
    return "|".join(str(cell.get(k)) for k in key_fields)


# The loop's optional settings (pi_tools.ts's header says what each does).
# Unset, a call runs the default loop: the ForecastBench driver's.
LOOP_OPTIONS = ("floor_counts", "coverage", "withhold_final", "warn_missing_keys", "max_turns", "debrief",
                "flat_context", "submit_validator")

RESERVED_TOOL_NAMES = frozenset({"web_search", "read_page", "submit_cells", "submit_forecast", "get_cells"})
EXTRA_TOOL_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$")
EXTRA_TOOL_KEYS = frozenset({"name", "description", "parameters", "handler", "prune_result", "timeout_seconds"})
EXTRA_TOOL_HANDLER_KEYS = frozenset({"module", "file", "function", "kwargs"})
RESERVED_HANDLER_KWARGS = frozenset({"params", "workdir"})
DEFAULT_EXTRA_TOOL_TIMEOUT = 60.0


def validate_extra_tools(extra_tools, *, research_tools=RESEARCH_TOOLS, debrief=None):
    """Validate and normalize declarative `extra_tools` entries on startup.
    Fails fast with ValueError on invalid schemas, duplicate or reserved tool
    names, or malformed handler configurations. Returns a normalized list."""
    if extra_tools is None:
        return []
    if not isinstance(extra_tools, (list, tuple)):
        raise ValueError("extra_tools must be a list of tool definitions")
    reserved = set(RESERVED_TOOL_NAMES) | set(research_tools or ())
    if isinstance(debrief, dict) and isinstance(debrief.get("tool"), dict) and debrief["tool"].get("name"):
        reserved.add(debrief["tool"]["name"])
    seen = set()
    normalized = []
    for i, tool in enumerate(extra_tools):
        if not isinstance(tool, dict):
            raise ValueError(f"extra_tools[{i}] must be a dict")
        unknown_keys = set(tool) - EXTRA_TOOL_KEYS
        if unknown_keys:
            raise ValueError(f"extra_tools[{i}] has unknown keys: {sorted(unknown_keys)}")
        name = tool.get("name")
        if not isinstance(name, str) or not EXTRA_TOOL_NAME_RE.match(name):
            raise ValueError(f"extra_tools[{i}].name must match {EXTRA_TOOL_NAME_RE.pattern}: {name!r}")
        if name in reserved:
            raise ValueError(f"extra_tools[{i}].name {name!r} conflicts with a reserved tool name")
        if name in seen:
            raise ValueError(f"duplicate extra_tools name {name!r}")
        seen.add(name)

        description = tool.get("description")
        if not isinstance(description, str) or not description.strip():
            raise ValueError(f"extra_tools[{i}] ({name!r}): description must be a non-empty string")

        parameters = tool.get("parameters")
        if not isinstance(parameters, dict) or parameters.get("type") != "object":
            raise ValueError(f"extra_tools[{i}] ({name!r}): parameters must be a JSON Schema object with type='object'")
        if "properties" in parameters and not isinstance(parameters["properties"], dict):
            raise ValueError(f"extra_tools[{i}] ({name!r}): parameters.properties must be a dict")
        if "required" in parameters and (not isinstance(parameters["required"], list)
                                        or not all(isinstance(r, str) for r in parameters["required"])):
            raise ValueError(f"extra_tools[{i}] ({name!r}): parameters.required must be a list of strings")
        try:
            json.dumps(parameters, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"extra_tools[{i}] ({name!r}): parameters must be JSON-serializable: {exc}") from exc

        handler = tool.get("handler")
        if not isinstance(handler, dict):
            raise ValueError(f"extra_tools[{i}] ({name!r}): handler must be a dict")
        unknown_hkeys = set(handler) - EXTRA_TOOL_HANDLER_KEYS
        if unknown_hkeys:
            raise ValueError(f"extra_tools[{i}] ({name!r}): handler has unknown keys: {sorted(unknown_hkeys)}")
        has_module = "module" in handler and handler["module"] is not None
        has_file = "file" in handler and handler["file"] is not None
        if has_module == has_file:
            raise ValueError(f"extra_tools[{i}] ({name!r}): handler must specify exactly one of 'module' or 'file'")
        if has_module:
            mod = handler["module"]
            if not isinstance(mod, str) or not mod or not all(part.isidentifier() for part in mod.split(".")):
                raise ValueError(f"extra_tools[{i}] ({name!r}): handler.module must be a valid Python module path: {mod!r}")
            norm_handler = {"module": mod}
        else:
            fpath = handler["file"]
            if not isinstance(fpath, str) or not fpath.strip():
                raise ValueError(f"extra_tools[{i}] ({name!r}): handler.file must be a non-empty file path string")
            norm_handler = {"file": os.path.abspath(fpath)}

        fn_name = handler.get("function")
        if not isinstance(fn_name, str) or not fn_name.isidentifier():
            raise ValueError(f"extra_tools[{i}] ({name!r}): handler.function must be a valid Python identifier: {fn_name!r}")
        norm_handler["function"] = fn_name

        hkwargs = handler.get("kwargs")
        if hkwargs is not None:
            if not isinstance(hkwargs, dict) or not all(isinstance(k, str) for k in hkwargs):
                raise ValueError(f"extra_tools[{i}] ({name!r}): handler.kwargs must be a dict with string keys")
            bad_kw = RESERVED_HANDLER_KWARGS & set(hkwargs)
            if bad_kw:
                raise ValueError(f"extra_tools[{i}] ({name!r}): handler.kwargs cannot contain reserved keys {sorted(bad_kw)}")
            try:
                json.dumps(hkwargs, allow_nan=False)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"extra_tools[{i}] ({name!r}): handler.kwargs must be JSON-serializable: {exc}") from exc
            if hkwargs:
                norm_handler["kwargs"] = copy.deepcopy(hkwargs)

        prune_result = tool.get("prune_result", False)
        if not isinstance(prune_result, bool):
            raise ValueError(f"extra_tools[{i}] ({name!r}): prune_result must be a bool")

        timeout_seconds = tool.get("timeout_seconds", DEFAULT_EXTRA_TOOL_TIMEOUT)
        if timeout_seconds is None:
            timeout_seconds = DEFAULT_EXTRA_TOOL_TIMEOUT
        if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
                or not math.isfinite(timeout_seconds) or timeout_seconds <= 0):
            raise ValueError(f"extra_tools[{i}] ({name!r}): timeout_seconds must be a positive finite number")

        normalized.append({
            "name": name,
            "description": description,
            "parameters": copy.deepcopy(parameters),
            "handler": norm_handler,
            "prune_result": prune_result,
            "timeout_seconds": float(timeout_seconds),
        })
    return normalized


def write_spec(workdir, *, cell_schema, key_fields, allowed_keys, tool_descriptions,
               min_research=0, research_tools=RESEARCH_TOOLS, final_extra=None, cells_tool=True,
               tool_parameters=None, extra_tools=None, **loop):
    """spec.json for pi_tools.ts. tool_descriptions: {tool name: description}
    for every tool offered (research tools, submit_forecast, and submit_cells
    unless cells_tool is False); tool_parameters: {tool name: JSON schema} to
    replace a tool's built-in parameters; extra_tools: optional list of
    declarative custom tools validated by validate_extra_tools; `loop`: LOOP_OPTIONS."""
    unknown = set(loop) - set(LOOP_OPTIONS)
    if unknown:
        raise TypeError(f"unknown loop options {sorted(unknown)}; have {LOOP_OPTIONS}")
    normalized_extra = validate_extra_tools(extra_tools, research_tools=research_tools, debrief=loop.get("debrief"))
    tools = {name: {"description": tool_descriptions[name],
                    **({"parameters": tool_parameters[name]} if name in (tool_parameters or {}) else {})}
             for name in list(research_tools) + (["submit_cells"] if cells_tool else []) + ["submit_forecast"]}
    spec = {"tool_cli": TOOL_CLI, "research_tools": list(research_tools), "min_research": min_research,
            "tools": tools, "cell_schema": cell_schema, "key_fields": list(key_fields),
            "allowed_keys": list(allowed_keys), "final_extra": final_extra or {},
            **({"extra_tools": normalized_extra} if normalized_extra else {}),
            **{k: v for k, v in loop.items() if v is not None}}
    os.makedirs(workdir, exist_ok=True)
    with open(os.path.join(workdir, "spec.json"), "w") as f:
        json.dump(spec, f, indent=1)
    return spec


def pi_argv(pi=DEFAULT_PI):
    if not pi:
        raise RuntimeError(f"no pi: run `npm ci` in the fri-forecaster checkout, or set FORECASTER_PI "
                           f"to a pi {PINNED_PI_VERSION} executable or cli.js")
    return ["node", pi] if pi.endswith(".js") else [pi]


def pi_version(pi=DEFAULT_PI):
    try:
        return subprocess.run(pi_argv(pi) + ["--version"], capture_output=True, text=True,
                              timeout=60).stdout.strip().splitlines()[-1]
    except Exception:
        return None


# The prompt goes to pi on STDIN and the system prompt as a file, never as
# arguments. Linux hands one argument at most 128 KiB (MAX_ARG_STRLEN): AIRO's
# joint prompt passed that on 2026-10-19, and so can a long system prompt
# shared across calls for the provider to cache. pi reads piped stdin as its
# first prompt, verbatim but for surrounding whitespace (it trims), so what the
# model reads and prompt.txt differ by at most a trailing newline; given a path
# that exists, `--system-prompt` reads the file (system.txt) as is. Callers can
# check this flag before sending a prompt that would not fit an argument. (The
# same cap is why a debrief validator's value reaches tool_cli on stdin:
# pi_tools.ts.)
PROMPT_ON_STDIN = True


def pi_command(model, system_file, *, thinking="high", pi=DEFAULT_PI):
    return pi_argv(pi) + ["-p", "--mode", "json", *ISOLATION, "-e", EXT,
                          "--model", model, "--thinking", thinking, "--system-prompt", system_file]


def new_attempt_dir(workdir):
    """A fresh workdir/attempt-N, so a retry never reads an earlier attempt's
    pieces.jsonl or final.json."""
    os.makedirs(workdir, exist_ok=True)
    n = 1 + max([int(d.split("-", 1)[1]) for d in os.listdir(workdir)
                 if d.startswith("attempt-") and d.split("-", 1)[1].isdigit()] or [0])
    path = os.path.join(workdir, f"attempt-{n}")
    os.makedirs(path)
    return path


def parse_events(lines):
    """pi's JSON event stream -> (evidence, usage). usage has turns, tokens, cost.
    pi (0.99) puts a tool's args on tool_execution_start and its result on
    tool_execution_end: they are joined by toolCallId. A reply the provider
    refused (is_refusal) is an api_error like any failed reply, and is counted
    apart: `refusals`, and `refused` when the last reply of the call was one.
    `provider_stream_diagnostic` records (appended from pi_tools.ts's
    `provider_stream_event` hook) enrich refusal diagnostics with `stop_details`
    (incl. `stop_details_category`) and `input_transformations`."""
    args_by_id = {}
    evidence, turns = [], 0
    refusal_by_reply = {}
    refusal_order = []
    stream_diags = []
    input_transforms = []
    usage = {"turns": 0, "input_tokens": 0, "output_tokens": 0, "cached_tokens": 0, "cost_usd": 0.0, "api_error": None,
             "refusals": 0, "refused": False, "compactions": 0, "compaction_failures": 0}
    for line in lines:
        if not line.strip():
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("type") == "tool_execution_start":
            args_by_id[e.get("toolCallId")] = e.get("args")
        if e.get("type") == "tool_execution_end" and e.get("toolName") in RESEARCH_TOOLS:
            res = e.get("result")
            det = (res or {}).get("details") if isinstance(res, dict) else None
            result = det if det is not None else res
            evidence.append({"tool": e["toolName"],
                             "args": e.get("args") if e.get("args") is not None else args_by_id.get(e.get("toolCallId")),
                             "result": result,
                             "error": (result or {}).get("error") if isinstance(result, dict) else None})
        if e.get("type") == "compaction_end":
            if e.get("result"):
                usage["compactions"] += 1
            elif not e.get("aborted"):
                usage["compaction_failures"] += 1
        if e.get("type") == "provider_stream_diagnostic":
            stream_diags.append(e)
            if e.get("input_transformations"):
                input_transforms.append({
                    "reply": e.get("reply"),
                    "response_id": e.get("response_id"),
                    "transformations": e["input_transformations"],
                })
        if e.get("type") == "message_end" and (e.get("message") or {}).get("role") == "assistant":
            msg = e["message"]
            u = (msg.get("usage") or {})
            turns += 1
            usage["input_tokens"] += int(u.get("input") or 0)
            usage["output_tokens"] += int(u.get("output") or 0)
            usage["cached_tokens"] += int(u.get("cacheRead") or 0)
            usage["cost_usd"] = round(usage["cost_usd"] + float(((u.get("cost") or {}).get("total")) or 0), 6)
            if msg.get("stopReason") == "error":
                usage["api_error"] = (msg.get("errorMessage") or "error")[:300]
            refused = is_refusal(msg)
            usage["refused"] = refused
            usage["refusals"] += refused
            if refused:
                rec = {
                    "reply": turns,
                    "response_id": msg.get("responseId"),
                    "stop_reason": msg.get("rawStopReason"),
                    "error_message": (msg.get("errorMessage") or "")[:300] or None,
                }
                refusal_by_reply[turns] = rec
                refusal_order.append(rec)
            for diag in msg.get("diagnostics") or []:
                if isinstance(diag, dict) and diag.get("type") == "anthropic_input_transformations":
                    tx = (diag.get("details") or {}).get("transformations") or []
                    if tx:
                        input_transforms.append({
                            "reply": turns,
                            "response_id": msg.get("responseId"),
                            "transformations": tx,
                        })
    # Fold stream diagnostics into refusal_details by reply number or response_id.
    by_resp = {r["response_id"]: r for r in refusal_order if r.get("response_id")}
    for sd in stream_diags:
        is_ref_diag = bool(sd.get("refusal") or sd.get("stop_details") is not None)
        if not is_ref_diag:
            continue
        target = by_resp.get(sd.get("response_id")) or refusal_by_reply.get(sd.get("reply"))
        if target is None:
            target = {
                "reply": sd.get("reply"),
                "response_id": sd.get("response_id"),
                "stop_reason": sd.get("stop_reason"),
                "error_message": sd.get("error_message"),
            }
            refusal_order.append(target)
            if sd.get("reply") is not None:
                refusal_by_reply[sd["reply"]] = target
            if sd.get("response_id"):
                by_resp[sd["response_id"]] = target
        if sd.get("response_id") and not target.get("response_id"):
            target["response_id"] = sd["response_id"]
        if sd.get("stop_reason") and not target.get("stop_reason"):
            target["stop_reason"] = sd["stop_reason"]
        if sd.get("stop_details") is not None:
            target["stop_details"] = sd["stop_details"]
        if sd.get("stop_details_category"):
            target["stop_details_category"] = sd["stop_details_category"]
        if sd.get("stop_details_explanation"):
            target["stop_details_explanation"] = sd["stop_details_explanation"]
        if sd.get("input_transformations"):
            target["input_transformations"] = sd["input_transformations"]
    if refusal_order:
        usage["refusal_details"] = refusal_order
    if input_transforms:
        # Deduplicate identical (reply, response_id) transformation entries when both
        # provider_stream_event and message_end.diagnostics saw the same reply.
        dedup, seen_tx = [], set()
        for item in input_transforms:
            k = (item.get("reply"), item.get("response_id"))
            if k in seen_tx:
                continue
            seen_tx.add(k)
            dedup.append(item)
        dedup.sort(key=lambda item: (item.get("reply") is None, item.get("reply") or 0))
        usage["input_transformations"] = dedup
    usage["turns"] = turns
    usage["research_ok"] = sum(1 for ev in evidence if not ev["error"])
    usage["research_failed"] = sum(1 for ev in evidence if ev["error"])
    return evidence, usage


def collect(workdir, key_fields, allowed_keys):
    """pieces.jsonl + final.json -> (cells, answer, delivery). Only allowed
    keys are kept; the final answer's cells override the pieces'."""
    allowed = set(allowed_keys)
    received, delivery = {}, {"cells_calls": 0, "cells_in_pieces": 0, "cells_in_final": 0}
    pieces = os.path.join(workdir, "pieces.jsonl")
    if os.path.exists(pieces):
        for line in open(pieces):
            if not line.strip():
                continue
            p = json.loads(line)
            delivery["cells_calls"] += 1
            for f in p.get("forecasts") or []:
                if isinstance(f, dict) and key_of(f, key_fields) in allowed:
                    received[key_of(f, key_fields)] = f
    delivery["cells_in_pieces"] = len(received)
    final_path = os.path.join(workdir, "final.json")
    answer = json.load(open(final_path))["answer"] if os.path.exists(final_path) else {}
    for f in answer.get("forecasts") or []:
        if isinstance(f, dict) and key_of(f, key_fields) in allowed:
            received[key_of(f, key_fields)] = f
            delivery["cells_in_final"] += 1
    return received, answer, delivery


class IsolatedEnv(dict):
    """Complete environment passed to pi_env() without merging os.environ."""


def pi_env(model, env=None):
    """pi's environment: the process's, the caller's `env` over it (or `env`
    alone when it is an IsolatedEnv), then the billing rules above: no login
    token, the model's provider key present (keys.KEY_FOR), an agent directory
    without a login."""
    if isinstance(env, IsolatedEnv):
        full = dict(env)
    else:
        full = dict(os.environ, **(env or {}))
    for k in LOGIN_TOKENS:
        full.pop(k, None)
    key = KEY_FOR.get(model.partition("/")[0])
    if key and not full.get(key):
        raise RuntimeError(f"{model}: {key} is not set; pi is billed to API keys only (keys.load_keys reads the env file)")
    agent = full.get("PI_CODING_AGENT_DIR") or AGENT_DIR
    os.makedirs(agent, exist_ok=True)
    auth = read_json(os.path.join(agent, "auth.json")) or {}
    logins = sorted(p for p, v in auth.items() if isinstance(v, dict) and v.get("type") == "oauth")
    if logins:
        raise RuntimeError(f"{agent}/auth.json holds a login for {', '.join(logins)}; pi is billed to API keys only: "
                           f"point PI_CODING_AGENT_DIR at a directory without one")
    full["PI_CODING_AGENT_DIR"] = agent
    return full


def run(*, model, system, prompt, workdir, cell_schema, key_fields, allowed_keys, tool_descriptions,
        min_research=0, research_tools=RESEARCH_TOOLS, final_extra=None, cells_tool=True,
        thinking="high", pi=DEFAULT_PI, cwd=None, env=None, timeout=None, tool_parameters=None,
        extra_tools=None, retries=0, **loop):
    """One pi call, in a fresh workdir/attempt-N (returned as "workdir").
    Writes spec.json, prompt.txt, system.txt, events.jsonl, stderr.txt there
    (and pi_tools.ts writes pieces.jsonl, final.json, debrief.json, flat.json
    under flat_context, and fatal.json when it stops a call that cannot go on: a full context that
    compaction did not mend, or reply after reply failing; "fatal" is its
    error, also in usage, and the cells delivered before it are kept). pi's
    environment is pi_env's: billed to API keys only. A call that ends in a
    provider error with no cells (usage["api_error"]) is made again, up to
    `retries` times, each in its own attempt folder, RETRY_BACKOFF seconds
    times the attempt number apart; a refused API key (auth_error) is not."""
    normalized_extra = validate_extra_tools(extra_tools, research_tools=research_tools, debrief=loop.get("debrief"))
    full_env = pi_env(model, env)
    for attempt in range(retries + 1):
        res = _call(model=model, system=system, prompt=prompt, workdir=workdir, cell_schema=cell_schema,
                    key_fields=key_fields, allowed_keys=allowed_keys, tool_descriptions=tool_descriptions,
                    min_research=min_research, research_tools=research_tools, final_extra=final_extra,
                    cells_tool=cells_tool, thinking=thinking, pi=pi, cwd=cwd, env=full_env, timeout=timeout,
                    tool_parameters=tool_parameters, extra_tools=normalized_extra or None, **loop)
        if res["cells"] or not res["usage"]["api_error"] or auth_error(res["usage"]) or attempt == retries:
            return res
        time.sleep(RETRY_BACKOFF * (attempt + 1))


def _call(*, model, system, prompt, workdir, cell_schema, key_fields, allowed_keys, tool_descriptions,
          min_research, research_tools, final_extra, cells_tool, thinking, pi, cwd, env, timeout,
          tool_parameters, extra_tools, **loop):
    workdir = new_attempt_dir(workdir)
    write_spec(workdir, cell_schema=cell_schema, key_fields=key_fields, allowed_keys=allowed_keys,
               tool_descriptions=tool_descriptions, min_research=min_research,
               research_tools=research_tools, final_extra=final_extra, cells_tool=cells_tool,
               tool_parameters=tool_parameters, extra_tools=extra_tools, **loop)
    open(os.path.join(workdir, "prompt.txt"), "w").write(prompt)
    system_file = os.path.abspath(os.path.join(workdir, "system.txt"))  # pi may run in another cwd
    open(system_file, "w").write(system)
    cmd = pi_command(model, system_file, thinking=thinking, pi=pi)
    full_env = dict(env, FORECASTER_OUT=workdir, FORECASTER_PY=sys.executable)
    t0 = datetime.now(timezone.utc)
    events_path = os.path.join(workdir, "events.jsonl")
    with open(events_path, "w") as ev, open(os.path.join(workdir, "stderr.txt"), "w") as err:
        try:
            rc = subprocess.run(cmd, input=prompt.encode(), stdout=ev, stderr=err, env=full_env, cwd=cwd,
                                timeout=timeout).returncode
        except subprocess.TimeoutExpired:
            rc = "timeout"
    secs = (datetime.now(timezone.utc) - t0).total_seconds()
    diag_path = os.path.join(workdir, "stream_diagnostics.jsonl")
    if os.path.exists(diag_path):
        diag_text = open(diag_path, encoding="utf-8").read()
        if diag_text.strip():
            needs_nl = os.path.exists(events_path) and os.path.getsize(events_path) > 0
            if needs_nl:
                with open(events_path, "rb") as ef:
                    ef.seek(-1, os.SEEK_END)
                    needs_nl = ef.read(1) != b"\n"
            with open(events_path, "a", encoding="utf-8") as ef:
                if needs_nl:
                    ef.write("\n")
                ef.write(diag_text)
                if not diag_text.endswith("\n"):
                    ef.write("\n")
    with open(events_path, encoding="utf-8") as ef:
        evidence, usage = parse_events(ef)
    usage["harness"] = "pi"
    usage["seconds"] = round(secs)
    cells, answer, delivery = collect(workdir, key_fields, allowed_keys)
    # flat_context (pi_tools.ts writes flat.json): the submit_cells calls that
    # delivered nothing, the replies the provider refused, and the times the
    # conversation was replaced by the ledger on account of either.
    delivery.update(read_json(os.path.join(workdir, "flat.json")) or {})
    final = read_json(os.path.join(workdir, "final.json")) or {}
    fatal = (read_json(os.path.join(workdir, "fatal.json")) or {}).get("error")
    usage["fatal"] = fatal
    # The model as pi resolved it (pi_tools.ts writes model.json). pi gives a
    # model that a models.json defines without limits 128,000 tokens of context
    # and 16,384 of output: at that size most long answers are cut off, so say so.
    limits = read_json(os.path.join(workdir, "model.json"))
    usage["model_limits"] = limits
    usage["limits_fallback"] = bool(limits) and (limits.get("context_window"), limits.get("max_tokens")) == PI_FALLBACK_LIMITS
    if usage["limits_fallback"]:
        print(f"fri_forecaster: pi runs {model} at its fallback limits ({PI_FALLBACK_LIMITS[0]:,} context, "
              f"{PI_FALLBACK_LIMITS[1]:,} output): give its models.json entry contextWindow, maxTokens, "
              f"reasoning, thinkingLevelMap, and compat (or omit the custom models.json entry so pi "
              f"inherits its provider default)",
              file=sys.stderr)
    return {"rc": rc, "seconds": secs, "evidence": evidence, "usage": usage, "cells": cells,
            "answer": answer, "delivery": delivery, "forced": bool(final.get("forced")), "fatal": fatal,
            "debrief": read_json(os.path.join(workdir, "debrief.json")),
            "trace": events_path, "workdir": workdir}


def read_json(path):
    return json.load(open(path)) if os.path.exists(path) else None
