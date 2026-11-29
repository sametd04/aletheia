"""LLM client: the CHECK24 proxy (Anthropic Messages and OpenAI Chat wire formats over urllib, bounded retries) or
the Anthropic API directly with the user's own key (official `anthropic` SDK); token + USD accounting for both.

Configuration (environment; a `.env` file in the working directory is read too, real environment wins):
  CHECK24_LLM_API_KEY      team key from hackatum.check24.de/llm (alias: LLM_API_KEY). Never printed or logged.
  ANTHROPIC_API_KEY        your own key for api.anthropic.com (provider anthropic-direct). Never printed or logged.
  REPOJUDGE_LLM_MODEL      model id (default claude-haiku-5-5 on the proxy, claude-opus-5-5 on anthropic-direct)
  REPOJUDGE_LLM_PROVIDER   anthropic | openai (proxy wire formats) | anthropic-direct. anthropic-direct is also chosen
                           when only ANTHROPIC_API_KEY is set; with a CHECK24 key too, the proxy (challenge budget) wins.
  REPOJUDGE_LLM_BASE_URL   proxy base, default https://llm.hackatum.check24.de/api/v1/proxy
  REPOJUDGE_LLM_FALLBACKS  anthropic-direct only: "off" disables server-side refusal fallbacks (on by default for
                           claude-opus-5-5 and claude-sonnet-5-5; Haiku 5.5 has none)
Legacy (Samet's llm.py): REPOJUDGE_LLM_URL + REPOJUDGE_LLM_KEY + REPOJUDGE_LLM_MODEL = full OpenAI-style endpoint URL.
"""
from __future__ import annotations

import json
import math
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

DEFAULT_BASE_URL = "https://llm.hackatum.check24.de/api/v1/proxy"
DEFAULT_MODEL = "claude-haiku-5-5"
ENDPOINT_PATHS = {"anthropic": "/anthropic/auto/v1/messages", "openai": "/openai/auto/v1/chat/completions"}
DIRECT = "anthropic-direct"
PROVIDERS = (*ENDPOINT_PATHS, DIRECT)
DIRECT_URL = "https://api.anthropic.com/v1/messages"   # informational; the SDK owns the endpoint
DIRECT_DEFAULT_MODEL = "claude-opus-5-5"
DIRECT_FALLBACK_BETA = "server-side-fallback-2026-07-01"
DIRECT_FALLBACK_MODELS = frozenset({"claude-opus-5-5", "claude-sonnet-5-5"})   # Haiku 5.5 has no server-side fallback
DIRECT_TIMEOUT_S = 120.0
RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 4
BACKOFF_S = (1.0, 2.0, 4.0)
TIMEOUT_S = 60
MAX_OUTPUT_TOKENS = 1024     # OpenAI wire format only; reasoning models (gpt-6-luna) count reasoning tokens toward it:
                             # at 400 a Keycloak prompt was cut after 251 reasoning tokens (finish_reason length)
ANTHROPIC_MAX_TOKENS = 4096  # thinking tokens count toward max_tokens on current Claude models; 400 would truncate
ANTHROPIC_EFFORT = "low"     # short judgments; thinking cannot be disabled on Opus 5.5, so its effort is lowered instead
CHARS_PER_TOKEN = 4          # dry-run estimate only; real runs use the API's own `usage` counts
EST_OUTPUT_TOKENS = 150      # a 2-sentence JSON judgment with 1-3 citations
PRICES_FILE = Path(__file__).with_name("prices.json")
DIRECT_PRICES_FILE = Path(__file__).with_name("prices_anthropic.json")


class LLMError(RuntimeError):
    """A call failed after retries, or the reply could not be read. The message never contains the key."""


class InvalidSampleError(LLMError):
    """The API answered but the sample is unusable (refusal, cut at max_tokens). Carries the billed usage."""

    def __init__(self, message: str, usage: dict | None = None, text: str = ""):
        super().__init__(message)
        self.usage = usage or {}
        self.text = text or ""     # the raw reply text (for diagnosis; may be partial when cut at max_tokens)


@dataclass(frozen=True)
class Config:
    provider: str
    url: str
    model: str
    key: str = field(repr=False)


def load_dotenv(path: Path = Path(".env")) -> None:
    """KEY=VALUE lines (optional `export`, quotes, # comments). Existing environment variables are never overwritten."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        name, value = _parse_env_line(line)
        if name and name not in os.environ:
            os.environ[name] = value


def _parse_env_line(line: str) -> tuple[str | None, str]:
    line = line.strip()
    if not line or line.startswith("#") or "=" not in line:
        return None, ""
    name, value = line.removeprefix("export ").split("=", 1)
    return name.strip(), value.strip().strip('"').strip("'")


def config_from_env() -> Config | None:
    """None means "LLM off (no key)": the deterministic pipeline runs unchanged."""
    load_dotenv()
    if all(os.environ.get(k) for k in ("REPOJUDGE_LLM_URL", "REPOJUDGE_LLM_KEY", "REPOJUDGE_LLM_MODEL")):
        return _legacy_config()
    provider = os.environ.get("REPOJUDGE_LLM_PROVIDER") or None
    if provider is not None and provider not in PROVIDERS:
        raise LLMError(f"REPOJUDGE_LLM_PROVIDER must be one of {list(PROVIDERS)}, got {provider!r}")
    if is_direct_selected(provider):
        return _direct_config()
    return _proxy_config(provider)


def is_direct_selected(provider: str | None) -> bool:
    """Forced by REPOJUDGE_LLM_PROVIDER, or the only key present is ANTHROPIC_API_KEY (a CHECK24 key keeps the proxy)."""
    has_check24_key = bool(os.environ.get("CHECK24_LLM_API_KEY") or os.environ.get("LLM_API_KEY"))
    return provider == DIRECT or (bool(os.environ.get("ANTHROPIC_API_KEY")) and not has_check24_key)


def _direct_config() -> Config | None:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return None
    return Config(DIRECT, DIRECT_URL, os.environ.get("REPOJUDGE_LLM_MODEL") or DIRECT_DEFAULT_MODEL, key)


def _proxy_config(provider: str | None) -> Config | None:
    key = os.environ.get("CHECK24_LLM_API_KEY") or os.environ.get("LLM_API_KEY")
    if not key:
        return None
    model = os.environ.get("REPOJUDGE_LLM_MODEL") or DEFAULT_MODEL
    provider = provider or infer_provider(model)
    base = (os.environ.get("REPOJUDGE_LLM_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
    return Config(provider, base + ENDPOINT_PATHS[provider], model, key)


def _legacy_config() -> Config:
    return Config("openai", os.environ["REPOJUDGE_LLM_URL"], os.environ["REPOJUDGE_LLM_MODEL"], os.environ["REPOJUDGE_LLM_KEY"])


def infer_provider(model: str) -> str:
    if model.startswith("claude-"):
        return "anthropic"
    providers = (load_prices().get(model) or {}).get("providers") or ["openai"]
    return "openai" if "openai" in providers else providers[0]


@lru_cache(maxsize=1)
def load_prices() -> dict[str, dict]:
    """USD per 1M tokens from the CHECK24 proxy list (157 models, 2026-11-28); see scripts/generate_prices.py."""
    return json.loads(PRICES_FILE.read_text())


@lru_cache(maxsize=1)
def load_direct_prices() -> dict[str, dict]:
    """Anthropic first-party USD per 1M tokens (claude-api skill, cached 2026-11-03); Haiku 5.5 for prompts <= 100K."""
    return json.loads(DIRECT_PRICES_FILE.read_text())


def price_of(model: str | None, provider: str | None = None) -> tuple[float, float] | None:
    if os.environ.get("REPOJUDGE_LLM_PRICE_IN"):
        return float(os.environ["REPOJUDGE_LLM_PRICE_IN"]), float(os.environ.get("REPOJUDGE_LLM_PRICE_OUT", "0"))
    table = load_direct_prices() if provider == DIRECT else load_prices()
    p = table.get(model or "")
    return (p["input"], p["output"] or 0.0) if p else None


def cost_usd(model: str | None, tokens_in: int, tokens_out: int, provider: str | None = None) -> float | None:
    p = price_of(model, provider)
    return round(tokens_in / 1e6 * p[0] + tokens_out / 1e6 * p[1], 6) if p else None


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN)


def complete_json(cfg: Config, system: str, user: str, sleep=time.sleep, opener=urllib.request.urlopen,
                  max_tokens: int | None = None, effort: str | None = None,
                  timeout: float | None = None) -> tuple[dict, dict]:
    """One judgment call: returns (the model's JSON object, {"input_tokens", "output_tokens"} from the API).
    Raises InvalidSampleError for a refusal or a reply cut at max_tokens, LLMError for every other failure.
    max_tokens / effort / timeout override the short-judgment defaults (None keeps them: ANTHROPIC_MAX_TOKENS or
    MAX_OUTPUT_TOKENS, ANTHROPIC_EFFORT, TIMEOUT_S or DIRECT_TIMEOUT_S); long answers such as a fix plan or code edits
    need more."""
    options = build_call_options(max_tokens, effort, timeout)
    if cfg.provider == DIRECT:
        return complete_json_direct(cfg, system, user, **options)
    return complete_json_via_proxy(cfg, system, user, sleep, opener, **options)


def build_call_options(max_tokens: int | None, effort: str | None, timeout: float | None) -> dict:
    """Only the overrides that were given, so a default call passes exactly what it passed before."""
    options = dict(max_tokens=max_tokens, effort=effort, timeout=timeout)
    return {k: v for k, v in options.items() if v is not None}


def complete_text(cfg: Config, system: str, user: str, sleep=time.sleep, opener=urllib.request.urlopen,
                  max_tokens: int | None = None, effort: str | None = None,
                  timeout: float | None = None) -> tuple[str, dict]:
    """Like complete_json, but returns the model's raw reply text (the caller parses it). A refusal or a reply cut at
    max_tokens raises InvalidSampleError carrying the billed usage and the (partial) text."""
    options = build_call_options(max_tokens, effort, timeout)
    if cfg.provider == DIRECT:
        return complete_text_direct(cfg, system, user, **options)
    return complete_text_via_proxy(cfg, system, user, sleep, opener, **options)


def complete_text_via_proxy(cfg: Config, system: str, user: str, sleep=time.sleep,
                            opener=urllib.request.urlopen, max_tokens: int | None = None, effort: str | None = None,
                            timeout: float | None = None) -> tuple[str, dict]:
    body = build_request_body(cfg, system, user, max_tokens=max_tokens, effort=effort)
    resp = post_json_with_retries(cfg.url, build_headers(cfg), body, sleep, opener,
                                  timeout=TIMEOUT_S if timeout is None else timeout)
    usage = parse_reply_usage(cfg.provider, resp)
    text = _reply_text(cfg.provider, resp)
    try:
        if cfg.provider == "anthropic":
            validate_stop_reason(resp.get("stop_reason"), (resp.get("stop_details") or {}).get("category"), usage,
                                 max_tokens=body["max_tokens"])
        else:
            validate_finish_reason(resp, usage, max_tokens=body["max_tokens"])
    except InvalidSampleError as e:
        e.text = text
        raise
    return text, usage


def complete_text_direct(cfg: Config, system: str, user: str, max_tokens: int | None = None,
                         effort: str | None = None, timeout: float | None = None) -> tuple[str, dict]:
    response = send_direct_request(cfg, system, user, **build_call_options(max_tokens, effort, timeout))
    usage = dict(input_tokens=int(response.usage.input_tokens or 0), output_tokens=int(response.usage.output_tokens or 0))
    text = "".join(b.text for b in response.content if b.type == "text")
    try:
        validate_stop_reason(response.stop_reason, getattr(response.stop_details, "category", None), usage,
                             max_tokens=max_tokens or ANTHROPIC_MAX_TOKENS)
    except InvalidSampleError as e:
        e.text = text
        raise
    return text, usage


# --- CHECK24 proxy (urllib) ---------------------------------------------------------------------------------------

def complete_json_via_proxy(cfg: Config, system: str, user: str, sleep=time.sleep,
                            opener=urllib.request.urlopen, max_tokens: int | None = None, effort: str | None = None,
                            timeout: float | None = None) -> tuple[dict, dict]:
    body = build_request_body(cfg, system, user, max_tokens=max_tokens, effort=effort)
    resp = post_json_with_retries(cfg.url, build_headers(cfg), body, sleep, opener,
                                  timeout=TIMEOUT_S if timeout is None else timeout)
    usage = parse_reply_usage(cfg.provider, resp)
    if cfg.provider == "anthropic":
        validate_stop_reason(resp.get("stop_reason"), (resp.get("stop_details") or {}).get("category"), usage,
                             max_tokens=body["max_tokens"])
    else:
        validate_finish_reason(resp, usage, max_tokens=body["max_tokens"])
    return parse_json_keeping_usage(lambda: parse_reply_json(cfg.provider, resp), usage), usage


def validate_finish_reason(resp: dict, usage: dict, max_tokens: int = MAX_OUTPUT_TOKENS) -> None:
    """OpenAI wire format: a reply cut at max_tokens is an invalid sample (billed, so it carries its usage)."""
    choices = resp.get("choices") or [{}]
    if isinstance(choices[0], dict) and choices[0].get("finish_reason") == "length":
        raise InvalidSampleError(f"invalid sample: cut at max_tokens ({max_tokens})", usage)


def parse_json_keeping_usage(parse, usage: dict) -> dict:
    """The API answered (and billed) but the text is not one JSON object: an invalid sample with its usage."""
    try:
        return parse()
    except InvalidSampleError:
        raise
    except LLMError as e:
        raise InvalidSampleError(str(e), usage) from None


def build_request_body(cfg: Config, system: str, user: str, max_tokens: int | None = None,
                       effort: str | None = None) -> dict:
    """Anthropic format: no temperature (current Claude models reject sampling params), room for thinking, low effort.
    OpenAI format: `reasoning_effort` only when an effort is given (non-reasoning models reject the field)."""
    if cfg.provider == "anthropic":
        return dict(model=cfg.model, max_tokens=max_tokens or ANTHROPIC_MAX_TOKENS,
                    output_config={"effort": effort or ANTHROPIC_EFFORT},
                    system=system, messages=[{"role": "user", "content": user}])
    body = dict(model=cfg.model, temperature=0, max_tokens=max_tokens or MAX_OUTPUT_TOKENS,
                response_format={"type": "json_object"},
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}])
    if effort:
        body["reasoning_effort"] = effort
    return body


def build_headers(cfg: Config) -> dict:
    h = {"Content-Type": "application/json", "Authorization": f"Bearer {cfg.key}"}
    if cfg.provider == "anthropic":
        h["anthropic-version"] = "2023-06-01"
    return h


def post_json_with_retries(url: str, headers: dict, body: dict, sleep=time.sleep, opener=urllib.request.urlopen,
                          timeout: float = TIMEOUT_S) -> dict:
    """Retries 429/5xx and network errors with fixed backoff (1, 2, 4 s); any other HTTP error fails at once.
    `timeout` is per attempt (socket read timeout), in seconds."""
    data = json.dumps(body).encode()
    last = "no attempt"
    for attempt in range(MAX_ATTEMPTS):
        if attempt:
            sleep(BACKOFF_S[min(attempt - 1, len(BACKOFF_S) - 1)])
        try:
            with opener(urllib.request.Request(url, data=data, headers=headers, method="POST"), timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}: {_safe_text(e.read())}"
            if e.code not in RETRY_STATUSES:
                raise LLMError(last) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = f"network error: {e}"
        except json.JSONDecodeError:
            raise LLMError("proxy reply is not JSON") from None
    raise LLMError(f"gave up after {MAX_ATTEMPTS} attempts ({last})")


def _safe_text(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")[:200]


def parse_reply_json(provider: str, resp: dict) -> dict:
    return parse_json_object(_reply_text(provider, resp))


def parse_json_object(text: str) -> dict:
    obj = _first_json_object(text)
    if not isinstance(obj, dict):
        raise LLMError("model reply is not a JSON object")
    return obj


def _reply_text(provider: str, resp: dict) -> str:
    try:
        if provider == "anthropic":
            return "".join(b.get("text", "") for b in resp["content"] if b.get("type") == "text")
        return resp["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError, AttributeError):
        raise LLMError("unexpected reply shape from the proxy") from None


def _first_json_object(text: str):
    """Models sometimes wrap JSON in ```json fences or add a sentence; take the outermost {...}."""
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            return json.loads(text[start:end + 1], strict=False)   # strict=False: raw newlines / tabs inside strings
        except json.JSONDecodeError:
            return None


def parse_reply_usage(provider: str, resp: dict) -> dict:
    u = resp.get("usage") or {}
    if provider == "anthropic":
        return dict(input_tokens=int(u.get("input_tokens") or 0), output_tokens=int(u.get("output_tokens") or 0))
    return dict(input_tokens=int(u.get("prompt_tokens") or 0), output_tokens=int(u.get("completion_tokens") or 0))


def validate_stop_reason(stop_reason: str | None, refusal_category: str | None, usage: dict,
                         max_tokens: int = ANTHROPIC_MAX_TOKENS) -> None:
    """Anthropic Messages (proxy or direct): a refusal or a reply cut at max_tokens is an invalid sample."""
    if stop_reason == "refusal":
        raise InvalidSampleError(f"refused ({refusal_category or 'no category'})", usage)
    if stop_reason == "max_tokens":
        raise InvalidSampleError(f"invalid sample: cut at max_tokens ({max_tokens})", usage)


# --- Anthropic API direct (official SDK) --------------------------------------------------------------------------

def complete_json_direct(cfg: Config, system: str, user: str, max_tokens: int | None = None,
                         effort: str | None = None, timeout: float | None = None) -> tuple[dict, dict]:
    """api.anthropic.com with the user's own key. The SDK retries 408/409/429/5xx and connection errors itself."""
    response = send_direct_request(cfg, system, user, **build_call_options(max_tokens, effort, timeout))
    usage = dict(input_tokens=int(response.usage.input_tokens or 0), output_tokens=int(response.usage.output_tokens or 0))
    validate_stop_reason(response.stop_reason, getattr(response.stop_details, "category", None), usage,
                         max_tokens=max_tokens or ANTHROPIC_MAX_TOKENS)
    text = "".join(b.text for b in response.content if b.type == "text")
    return parse_json_keeping_usage(lambda: parse_json_object(text), usage), usage


def send_direct_request(cfg: Config, system: str, user: str, max_tokens: int | None = None,
                        effort: str | None = None, timeout: float | None = None):
    """Messages API call; claude-opus-5-5 / claude-sonnet-5-5 go through the beta endpoint with server-side fallbacks.
    `timeout` (s) overrides the client's DIRECT_TIMEOUT_S for this request only."""
    import anthropic
    client = make_anthropic_client(cfg)
    request = build_direct_request(cfg, system, user, max_tokens=max_tokens, effort=effort)
    if timeout is not None:
        request["timeout"] = timeout
    try:
        if is_server_fallback_enabled(cfg.model):
            return client.beta.messages.create(betas=[DIRECT_FALLBACK_BETA], fallbacks="default", **request)
        return client.messages.create(**request)
    except anthropic.BadRequestError as e:
        raise LLMError(f"Anthropic API 400 bad request: {_redact(e.message, cfg.key)}") from None
    except anthropic.AuthenticationError:
        raise LLMError("Anthropic API 401: ANTHROPIC_API_KEY is invalid or revoked") from None
    except anthropic.PermissionDeniedError:
        raise LLMError("Anthropic API 403: this key may not use this model or feature") from None
    except anthropic.NotFoundError:
        raise LLMError(f"Anthropic API 404: model {cfg.model!r} not found or not available to this key") from None
    except anthropic.RateLimitError:
        raise LLMError("Anthropic API 429: rate limited or spend cap reached (after SDK retries)") from None
    except anthropic.APIStatusError as e:
        raise LLMError(f"Anthropic API HTTP {e.status_code}: {_redact(e.message, cfg.key)}") from None
    except anthropic.APIConnectionError as e:
        raise LLMError(f"Anthropic API network error or timeout (after SDK retries): {type(e).__name__}") from None


def build_direct_request(cfg: Config, system: str, user: str, max_tokens: int | None = None,
                         effort: str | None = None) -> dict:
    """No temperature (Opus/Sonnet 5.5 reject sampling params, Haiku 5.5 non-default ones); no `thinking` (cannot be
    disabled on Opus 5.5), low effort instead; 4096 tokens because thinking tokens count toward max_tokens."""
    return dict(model=cfg.model, max_tokens=max_tokens or ANTHROPIC_MAX_TOKENS,
                output_config={"effort": effort or ANTHROPIC_EFFORT},
                system=system, messages=[{"role": "user", "content": user}])


def is_server_fallback_enabled(model: str) -> bool:
    return model in DIRECT_FALLBACK_MODELS and os.environ.get("REPOJUDGE_LLM_FALLBACKS", "").lower() != "off"


@lru_cache(maxsize=4)
def make_anthropic_client(cfg: Config):
    """One SDK client per config (connection reuse). max_retries matches the proxy path's 4 attempts."""
    import anthropic
    return anthropic.Anthropic(api_key=cfg.key, max_retries=MAX_ATTEMPTS - 1, timeout=DIRECT_TIMEOUT_S)


def _redact(text: str | None, key: str) -> str:
    text = text or ""
    return (text.replace(key, "***") if key else text)[:200]
