#!/usr/bin/env python3
"""The research tools as a one-shot CLI for the pi extension (pi_tools.ts):
`tool_cli.py web_search '{"query": ...}'` prints the JSON fri_forecaster.tools
returns. One implementation for every harness, so comparisons are of loops,
not search stacks. Keys come from the environment the harness passes down.

The search backend also comes from that environment. FORECASTER_SEARCH is
exa (exa_tools.py deep, the default), exa-lite (exa_tools.py lite),
perplexity-fast (perplexity_tools.py + Exa /contents), tavily (tools.py),
or keenable (keenable_tools.py): the same tools and result shapes. A caller
sets it for each call with harness.run(env=...).

`tool_cli.py validate` (arguments on stdin: {file, function, kwargs, value})
runs a caller's debrief validator, `function(value, **kwargs)` from the
Python file `file`, and prints {"problems": [...]}.

`tool_cli.py call` (arguments on stdin: {handler, params, workdir}) runs a
caller's declarative `extra_tools` handler (loaded from `handler["module"]` via
importlib.import_module or `handler["file"]` via spec_from_file_location),
invokes `function(params, workdir=workdir, **kwargs)` (omitting `workdir` when
not accepted by the callable's signature), and prints {"ok": true, "result": ...}
or {"ok": false, "error": ...}."""
import contextlib
import importlib
import importlib.util
import inspect
import json
import os
import random
import sys
import time
import traceback

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fri_forecaster import exa_tools, keenable_tools, perplexity_tools, tools  # noqa: E402
from fri_forecaster.keys import load_keys  # noqa: E402

SEARCH_ENV = "FORECASTER_SEARCH"
DEFAULT_SEARCH = "exa"
# Primary key per backend (single env var name for backwards compatibility with callers).
SEARCH_KEYS = {
    "exa": "EXA_API_KEY",
    "exa-lite": "EXA_API_KEY",
    "tavily": "TAVILY_API_KEY",
    "perplexity-fast": "PERPLEXITY_API_KEY",
}
# All required keys per backend (`perplexity-fast` also needs EXA_API_KEY for read_page via Exa /contents).
SEARCH_REQUIRED_KEYS = {
    "exa": ("EXA_API_KEY",),
    "exa-lite": ("EXA_API_KEY",),
    "tavily": ("TAVILY_API_KEY",),
    "perplexity-fast": ("PERPLEXITY_API_KEY", "EXA_API_KEY"),
}
BACKENDS = {
    "tavily": tools,
    "exa": exa_tools,
    "exa-lite": exa_tools.LITE_BACKEND,
    "keenable": keenable_tools,
    "perplexity-fast": perplexity_tools,
}


def required_search_keys(name=None):
    """Return the tuple of required API key env var names for `name` (default: active backend)."""
    backend_name = search_name() if name is None else name
    if backend_name in SEARCH_REQUIRED_KEYS:
        return SEARCH_REQUIRED_KEYS[backend_name]
    primary = SEARCH_KEYS.get(backend_name)
    return (primary,) if primary else ()


def search_name():
    name = (os.environ.get(SEARCH_ENV, "").strip().lower() or DEFAULT_SEARCH)
    if name not in BACKENDS:
        sys.exit(f"{SEARCH_ENV}={name!r}: have {', '.join(BACKENDS)}")
    return name


def backend():
    return BACKENDS[search_name()]


def web_search(**args):
    return backend().web_search(**args)


def read_page(url, offset=0):
    if tools.domain_blocked(url, tools.blocked_domains()) or tools.is_blocked(url, tools.blocked_patterns()):
        return {"url": url, "text": "", "error": "page read failed: page unavailable"}
    from fri_forecaster.prior_forecast import read_snapshot as read_prior
    prior = read_prior(url, offset)
    if prior is not None:
        return prior
    from fri_forecaster.news_cache import read_snapshot
    cached = read_snapshot(url, offset)
    return cached if cached is not None else backend().read_page(url, offset)


FN = {"web_search": web_search, "read_page": read_page}
# Tavily answers 429 when many agents search at once (2026-10-06 practice
# run: 32 concurrent calls, ~1,700 failures). Back off and retry here, not in
# the shared tools.py implementation.
BACKOFF = [2, 5, 10, 20, 40]


def rate_limited(res):
    return isinstance(res, dict) and "429" in str(res.get("error") or "")


def call(fn, args, sleep=time.sleep):
    res = fn(**args)
    for wait in BACKOFF:
        if not rate_limited(res):
            break
        sleep(wait * random.uniform(0.75, 1.25))
        res = fn(**args)
    return res


def validate(function, value, file=None, module=None, kwargs=None):
    if bool(file) == bool(module):
        raise ValueError("validate requires exactly one of 'file' or 'module'")
    if module:
        mod = importlib.import_module(module)
    else:
        spec = importlib.util.spec_from_file_location("forecaster_validator", file)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return {"problems": [str(p) for p in (getattr(mod, function)(value, **(kwargs or {})) or [])]}


def load_cells(workdir):
    """Load cells delivered so far in `workdir` (pieces.jsonl + final.json),
    filtered to spec.json's allowed_keys using spec.json's key_fields.
    Returns {key: cell}."""
    from fri_forecaster import harness
    with open(os.path.join(workdir, "spec.json")) as f:
        spec = json.load(f)
    cells, _, _ = harness.collect(workdir, spec["key_fields"], spec["allowed_keys"])
    return cells


def _load_handler(handler):
    if not isinstance(handler, dict):
        raise ValueError("handler must be a dict")
    fn_name = handler.get("function")
    if not isinstance(fn_name, str) or not fn_name:
        raise ValueError("handler.function must be a non-empty string")
    has_module = "module" in handler and handler["module"] is not None
    has_file = "file" in handler and handler["file"] is not None
    if has_module == has_file:
        raise ValueError("handler must specify exactly one of 'module' or 'file'")
    if has_module:
        module = importlib.import_module(handler["module"])
    else:
        spec = importlib.util.spec_from_file_location("forecaster_extra_tool", handler["file"])
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load module from {handler['file']!r}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    fn = getattr(module, fn_name)
    if not callable(fn):
        raise TypeError(f"handler function {fn_name!r} is not callable")
    return fn


def _invoke_handler(fn, params, workdir, kwargs):
    call_kwargs = dict(kwargs or {})
    try:
        sig = inspect.signature(fn)
    except (ValueError, TypeError):
        return fn(params, workdir=workdir, **call_kwargs)
    sig_params = sig.parameters
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig_params.values())
    params_kw_only = "params" in sig_params and sig_params["params"].kind is inspect.Parameter.KEYWORD_ONLY
    has_pos = any(
        p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD,
                   inspect.Parameter.VAR_POSITIONAL)
        for p in sig_params.values()
    )
    if "workdir" in sig_params or has_var_kw:
        call_kwargs["workdir"] = workdir
    if params_kw_only:
        call_kwargs["params"] = params
        return fn(**call_kwargs)
    if has_pos:
        return fn(params, **call_kwargs)
    if "params" in sig_params or has_var_kw:
        call_kwargs["params"] = params
    return fn(**call_kwargs)


def call_extra(handler, params=None, workdir=None):
    """Execute a declarative extra_tool handler and return a JSON-safe envelope:
    {"ok": True, "result": value} or {"ok": False, "error": "<Type>: <msg>"}.
    Redirects handler stdout to stderr so stdout remains clean JSON."""
    try:
        if not isinstance(handler, dict):
            raise ValueError("handler must be a dict")
        kwargs = handler.get("kwargs") or {}
        if not isinstance(kwargs, dict):
            raise ValueError("handler.kwargs must be a dict")
        with contextlib.redirect_stdout(sys.stderr):
            fn = _load_handler(handler)
            res = _invoke_handler(fn, {} if params is None else params, workdir, kwargs)
        json.dumps(res, allow_nan=False)
        return {"ok": True, "result": res}
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def main():
    if len(sys.argv) < 2:
        sys.exit("usage: tool_cli.py <web_search|read_page|validate|call> [args]")
    if sys.argv[1] == "validate":
        print(json.dumps(validate(**json.load(sys.stdin))))
        return
    if sys.argv[1] == "call":
        try:
            req = json.load(sys.stdin)
            if not isinstance(req, dict):
                raise ValueError("call request must be a JSON object")
            envelope = call_extra(req.get("handler"), req.get("params"), req.get("workdir"))
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            envelope = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        print(json.dumps(envelope, allow_nan=False))
        return
    load_keys()
    tool, args = sys.argv[1], json.loads(sys.argv[2] if len(sys.argv) > 2 else "{}")
    if tool not in FN:
        sys.exit(f"unknown tool {tool!r}")
    print(json.dumps(call(FN[tool], args)))


if __name__ == "__main__":
    main()
