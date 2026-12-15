"""API keys: one file for the installation, read by every project.

$FORECASTER_ENV_FILE, else ~/.config/fri-forecaster/env: KEY=value lines
(`export ` and quotes tolerated), mode 600, outside the repository. Every
dashboard and submission gets its keys here and nowhere else, so two jobs
cannot hold different keys for one provider.

load_keys() puts the model and search keys (KEYS) in the environment; a
variable already set is never overridden. value() reads any one name without
exporting it, for a key only one step needs.

    python -m fri_forecaster.keys     # the file and the names it holds, never a value
"""
import os
import sys
from pathlib import Path

# pi provider id -> the API key it bills to (harness.run requires the model's).
KEY_FOR = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY", "google": "GEMINI_API_KEY",
           "xai": "XAI_API_KEY", "meta": "META_API_KEY", "openrouter": "OPENROUTER_API_KEY",
           "deepinfra": "DEEPINFRA_API_KEY"}
KEYS = ("TAVILY_API_KEY", "EXA_API_KEY", "KEENABLE_API_KEY", "PERPLEXITY_API_KEY") + tuple(KEY_FOR.values())


# Epoch's `organization`, by substring -> pi provider id (direct lab APIs only).
LABS = ("anthropic", "openai", "google", "xai", "meta")

# Canonical lab name -> direct provider API key env var (direct lab APIs only;
# OpenRouter is never recommended or used as a fallback).
LAB_KEY_HINTS = {
    "Anthropic": "ANTHROPIC_API_KEY",
    "OpenAI": "OPENAI_API_KEY",
    "Google DeepMind": "GEMINI_API_KEY",
    "xAI": "XAI_API_KEY",
    "Meta": "META_API_KEY",
    "Moonshot": "MOONSHOT_API_KEY",
    "Alibaba": "DASHSCOPE_API_KEY",
    "DeepSeek": "DEEPSEEK_API_KEY",
    "Z.ai": "ZAI_API_KEY",
    "Mistral AI": "MISTRAL_API_KEY",
    "MiniMax": "MINIMAX_API_KEY",
    "Cohere": "COHERE_API_KEY",
}
_PROVIDER_BY_KEY = {env_var: provider for provider, env_var in KEY_FOR.items()}


def provider_of(organization):
    """The pi provider for an index record's lab, or None when there is none."""
    org = (organization or "").lower()
    return next((p for p in LABS if p in org), None)


def _lab_from_token(text):
    low = (text or "").strip().lower()
    if not low:
        return None
    if "anthropic" in low or low.startswith("claude"):
        return "Anthropic"
    if "openai" in low or low.startswith(("gpt", "o1-", "o3-", "o4-")) or low in ("o1", "o3", "o4"):
        return "OpenAI"
    if "google" in low or low.startswith(("gemini", "gemma")):
        return "Google DeepMind"
    if low == "xai" or low.startswith(("xai", "x-ai", "x.ai", "grok")) or "x.ai" in low:
        return "xAI"
    if "meta" in low or low.startswith(("llama", "muse")):
        return "Meta"
    if "deepseek" in low:
        return "DeepSeek"
    if "moonshot" in low or low.startswith("kimi"):
        return "Moonshot"
    if "alibaba" in low or low.startswith("qwen"):
        return "Alibaba"
    if "z.ai" in low or "zhipu" in low or low.startswith(("z-ai", "glm")):
        return "Z.ai"
    if "mistral" in low or low.startswith(("mixtral", "magistral")):
        return "Mistral AI"
    if "minimax" in low:
        return "MiniMax"
    if "microsoft" in low:
        return "Microsoft"
    if "cohere" in low:
        return "Cohere"
    return None


def canonical_lab(organization=None, *, model=None, family=None, model_name=None):
    """Canonical developer lab for the 1-model-per-lab (Rule B) cap.

    Normalizes Epoch's `Organization` variants (e.g. 'Google DeepMind',
    'Google', 'Google DeepMind,Google' -> 'Google DeepMind'; 'Meta AI' ->
    'Meta'; 'Z.ai (Zhipu AI)' -> 'Z.ai'; 'DeepSeek,Peking University' ->
    'DeepSeek'). When `organization` is absent (older rank-format snapshots),
    falls back to `model`, `family`, or `model_name`.
    """
    org = (organization or "").strip()
    if org:
        matched = _lab_from_token(org)
        return matched or org.split(",", 1)[0].strip()
    if model:
        prov, _, rest = model.partition("/")
        if prov.lower() in ("openrouter", "deepinfra") and "/" in rest:
            matched = _lab_from_token(rest.split("/", 1)[0])
            if matched:
                return matched
        matched = _lab_from_token(prov)
        if matched:
            return matched
    for candidate in (family, model_name):
        matched = _lab_from_token(candidate)
        if matched:
            return matched
    return None


def route_provider(model):
    """Normalized pi provider id from a row's `model` (`provider/id`)."""
    if not model or "/" not in model:
        return None
    prov = model.split("/", 1)[0].strip().lower()
    return "google" if prov == "gemini" else prov


def required_env_vars(organization=None, *, model=None, lab=None, model_name=None):
    """Required direct-lab API key env var(s) and routing mode for a model or lab.

    Direct lab APIs only: never recommends or falls back to OpenRouter.

    -> (env_vars, routing):
      - When `model` names an explicit direct route (e.g. `anthropic/...`,
        `meta/...`, `deepinfra/...`), returns that route's exact key.
      - An `openrouter/...` route returns ([], "disallowed_openrouter").
      - Otherwise resolves the direct lab key from `organization`, `lab`, or
        `model_name` (for older rank-format snapshots lacking `organization`).
    """
    if model:
        prov = route_provider(model)
        if prov == "openrouter":
            return [], "disallowed_openrouter"
        if prov in KEY_FOR:
            routing = "deepinfra" if prov == "deepinfra" else "direct"
            return [KEY_FOR[prov]], routing
    prov = provider_of(organization)
    if prov and prov in KEY_FOR:
        return [KEY_FOR[prov]], "direct"
    resolved_lab = lab or canonical_lab(organization, model=model, model_name=model_name)
    hint = LAB_KEY_HINTS.get(resolved_lab)
    if hint:
        return [hint], "direct"
    return [], "direct_unknown_lab"


def has_any_key(env_vars, *, env=None, held=None):
    """Return True when any env var in `env_vars` is available.

    - `env`: explicit {name: value} mapping (pure/test mode; ignores os.environ).
    - `held`: callable `held(provider)` (matches panel.unseated's hook).
    - default: loads the installation keys file and checks environment/file.
    """
    if not env_vars:
        return False
    if env is not None:
        return any(bool(env.get(name)) for name in env_vars)
    if held is not None:
        for name in env_vars:
            prov = _PROVIDER_BY_KEY.get(name)
            if prov is not None and held(prov):
                return True
        return False
    load_keys()
    return any(bool(value(name)) for name in env_vars)


def held(provider):
    """Does this installation hold the API key `provider` (a pi provider id)
    bills to? Reads the env files first, as a run would."""
    load_keys()
    name = KEY_FOR.get(provider)
    return bool(name and os.environ.get(name))


def path():
    """The installation's keys file."""
    explicit = os.environ.get("FORECASTER_ENV_FILE")
    return Path(explicit).expanduser() if explicit else Path.home() / ".config" / "fri-forecaster" / "env"


def env_paths():
    return [path()]


def parse_env(path):
    out = {}
    try:
        text = Path(path).read_text()
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        k, _, v = line.partition("=")
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        if k:
            out[k] = v
    return out


def load_keys(extra_paths=()):
    for path in list(extra_paths) + env_paths():
        values = parse_env(path)
        for k in KEYS:
            if values.get(k):
                os.environ.setdefault(k, values[k])
    return sorted(k for k in KEYS if os.environ.get(k))


def value(name):
    """One key by name, from the environment, else the keys file; None when it
    is in neither. Not exported: for a key a single step needs."""
    return os.environ.get(name) or parse_env(path()).get(name) or None


def main(argv=None):
    """Print the keys file and the names it holds (never a value). Exit 1 when
    it cannot be read or holds none."""
    names = sorted(k for k, v in parse_env(path()).items() if v)
    print(f"{path()}: {', '.join(names) if names else 'no keys (missing, unreadable or empty)'}")
    return 0 if names else 1


if __name__ == "__main__":
    sys.exit(main())
