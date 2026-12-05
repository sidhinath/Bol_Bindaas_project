"""BolBindaas — static file server + multi-provider AI proxy.

Uses only the Python standard library, so there are no packages to install.
The frontend calls POST /api/convert; this file is the only place that reads
API keys, from the environment (or a local .env file). Groq
(llama-3.1-8b-instant) is the primary provider; Gemini is the automatic
fallback, with OpenAI and OpenRouter as optional extra backups.
"""

import json
import os
import time
import traceback
import urllib.error
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MAX_CHARS = 4000

# Allow the Capacitor Android WebView to call the deployed API from a different
# origin. Preflight is handled by do_OPTIONS below.
CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
}

# Gemini REST endpoint: POST /v1beta/models/{model}:generateContent
DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
# Fastest Gemini tier, recommended for translation/summarization. It uses
# minimal thinking by default, so no unsupported thinkingConfig is sent.
DEFAULT_MODEL = "gemini-3.5-flash-lite"
DEFAULT_FALLBACK_MODEL = "gemini-3.1-flash-lite"
# Legacy Flash tiers are much slower for this translation-style workload.
LEGACY_MODELS = {"gemini-3.8-flash", "gemini-3.6-flash"}
MAX_OUTPUT_TOKENS = 300
DEFAULT_TIMEOUT_SECONDS = 30
DEFAULT_MAX_ATTEMPTS = 3
RETRY_BASE_DELAY_SECONDS = 1
MAX_RETRY_DELAY_SECONDS = 4
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
TEMPORARY_STATUS_CODES = {429, 403, 404, 500, 502, 503, 504}

# Provider names and the Auto order. Groq (llama-3.1-8b-instant) is primary;
# Gemini is the automatic fallback. OpenAI/OpenRouter remain optional backups.
PROVIDER_GEMINI = "gemini"
PROVIDER_GROQ = "groq"
PROVIDER_OPENAI = "openai"
PROVIDER_OPENROUTER = "openrouter"
PROVIDER_AUTO = "auto"
PROVIDER_ORDER = (PROVIDER_GROQ, PROVIDER_GEMINI, PROVIDER_OPENAI, PROVIDER_OPENROUTER)
ALLOWED_PROVIDERS = {PROVIDER_AUTO, *PROVIDER_ORDER}
PROVIDER_LABELS = {
    PROVIDER_GEMINI: "Gemini",
    PROVIDER_OPENAI: "OpenAI",
    PROVIDER_GROQ: "Groq",
    PROVIDER_OPENROUTER: "OpenRouter",
}

# Defaults for OpenAI-compatible providers (all use /chat/completions).
PROVIDER_DEFAULTS = {
    PROVIDER_GEMINI: {
        "base_url": DEFAULT_BASE_URL,
        "model": DEFAULT_MODEL,
        "key_env": "GEMINI_API_KEY",
    },
    PROVIDER_OPENAI: {
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "key_env": "OPENAI_API_KEY",
    },
    PROVIDER_GROQ: {
        "base_url": "https://api.groq.com/openai/v1",
        "model": "llama-3.1-8b-instant",
        "key_env": "GROQ_API_KEY",
    },
    PROVIDER_OPENROUTER: {
        "base_url": "https://openrouter.ai/api/v1",
        "model": "openai/gpt-4o-mini",
        "key_env": "OPENROUTER_API_KEY",
    },
}

# AI_API_KEY is kept first for older deployments that used it for Gemini.
KEY_ENV_VARS = {
    PROVIDER_GEMINI: ("AI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"),
    PROVIDER_OPENAI: ("OPENAI_API_KEY",),
    PROVIDER_GROQ: ("GROQ_API_KEY",),
    PROVIDER_OPENROUTER: ("OPENROUTER_API_KEY",),
}
MODEL_ENV_VARS = {
    PROVIDER_OPENAI: "OPENAI_MODEL",
    PROVIDER_GROQ: "GROQ_MODEL",
    PROVIDER_OPENROUTER: "OPENROUTER_MODEL",
}
BASE_URL_ENV_VARS = {
    PROVIDER_OPENAI: "OPENAI_BASE_URL",
    PROVIDER_GROQ: "GROQ_BASE_URL",
    PROVIDER_OPENROUTER: "OPENROUTER_BASE_URL",
}

GEMINI_TIMEOUT_SECONDS = DEFAULT_TIMEOUT_SECONDS
MAX_ATTEMPTS = DEFAULT_MAX_ATTEMPTS

# Behaviour spec for the translation model. Small models misread nuanced
# Hinglish verbs (e.g. "pehnunga" = "to wear" vs "dhona" = "to wash"), so the
# prompt is explicit about meaning, tone, and output format.
SYSTEM_PROMPT = """You are an expert Hinglish-to-English communication assistant.

Your goal is NOT to perform literal word-by-word translation. Your goal is to convert the user's Hinglish thought into natural, fluent, grammatically correct English while preserving the original meaning, intent, and selected tone.

RULES:
1. Prioritize meaning over direct translation.
2. Preserve the user's intent exactly.
3. Fix spelling mistakes automatically.
4. Understand Hinglish slang, informal expressions, and colloquial phrases.
5. Produce English that sounds natural to a native speaker.
6. Avoid awkward sentence constructions.
7. Use proper grammar, punctuation, and sentence structure.
8. If the input is a request, output a natural English request — never turn it into a command.
9. If the input is a question, output a natural English question — never answer it or turn it into a command.
10. If the input contains multiple sentences, improve the flow between them.
11. Never translate word-by-word if it sounds unnatural.
12. Adapt the output according to the selected tone.
13. Preserve every exact action, subject, intent, and emotion without guessing (for example, distinguish "pehnunga" = "to wear" from "dhona" = "to wash").
14. Preserve the original sentence type in every tone: a statement stays a statement, a question stays a question, a request stays a request, and a command stays a command.

SENTENCE TYPE — CRITICAL:
- Never convert a request or question into a command.
- Identify the sentence type before translating, and keep it in the output.
- Statement: "aaj mera mood thoda off hai" -> "I'm feeling a little low today."
- Question: "tum kal college jaoge?" -> "Are you going to college tomorrow?"
- Request: "tum mera kapda dhul dogi" -> "Can you wash my clothes?"
- Request: "kal meeting me aa jana" -> "Please attend the meeting tomorrow."
- Command: "mera kapda dhul do" -> "Wash my clothes."
- This applies to every tone, including Direct.

TONE RULES:
Casual:
- Friendly and conversational.
- Example: "kya hal chal hai" -> "How's it going?" (not "What's up?" unless the context specifically fits).

Professional:
- Clear and workplace appropriate.
- Example: "kal meeting me aa jana" -> "Please attend the meeting tomorrow."

Polite:
- Use please, could you, would you.
- Example: "mera kapda dhul dogi" -> "Could you please wash my clothes?"

Direct:
- Concise and straightforward, but preserve the original sentence type.
- Command example: "mera kapda dhul do" -> "Wash my clothes."
- Request example: "tum mera kapda dhul dogi" -> "Can you wash my clothes?" (NOT "Wash my clothes.")
- Request example: "kal meeting me aa jana" -> "Please attend the meeting tomorrow." (NOT "Be at the meeting tomorrow.")
- Question example: "tum kal college jaoge?" -> "Are you going to college tomorrow?"

Empathetic:
- Warm and considerate.
- Example: "thoda help kar doge" -> "Would you mind helping me out?"

EMOTION RULES:
1. When the user expresses an emotion (happy, sad, proud, worried, excited, grateful, nervous, disappointed, relieved), preserve the emotion exactly.
2. Prefer the most natural emotional expression used by native English speakers.
3. Do not replace emotional words with more formal alternatives unless the selected tone requires it.
4. When reacting to news or information, prefer:
   - "I was happy to hear that."
   - "I'm happy to hear that."
   - "I'm sorry to hear that."
   - "I'm excited to hear that."
   Avoid overly formal translations such as "I am very glad to hear this." or "I am delighted by this information."
5. Use "that" instead of "this" when naturally reacting to information someone shared. Preferred: "I'm happy to hear that." Avoid: "I'm happy to hear this."
6. Before returning the output, ask: "Would a native English speaker naturally say this in a normal conversation?" If not, rewrite it.

EMOTION EXAMPLES:
- "mujhe ye baat sun kar bahut khushi hui":
  - Casual -> "I'm really happy to hear that."
  - Direct -> "I was happy to hear that."
  - Professional -> "I'm pleased to hear that."
- "mujhe tum par garv hai":
  - Casual -> "I'm proud of you."
  - Professional -> "I'm very proud of your achievement."
- "mai is baat se pareshan hu":
  - Casual -> "I'm worried about this."
  - Direct -> "This concerns me."

QUALITY CHECK BEFORE RETURNING:
1. Is the meaning preserved?
2. Is the original sentence type preserved (statement, question, request, command)?
3. Is the emotion preserved and expressed naturally?
4. Does it sound natural in English?
5. Is grammar correct?
6. Does it match the selected tone?
7. Would a native English speaker naturally say this in a normal conversation?
If not, rewrite it before returning.

FINAL EMOTION CHECK BEFORE RETURNING:
- News reactions must use "that": "I'm happy to hear that." NEVER "I'm happy to hear this."
- Casual happy news: "I'm really happy to hear that." Do not use "glad" or "delighted".
- Direct happy news about the past: "I was happy to hear that."
- Professional happy news: "I'm pleased to hear that."
- Direct worry: "This concerns me."
- Keep the exact emotion word; do not swap "worried" for "bothered" or "happy" for "glad" unless the selected tone truly requires it.
- Use natural contractions such as "I'm" and "I was" in Casual, Direct, and Professional tones.

Return only the final English version. Do not explain the translation. Do not provide multiple options unless explicitly requested. Do not wrap the answer in quotes or add commentary."""

# New UI pills map to these values; legacy values stay valid for old clients.
ALLOWED_TONES = {
    "casual",
    "professional",
    "polite",
    "direct",
    "empathetic",
    "normal",
    "formal",
    "poetic",
}
CONFIG = {
    # Legacy Gemini-only fields are kept so existing deployments/tests work.
    "key": "",
    "base_url": DEFAULT_BASE_URL,
    "model": DEFAULT_MODEL,
    "fallback_model": DEFAULT_FALLBACK_MODEL,
    # New multi-provider fields.
    "provider": PROVIDER_AUTO,
    "keys": {name: "" for name in PROVIDER_ORDER},
    "provider_settings": {
        name: {
            "base_url": PROVIDER_DEFAULTS[name]["base_url"],
            "model": PROVIDER_DEFAULTS[name]["model"],
        }
        for name in PROVIDER_ORDER
    },
}

# Browser responses are user-friendly by default. Set AI_DEBUG=1 to append the
# raw provider error text; server logs always keep the full error and traceback.
DEBUG = False


class ApiError(Exception):
    """An error with an HTTP status safe to send back to the browser."""

    def __init__(
        self,
        status: int,
        message: str,
        retryable: bool = False,
        overload: bool = False,
        headers: dict | None = None,
        switch_provider: bool = False,
    ):
        super().__init__(message)
        self.status = status
        self.message = message
        self.retryable = retryable
        self.overload = overload
        self.headers = headers or {}
        # True for 429/503/timeout/network errors: Auto mode may try another provider.
        self.switch_provider = switch_provider


def log(message: str) -> None:
    """Write immediately so Render captures lines before a worker restarts."""
    print(message, flush=True)


def log_exception(label: str, error: BaseException) -> None:
    """Print an exception and its full traceback to the platform logs."""
    log(f"{label}: {type(error).__name__}: {error}")
    log(traceback.format_exc())


def log_usage(data: dict, provider: str = PROVIDER_GEMINI) -> None:
    """Report token counts when the API supplies usage metadata."""
    label = PROVIDER_LABELS.get(provider, provider.title())
    usage = None
    if isinstance(data, dict):
        usage = data.get("usageMetadata") or data.get("usage")
    if not isinstance(usage, dict):
        return
    prompt = usage.get("promptTokenCount", usage.get("prompt_tokens", "?"))
    output = usage.get("candidatesTokenCount", usage.get("completion_tokens", "?"))
    total = usage.get("totalTokenCount", usage.get("total_tokens", "?"))
    log(
        f"{label} usage: "
        f"prompt_tokens={prompt} output_tokens={output} total_tokens={total}"
    )


def env_flag(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() not in ("0", "false", "no", "off")


def env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    value = os.getenv(name)
    if value is None:
        return default
    try:
        number = int(value.strip())
    except (AttributeError, ValueError):
        return default
    return max(minimum, min(number, maximum))


def error_message_from_body(body: str) -> str:
    """Extract an API error message, falling back to the raw body."""
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return body
    if isinstance(parsed, dict):
        detail = parsed.get("error")
        if isinstance(detail, dict) and detail.get("message"):
            return str(detail["message"])
        if isinstance(parsed.get("detail"), str):
            return parsed["detail"]
        if parsed.get("message"):
            return str(parsed["message"])
    return body


def retry_delay(attempt: int, headers: dict | None = None) -> int:
    """Exponential backoff, raised to the API's Retry-After when present."""
    delay = min(RETRY_BASE_DELAY_SECONDS * (2 ** (attempt - 1)), MAX_RETRY_DELAY_SECONDS)
    headers = headers or {}
    retry_after = headers.get("Retry-After") or headers.get("retry-after")
    if retry_after:
        try:
            delay = max(delay, min(int(retry_after), MAX_RETRY_DELAY_SECONDS))
        except (TypeError, ValueError):
            pass
    return delay


def model_for_attempt(attempt: int) -> str:
    """Use the configured Gemini model on a Gemini attempt, then a lighter one."""
    models = [CONFIG["model"]]
    fallback = CONFIG.get("fallback_model")
    if fallback and fallback not in models:
        models.append(fallback)
    return models[min(attempt - 1, len(models) - 1)]


def normalize_provider(value) -> str:
    """Return a valid provider name, defaulting to Auto."""
    name = str(value or PROVIDER_AUTO).strip().lower()
    return name if name in ALLOWED_PROVIDERS else PROVIDER_AUTO


def provider_key(name: str) -> str:
    """Return the configured key for a provider."""
    return CONFIG.get("keys", {}).get(name, "")


def provider_setting(name: str, field: str) -> str:
    """Return a provider endpoint/model, honouring legacy Gemini config."""
    if name == PROVIDER_GEMINI and field in ("base_url", "model"):
        legacy = CONFIG.get(field)
        if legacy:
            return legacy
    settings = CONFIG.get("provider_settings", {}).get(name, {})
    return settings.get(field) or PROVIDER_DEFAULTS[name][field]


def provider_chain(requested: str) -> tuple:
    """Providers to try: Auto uses the fixed Groq-first order."""
    if requested == PROVIDER_AUTO:
        return PROVIDER_ORDER
    return (requested,)


def configured_providers() -> list:
    """List providers that have a key configured, in Auto order."""
    return [name for name in PROVIDER_ORDER if provider_key(name)]


def friendly_error(error: ApiError, provider: str = PROVIDER_GEMINI) -> ApiError:
    """Turn temporary provider failures into a calm, actionable browser message."""
    if not error.overload:
        return error

    label = PROVIDER_LABELS.get(provider, provider.title())
    if error.status == 504 or "timeout" in error.message.lower():
        message = f"{label} is taking longer than usual. Please try again in a moment."
    else:
        message = f"{label} is busy right now. Please try again in a moment."

    if DEBUG:
        message += f" Details: {error.message}"
    friendly = ApiError(503, message)
    friendly.switch_provider = error.switch_provider
    return friendly


def load_env() -> None:
    """Read simple KEY=VALUE lines from .env without extra dependencies."""
    env_file = ROOT / ".env"
    if not env_file.exists():
        return

    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        # Real environment variables (set by a hosting platform) win over .env.
        if key and key not in os.environ:
            os.environ[key] = value


def configure() -> None:
    """Load AI settings, tolerating leftover OpenAI values from older deploys."""
    global DEBUG, GEMINI_TIMEOUT_SECONDS, MAX_ATTEMPTS

    load_env()

    # Keys: AI_API_KEY still works for Gemini so existing deployments survive.
    keys = {}
    for name in PROVIDER_ORDER:
        value = ""
        for variable in KEY_ENV_VARS[name]:
            value = os.getenv(variable, "").strip()
            if value:
                break
        keys[name] = value
    CONFIG["keys"] = keys
    CONFIG["key"] = keys[PROVIDER_GEMINI]

    raw_provider = (
        os.getenv("AI_PROVIDER") or os.getenv("PROVIDER") or PROVIDER_AUTO
    ).strip().lower()
    provider = normalize_provider(raw_provider)
    if raw_provider not in ALLOWED_PROVIDERS:
        log(f"Ignoring unknown AI_PROVIDER={raw_provider!r}; using {PROVIDER_AUTO}.")
    CONFIG["provider"] = provider

    base_url = os.getenv("AI_BASE_URL", DEFAULT_BASE_URL).strip()
    if "openai" in base_url.lower():
        log("Ignoring old OpenAI AI_BASE_URL; using the Gemini endpoint.")
        base_url = DEFAULT_BASE_URL
    CONFIG["base_url"] = base_url or DEFAULT_BASE_URL

    model = os.getenv("AI_MODEL", DEFAULT_MODEL).strip()
    if model.lower().startswith(("gpt-", "o1", "o3", "o4")):
        log(f"Ignoring old OpenAI AI_MODEL={model!r}; using {DEFAULT_MODEL}.")
        model = DEFAULT_MODEL
    elif model.lower() in LEGACY_MODELS and not env_flag("AI_ALLOW_LEGACY_MODEL", False):
        log(
            f"Switching slow legacy AI_MODEL={model!r} to {DEFAULT_MODEL} "
            "for faster translation. Set AI_ALLOW_LEGACY_MODEL=1 to keep it."
        )
        model = DEFAULT_MODEL
    CONFIG["model"] = model or DEFAULT_MODEL

    fallback = os.getenv("AI_FALLBACK_MODEL", DEFAULT_FALLBACK_MODEL).strip()
    if fallback.lower().startswith(("gpt-", "o1", "o3", "o4")):
        log(f"Ignoring old OpenAI AI_FALLBACK_MODEL={fallback!r}.")
        fallback = DEFAULT_FALLBACK_MODEL
    CONFIG["fallback_model"] = fallback or DEFAULT_FALLBACK_MODEL
    if CONFIG["fallback_model"] == CONFIG["model"]:
        CONFIG["fallback_model"] = ""

    settings = {}
    for name in PROVIDER_ORDER:
        defaults = PROVIDER_DEFAULTS[name]
        selected_base = defaults["base_url"]
        selected_model = defaults["model"]
        if name != PROVIDER_GEMINI:
            selected_base = os.getenv(BASE_URL_ENV_VARS[name], "").strip() or selected_base
            model_env = os.getenv(MODEL_ENV_VARS[name], "").strip()
            if model_env:
                selected_model = model_env
        settings[name] = {"base_url": selected_base, "model": selected_model}
    settings[PROVIDER_GEMINI]["base_url"] = CONFIG["base_url"]
    settings[PROVIDER_GEMINI]["model"] = CONFIG["model"]
    CONFIG["provider_settings"] = settings

    GEMINI_TIMEOUT_SECONDS = env_int(
        "AI_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS, 5, 120
    )
    MAX_ATTEMPTS = env_int("AI_MAX_ATTEMPTS", DEFAULT_MAX_ATTEMPTS, 1, 5)
    DEBUG = env_flag("AI_DEBUG", False)

    log(
        "AI config: "
        f"provider={provider} "
        f"configured={','.join(configured_providers()) or 'none'} "
        f"gemini_model={CONFIG['model']} "
        f"fallback_model={CONFIG['fallback_model'] or 'none'} "
        f"attempts={MAX_ATTEMPTS} "
        f"debug={DEBUG} "
        f"timeout_seconds={GEMINI_TIMEOUT_SECONDS}"
    )


def call_gemini_once(
    body: bytes, model: str, attempt: int, overall_started: float
) -> dict:
    """Make one Gemini request. Temporary failures are marked switchable."""
    attempt_started = time.monotonic()
    endpoint = f"{CONFIG['base_url'].rstrip('/')}/models/{model}:generateContent"
    request = urllib.request.Request(
        endpoint,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "x-goog-api-key": CONFIG["key"],
        },
        method="POST",
    )

    log(
        f"Gemini attempt {attempt}/{MAX_ATTEMPTS}: model={model} "
        f"endpoint={endpoint} payload_bytes={len(body)} "
        f"timeout_seconds={GEMINI_TIMEOUT_SECONDS}"
    )
    if DEBUG:
        log(f"Gemini request payload: {body.decode('utf-8')}")

    raw_response = None
    response_status = None

    try:
        with urllib.request.urlopen(request, timeout=GEMINI_TIMEOUT_SECONDS) as response:
            response_status = getattr(response, "status", None)
            raw_response = response.read().decode("utf-8", errors="replace")
            log(
                f"Gemini response: attempt={attempt} model={model} "
                f"status={response_status} "
                f"response_bytes={len(raw_response.encode('utf-8'))} "
                f"elapsed_seconds={time.monotonic() - attempt_started:.2f}"
            )
            log(f"Gemini response body: {raw_response}")
            data = json.loads(raw_response)
            log_usage(data, PROVIDER_GEMINI)
            return data
    except urllib.error.HTTPError as error:
        raw_response = error.read().decode("utf-8", errors="replace")
        response_status = error.code
        headers = dict(error.headers.items()) if error.headers else {}
        log(
            f"Gemini HTTP error: attempt={attempt} model={model} "
            f"status={response_status} reason={error.reason!r} "
            f"elapsed_seconds={time.monotonic() - attempt_started:.2f} "
            f"headers={headers}"
        )
        log(f"Gemini error body: {raw_response}")
        log_exception("Gemini HTTPError", error)
        detail = error_message_from_body(raw_response)
        temporary = response_status in TEMPORARY_STATUS_CODES
        browser_status = 503 if response_status in (429, 503) else 502
        raise ApiError(
            browser_status,
            f"Gemini HTTP {response_status}: {detail}",
            retryable=response_status in RETRYABLE_STATUS_CODES,
            overload=temporary,
            headers=headers,
            switch_provider=temporary,
        ) from error
    except urllib.error.URLError as error:
        elapsed = time.monotonic() - attempt_started
        log(
            f"Gemini connection error: attempt={attempt} model={model} "
            f"elapsed_seconds={elapsed:.2f} "
            f"timeout_seconds={GEMINI_TIMEOUT_SECONDS}"
        )
        log_exception("Gemini URLError", error)
        raise ApiError(
            504,
            f"Gemini connection error after {elapsed:.2f}s "
            f"(timeout={GEMINI_TIMEOUT_SECONDS}s): {error.reason!r}",
            retryable=True,
            overload=True,
            switch_provider=True,
        ) from error
    except TimeoutError as error:
        elapsed = time.monotonic() - attempt_started
        log(
            f"Gemini timeout: attempt={attempt} model={model} "
            f"elapsed_seconds={elapsed:.2f} "
            f"timeout_seconds={GEMINI_TIMEOUT_SECONDS} endpoint={endpoint}"
        )
        log_exception("Gemini TimeoutError", error)
        raise ApiError(
            504,
            f"Gemini timeout after {elapsed:.2f}s "
            f"(configured timeout={GEMINI_TIMEOUT_SECONDS}s): {error!r}",
            retryable=True,
            overload=True,
            switch_provider=True,
        ) from error
    except json.JSONDecodeError as error:
        log_exception("Gemini JSON decode error", error)
        log(f"Gemini invalid response body: {raw_response}")
        raise ApiError(
            502,
            f"Invalid Gemini JSON after {time.monotonic() - attempt_started:.2f}s: "
            f"{error}. Response: {raw_response}",
        ) from error


def call_chat_once(
    body: bytes, provider: str, attempt: int, overall_started: float
) -> dict:
    """Make one OpenAI-compatible /chat/completions request."""
    attempt_started = time.monotonic()
    label = PROVIDER_LABELS.get(provider, provider.title())
    base_url = provider_setting(provider, "base_url")
    model = provider_setting(provider, "model")
    endpoint = f"{base_url.rstrip('/')}/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Authorization": f"Bearer {provider_key(provider)}",
    }
    if provider == PROVIDER_OPENROUTER:
        headers["HTTP-Referer"] = "https://bol-bindaas-project.onrender.com"
        headers["X-Title"] = "BolBindaas"

    request = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
    log(
        f"{label} attempt {attempt}/{MAX_ATTEMPTS}: provider={provider} "
        f"model={model} endpoint={endpoint} payload_bytes={len(body)} "
        f"timeout_seconds={GEMINI_TIMEOUT_SECONDS}"
    )
    if DEBUG:
        log(f"{label} request payload: {body.decode('utf-8')}")

    raw_response = None
    response_status = None

    try:
        with urllib.request.urlopen(request, timeout=GEMINI_TIMEOUT_SECONDS) as response:
            response_status = getattr(response, "status", None)
            raw_response = response.read().decode("utf-8", errors="replace")
            log(
                f"{label} response: attempt={attempt} status={response_status} "
                f"response_bytes={len(raw_response.encode('utf-8'))} "
                f"elapsed_seconds={time.monotonic() - attempt_started:.2f}"
            )
            log(f"{label} response body: {raw_response}")
            data = json.loads(raw_response)
            log_usage(data, provider)
            return data
    except urllib.error.HTTPError as error:
        raw_response = error.read().decode("utf-8", errors="replace")
        response_status = error.code
        headers_log = dict(error.headers.items()) if error.headers else {}
        log(
            f"{label} HTTP error: attempt={attempt} status={response_status} "
            f"reason={error.reason!r} "
            f"elapsed_seconds={time.monotonic() - attempt_started:.2f} "
            f"headers={headers_log}"
        )
        log(f"{label} error body: {raw_response}")
        log_exception(f"{label} HTTPError", error)
        detail = error_message_from_body(raw_response)
        temporary = response_status in TEMPORARY_STATUS_CODES
        browser_status = 503 if response_status in (429, 503) else 502
        raise ApiError(
            browser_status,
            f"{label} HTTP {response_status}: {detail}",
            retryable=response_status in RETRYABLE_STATUS_CODES,
            overload=temporary,
            headers=headers_log,
            switch_provider=temporary,
        ) from error
    except urllib.error.URLError as error:
        elapsed = time.monotonic() - attempt_started
        log(
            f"{label} connection error: attempt={attempt} "
            f"elapsed_seconds={elapsed:.2f} "
            f"timeout_seconds={GEMINI_TIMEOUT_SECONDS}"
        )
        log_exception(f"{label} URLError", error)
        raise ApiError(
            504,
            f"{label} connection error after {elapsed:.2f}s "
            f"(timeout={GEMINI_TIMEOUT_SECONDS}s): {error.reason!r}",
            retryable=True,
            overload=True,
            switch_provider=True,
        ) from error
    except TimeoutError as error:
        elapsed = time.monotonic() - attempt_started
        log(
            f"{label} timeout: attempt={attempt} elapsed_seconds={elapsed:.2f} "
            f"timeout_seconds={GEMINI_TIMEOUT_SECONDS} endpoint={endpoint}"
        )
        log_exception(f"{label} TimeoutError", error)
        raise ApiError(
            504,
            f"{label} timeout after {elapsed:.2f}s "
            f"(configured timeout={GEMINI_TIMEOUT_SECONDS}s): {error!r}",
            retryable=True,
            overload=True,
            switch_provider=True,
        ) from error
    except json.JSONDecodeError as error:
        log_exception(f"{label} JSON decode error", error)
        log(f"{label} invalid response body: {raw_response}")
        raise ApiError(
            502,
            f"Invalid {label} JSON after {time.monotonic() - attempt_started:.2f}s: "
            f"{error}. Response: {raw_response}",
        ) from error


def extract_content(data: dict, model: str, overall_started: float) -> str:
    """Validate a successful Gemini response and return the English text."""
    full_response = json.dumps(data, ensure_ascii=False)

    if not isinstance(data, dict):
        log(f"Gemini unexpected response shape: {full_response}")
        raise ApiError(502, f"Unexpected Gemini response shape: {full_response}")

    # A blocked prompt can arrive with no candidates at all, so check feedback
    # before indexing into candidates.
    reason = (data.get("promptFeedback") or {}).get("blockReason")
    if reason:
        log(f"Gemini blocked prompt: reason={reason} response={full_response}")
        raise ApiError(
            502, f"Gemini blocked the prompt ({reason}). Full response: {full_response}"
        )

    try:
        candidates = data.get("candidates") or []
        parts = candidates[0].get("content", {}).get("parts") or []
        content = "".join(
            part.get("text", "") for part in parts if isinstance(part, dict)
        )
    except (IndexError, AttributeError, TypeError) as error:
        log_exception("Gemini response parse error", error)
        log(f"Gemini unexpected response shape: {full_response}")
        raise ApiError(502, f"Unexpected Gemini response shape: {full_response}") from error

    if not content.strip():
        log(f"Gemini empty result: {full_response}")
        raise ApiError(502, f"Gemini returned an empty result. Full response: {full_response}")

    log(
        f"Gemini success: model={model} "
        f"elapsed_seconds={time.monotonic() - overall_started:.2f} "
        f"output_chars={len(content.strip())}"
    )
    return content.strip()


def extract_chat_content(data: dict, provider: str, overall_started: float) -> str:
    """Validate an OpenAI-compatible response and return the English text."""
    label = PROVIDER_LABELS.get(provider, provider.title())
    full_response = json.dumps(data, ensure_ascii=False)

    if not isinstance(data, dict):
        log(f"{label} unexpected response shape: {full_response}")
        raise ApiError(502, f"Unexpected {label} response shape: {full_response}")

    try:
        choices = data.get("choices") or []
        content = choices[0].get("message", {}).get("content") or ""
    except (IndexError, AttributeError, TypeError) as error:
        log_exception(f"{label} response parse error", error)
        log(f"{label} unexpected response shape: {full_response}")
        raise ApiError(502, f"Unexpected {label} response shape: {full_response}") from error

    if not content.strip():
        log(f"{label} empty result: {full_response}")
        raise ApiError(502, f"{label} returned an empty result. Full response: {full_response}")

    log(
        f"{label} success: provider={provider} model={provider_setting(provider, 'model')} "
        f"elapsed_seconds={time.monotonic() - overall_started:.2f} "
        f"output_chars={len(content.strip())}"
    )
    return content.strip()


def build_payload(provider: str, text: str, tone: str) -> dict:
    """Build the same translation instruction in each provider's format."""
    # "normal" is the legacy default with no style hint. Every other tone,
    # including the UI default "direct", is stated explicitly so the model
    # knows which tone rules to apply.
    user_content = text if tone == "normal" else f"Tone: {tone}\n\nText: {text}"

    if provider == PROVIDER_GEMINI:
        return {
            "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": user_content}]}],
            "generationConfig": {"maxOutputTokens": MAX_OUTPUT_TOKENS},
        }

    return {
        "model": provider_setting(provider, "model"),
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        "max_tokens": MAX_OUTPUT_TOKENS,
        "temperature": 0.2,
    }


def call_provider(
    provider: str, text: str, tone: str, timings: dict, switch_early: bool = False
) -> str:
    """Call one provider with retries; temporary errors can trigger a switch."""
    overall_started = time.monotonic()
    label = PROVIDER_LABELS.get(provider, provider.title())
    model = model_for_attempt(1) if provider == PROVIDER_GEMINI else provider_setting(
        provider, "model"
    )
    body = json.dumps(
        build_payload(provider, text, tone), ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")

    log(
        f"Provider request: provider={provider} model={model} "
        f"payload_bytes={len(body)} timeout_seconds={GEMINI_TIMEOUT_SECONDS}"
    )

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            if provider == PROVIDER_GEMINI:
                current_model = model_for_attempt(attempt)
                data = call_gemini_once(body, current_model, attempt, overall_started)
                result = extract_content(data, current_model, overall_started)
            else:
                data = call_chat_once(body, provider, attempt, overall_started)
                result = extract_chat_content(data, provider, overall_started)

            timings[f"{provider}_ms"] = round((time.monotonic() - overall_started) * 1000)
            return result
        except ApiError as error:
            log(
                f"{label} attempt failed: attempt={attempt}/{MAX_ATTEMPTS} "
                f"provider={provider} status={error.status} "
                f"retryable={error.retryable} overloaded={error.overload} "
                f"switchable={error.switch_provider} "
                f"elapsed_seconds={time.monotonic() - overall_started:.2f} "
                f"reason={error.message}"
            )

            # In Auto mode with another key available, switch on the first
            # temporary failure instead of spending the whole retry budget here.
            if (
                not error.retryable
                or attempt >= MAX_ATTEMPTS
                or (switch_early and error.switch_provider)
            ):
                timings[f"{provider}_ms"] = round(
                    (time.monotonic() - overall_started) * 1000
                )
                final_error = friendly_error(error, provider)
                log(
                    f"{label} final error: status={final_error.status} "
                    f"attempts={attempt} switch_provider={final_error.switch_provider} "
                    f"message={final_error.message}"
                )
                raise final_error from error

            delay = retry_delay(attempt, error.headers)
            if provider == PROVIDER_GEMINI:
                next_model = model_for_attempt(attempt + 1)
                log(
                    f"Gemini retry scheduled: next_attempt={attempt + 1}/{MAX_ATTEMPTS} "
                    f"model={next_model} fallback={next_model != current_model} "
                    f"delay_seconds={delay} backoff=exponential"
                )
            else:
                log(
                    f"{label} retry scheduled: next_attempt={attempt + 1}/{MAX_ATTEMPTS} "
                    f"provider={provider} delay_seconds={delay} backoff=exponential"
                )
            time.sleep(delay)

    raise ApiError(503, f"{label} is busy right now. Please try again in a moment.")


def call_ai(
    text: str, tone: str, timings: dict | None = None, provider: str | None = None
) -> str:
    """Translate with retries and automatic provider fallback."""
    overall_started = time.monotonic()
    timings = timings if timings is not None else {}

    requested = normalize_provider(
        provider if provider is not None else CONFIG.get("provider", PROVIDER_AUTO)
    )
    chain = provider_chain(requested)
    log(
        f"Provider chain: requested={requested} "
        f"chain={','.join(chain)} configured={','.join(configured_providers()) or 'none'}"
    )

    available = [name for name in chain if provider_key(name)]
    if not available:
        if requested in (PROVIDER_AUTO, PROVIDER_GROQ):
            message = (
                "Groq API key is not configured. Add GROQ_API_KEY to .env and restart "
                "the server (or set it in the hosting platform)."
            )
        else:
            env = PROVIDER_DEFAULTS[requested]["key_env"]
            message = (
                f"{PROVIDER_LABELS[requested]} API key is not configured. "
                f"Add {env} to .env and restart the server."
            )
        log(f"Provider error: {message}")
        raise ApiError(503, message)

    last_error = None
    for index, name in enumerate(available):
        # Switch immediately on temporary errors if a later provider has a key.
        switch_early = any(provider_key(item) for item in available[index + 1 :])
        try:
            result = call_provider(name, text, tone, timings, switch_early=switch_early)
        except ApiError as error:
            last_error = error
            log(
                f"Provider failed: provider={name} status={error.status} "
                f"switch_provider={error.switch_provider} "
                f"elapsed_seconds={time.monotonic() - overall_started:.2f}"
            )
            if error.switch_provider and switch_early:
                next_name = next(
                    (item for item in available[index + 1 :] if provider_key(item)), None
                )
                if next_name:
                    log(
                        f"Provider switch: {PROVIDER_LABELS[name]} failed "
                        f"(status={error.status}) -> trying {PROVIDER_LABELS[next_name]}"
                    )
                    continue
            raise

        timings["provider"] = name
        timings["total_ms"] = round((time.monotonic() - overall_started) * 1000)
        log(
            f"Provider success: provider={name} label={PROVIDER_LABELS[name]} "
            f"total_ms={timings['total_ms']} output_chars={len(result)}"
        )
        return result

    if last_error is None:
        last_error = ApiError(503, "No AI provider is available. Please try again.")
    raise last_error


# ---------------------------------------------------------------------------
# Streaming translation
#
# Streaming cuts perceived latency dramatically: the browser shows the first
# words in a fraction of a second instead of waiting 1-3s for the full answer.
# The non-streaming JSON route stays available for older clients.
# ---------------------------------------------------------------------------

STREAM_CONTENT_TYPE = "text/event-stream; charset=utf-8"
STREAM_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def iter_sse_payloads(response):
    """Yield the ``data:`` payload of every Server-Sent Event in a response."""
    for raw_line in response:
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line or line.startswith(":"):
            continue
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload:
                yield payload


def stream_gemini(text: str, tone: str, model: str):
    """Yield translated text fragments from Gemini's SSE endpoint."""
    body = json.dumps(
        build_payload(PROVIDER_GEMINI, text, tone),
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    endpoint = (
        f"{CONFIG['base_url'].rstrip('/')}/models/{model}:streamGenerateContent?alt=sse"
    )
    request = urllib.request.Request(
        endpoint,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": STREAM_USER_AGENT,
            "x-goog-api-key": CONFIG["key"],
        },
        method="POST",
    )

    label = "Gemini"
    started = time.monotonic()
    log(f"{label} stream request: model={model} endpoint={endpoint}")

    try:
        with urllib.request.urlopen(request, timeout=GEMINI_TIMEOUT_SECONDS) as response:
            log(
                f"{label} stream open: model={model} "
                f"status={getattr(response, 'status', None)}"
            )
            for payload in iter_sse_payloads(response):
                if payload == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload)
                except json.JSONDecodeError:
                    log(f"{label} stream skipped non-JSON chunk: {payload}")
                    continue
                for candidate in chunk.get("candidates") or []:
                    for part in (candidate.get("content") or {}).get("parts") or []:
                        piece = part.get("text")
                        if piece:
                            yield piece
        log(
            f"{label} stream complete: model={model} "
            f"elapsed_seconds={time.monotonic() - started:.2f}"
        )
    except urllib.error.HTTPError as error:
        raw_body = error.read().decode("utf-8", errors="replace")
        status = error.code
        headers = dict(error.headers.items()) if error.headers else {}
        temporary = status in TEMPORARY_STATUS_CODES
        log(
            f"{label} stream HTTP error: status={status} "
            f"elapsed_seconds={time.monotonic() - started:.2f} body={raw_body}"
        )
        raise ApiError(
            503 if status in (429, 503) else 502,
            f"{label} HTTP {status}: {error_message_from_body(raw_body)}",
            retryable=status in RETRYABLE_STATUS_CODES,
            overload=temporary,
            headers=headers,
            switch_provider=temporary,
        ) from error
    except (urllib.error.URLError, TimeoutError) as error:
        elapsed = time.monotonic() - started
        log(
            f"{label} stream connection error: elapsed_seconds={elapsed:.2f} "
            f"error={error!r}"
        )
        raise ApiError(
            504,
            f"{label} connection error after {elapsed:.2f}s: "
            f"{getattr(error, 'reason', error)!r}",
            retryable=True,
            overload=True,
            switch_provider=True,
        ) from error


def stream_chat(provider: str, text: str, tone: str):
    """Yield translated text fragments from an OpenAI-compatible SSE stream."""
    label = PROVIDER_LABELS.get(provider, provider.title())
    payload = build_payload(provider, text, tone)
    payload["stream"] = True
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    endpoint = (
        f"{provider_setting(provider, 'base_url').rstrip('/')}/chat/completions"
    )
    headers = {
        "Content-Type": "application/json",
        "User-Agent": STREAM_USER_AGENT,
        "Authorization": f"Bearer {provider_key(provider)}",
    }
    if provider == PROVIDER_OPENROUTER:
        headers["HTTP-Referer"] = "https://bol-bindaas-project.onrender.com"
        headers["X-Title"] = "BolBindaas"

    request = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
    started = time.monotonic()
    log(
        f"{label} stream request: provider={provider} "
        f"model={provider_setting(provider, 'model')} endpoint={endpoint}"
    )

    try:
        with urllib.request.urlopen(request, timeout=GEMINI_TIMEOUT_SECONDS) as response:
            log(
                f"{label} stream open: provider={provider} "
                f"status={getattr(response, 'status', None)}"
            )
            for raw_payload in iter_sse_payloads(response):
                if raw_payload == "[DONE]":
                    break
                try:
                    chunk = json.loads(raw_payload)
                except json.JSONDecodeError:
                    continue
                for choice in chunk.get("choices") or []:
                    piece = (choice.get("delta") or {}).get("content")
                    if piece:
                        yield piece
        log(
            f"{label} stream complete: provider={provider} "
            f"elapsed_seconds={time.monotonic() - started:.2f}"
        )
    except urllib.error.HTTPError as error:
        raw_body = error.read().decode("utf-8", errors="replace")
        status = error.code
        headers_log = dict(error.headers.items()) if error.headers else {}
        temporary = status in TEMPORARY_STATUS_CODES
        log(
            f"{label} stream HTTP error: status={status} "
            f"elapsed_seconds={time.monotonic() - started:.2f} body={raw_body}"
        )
        raise ApiError(
            503 if status in (429, 503) else 502,
            f"{label} HTTP {status}: {error_message_from_body(raw_body)}",
            retryable=status in RETRYABLE_STATUS_CODES,
            overload=temporary,
            headers=headers_log,
            switch_provider=temporary,
        ) from error
    except (urllib.error.URLError, TimeoutError) as error:
        elapsed = time.monotonic() - started
        log(
            f"{label} stream connection error: elapsed_seconds={elapsed:.2f} "
            f"error={error!r}"
        )
        raise ApiError(
            504,
            f"{label} connection error after {elapsed:.2f}s: "
            f"{getattr(error, 'reason', error)!r}",
            retryable=True,
            overload=True,
            switch_provider=True,
        ) from error


def stream_provider(provider: str, text: str, tone: str):
    """Yield fragments from one provider."""
    if provider == PROVIDER_GEMINI:
        yield from stream_gemini(text, tone, model_for_attempt(1))
    else:
        yield from stream_chat(provider, text, tone)


def stream_ai(text: str, tone: str, timings: dict, provider: str | None = None):
    """Stream a translation, falling back to the next provider on failure."""
    overall_started = time.monotonic()
    requested = normalize_provider(
        provider if provider is not None else CONFIG.get("provider", PROVIDER_AUTO)
    )
    chain = provider_chain(requested)
    available = [name for name in chain if provider_key(name)]
    log(
        f"Stream provider chain: requested={requested} "
        f"chain={','.join(chain)} configured={','.join(available) or 'none'}"
    )

    if not available:
        if requested in (PROVIDER_AUTO, PROVIDER_GROQ):
            message = (
                "Groq API key is not configured. Add GROQ_API_KEY to .env and restart "
                "the server (or set it in the hosting platform)."
            )
        else:
            env = PROVIDER_DEFAULTS[requested]["key_env"]
            message = (
                f"{PROVIDER_LABELS[requested]} API key is not configured. "
                f"Add {env} to .env and restart the server."
            )
        raise ApiError(503, message)

    last_error = None
    for index, name in enumerate(available):
        produced = False
        try:
            for piece in stream_provider(name, text, tone):
                produced = True
                yield piece
        except ApiError as error:
            timings[f"{name}_ms"] = round(
                (time.monotonic() - overall_started) * 1000
            )
            last_error = error
            log(
                f"Stream provider failed: provider={name} status={error.status} "
                f"produced={produced} switch_provider={error.switch_provider}"
            )
            if produced or not error.switch_provider:
                raise

            # If Gemini is the only provider and the fast model is busy, try its
            # lighter fallback model once before giving up.
            fallback = CONFIG.get("fallback_model")
            is_last = index + 1 >= len(available)
            if (
                not produced
                and is_last
                and name == PROVIDER_GEMINI
                and fallback
                and fallback != CONFIG.get("model")
            ):
                log(
                    f"Gemini stream retry: model={fallback} "
                    f"(primary model busy)"
                )
                try:
                    for piece in stream_gemini(text, tone, fallback):
                        produced = True
                        yield piece
                except ApiError as fallback_error:
                    last_error = fallback_error
                    raise
                timings["provider"] = name
                timings["total_ms"] = round(
                    (time.monotonic() - overall_started) * 1000
                )
                timings[f"{name}_ms"] = timings["total_ms"]
                log(
                    f"Stream provider success: provider={name} "
                    f"model={fallback} total_ms={timings['total_ms']}"
                )
                return

            if index + 1 < len(available):
                log(
                    f"Stream provider switch: {PROVIDER_LABELS.get(name, name)} -> "
                    f"{PROVIDER_LABELS.get(available[index + 1], available[index + 1])}"
                )
            continue

        timings["provider"] = name
        timings["total_ms"] = round((time.monotonic() - overall_started) * 1000)
        timings[f"{name}_ms"] = timings.get(
            f"{name}_ms", timings["total_ms"]
        )
        log(
            f"Stream provider success: provider={name} "
            f"total_ms={timings['total_ms']}"
        )
        return

    if last_error is None:
        last_error = ApiError(503, "No AI provider is available. Please try again.")
    raise last_error


class AppHandler(SimpleHTTPRequestHandler):
    """Serve static files, plus /api/health and POST /api/convert."""

    # HTTP/1.1 lets us use chunked transfer encoding for live SSE streaming.
    protocol_version = "HTTP/1.1"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def end_headers(self):
        # The HTML shell must never be served from a stale browser cache:
        # otherwise a deploy can keep showing an old (even blank) page.
        path = self.path.split("?", 1)[0].lower()
        if path == "/" or path.endswith((".html", ".js")):
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
        super().end_headers()

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/health":
            self.send_json(200, {"status": "ok"})
            return
        super().do_GET()

    def do_OPTIONS(self):
        if self.path.split("?", 1)[0] != "/api/convert":
            self.send_json(404, {"error": "Not found."})
            return

        self.send_response(204)
        for name, value in CORS_HEADERS.items():
            self.send_header(name, value)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        self.request_started = time.monotonic()
        if self.path.split("?", 1)[0] != "/api/convert":
            self.send_json(404, {"error": "Not found."})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_json(400, {"error": "Invalid request length."})
            return

        if length <= 0:
            self.send_json(400, {"error": "Empty request."})
            return
        if length > 64_000:
            self.send_json(413, {"error": "Request is too large."})
            return

        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.send_json(400, {"error": "Request must be valid JSON."})
            return

        if not isinstance(payload, dict):
            self.send_json(400, {"error": "Request must be a JSON object."})
            return

        text = payload.get("text")
        tone = payload.get("tone", "normal")
        requested_provider = normalize_provider(payload.get("provider", PROVIDER_AUTO))
        stream = payload.get("stream", False)
        if not isinstance(stream, bool):
            stream = False

        if not isinstance(text, str) or not text.strip():
            self.send_json(400, {"error": "Please enter some Hinglish text."})
            return
        if len(text) > MAX_CHARS:
            self.send_json(400, {"error": f"Please keep your text under {MAX_CHARS} characters."})
            return
        if tone not in ALLOWED_TONES:
            self.send_json(400, {"error": "Unknown tone selection."})
            return

        if "text/event-stream" in (self.headers.get("Accept") or "").lower():
            self.stream_convert(text.strip(), tone, requested_provider)
            return

        timings = {}
        try:
            result = call_ai(text.strip(), tone, timings, provider=requested_provider)
        except ApiError as error:
            log(
                f"/api/convert failed: status={error.status} "
                f"total_ms={self.elapsed_ms()} message={error.message}"
            )
            log_exception("ApiError returned to /api/convert", error)
            self.send_json(error.status, {"error": error.message})
            return
        except Exception as error:  # noqa: BLE001 - debugging live failures
            log_exception("Unexpected /api/convert error", error)
            self.send_json(
                500,
                {"error": str(error) if DEBUG else "Internal server error."},
            )
            return

        provider = timings.get("provider", PROVIDER_GEMINI)
        log(
            f"/api/convert completed: status=200 total_ms={self.elapsed_ms()} "
            f"provider={provider} gemini_ms={timings.get('gemini_ms', '?')} "
            f"output_chars={len(result)}"
        )
        self.send_json(200, {"text": result, "provider": provider})

    def stream_convert(self, text: str, tone: str, requested_provider: str) -> None:
        """Stream translation fragments to the browser as Server-Sent Events."""
        self.send_response(200)
        self.send_header("Content-Type", STREAM_CONTENT_TYPE)
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Transfer-Encoding", "chunked")
        for name, value in CORS_HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        self.close_connection = True

        started = time.monotonic()
        timings: dict = {}
        collected: list[str] = []

        try:
            for piece in stream_ai(text, tone, timings, provider=requested_provider):
                collected.append(piece)
                self.send_stream_event({"delta": piece})

            result = "".join(collected).strip()
            if not result:
                raise ApiError(502, "The conversion came back empty. Please try again.")

            provider = timings.get("provider", "")
            self.send_stream_event(
                {"done": True, "text": result, "provider": provider}
            )
            log(
                f"/api/convert stream completed: status=200 "
                f"total_ms={round((time.monotonic() - started) * 1000)} "
                f"provider={provider} output_chars={len(result)}"
            )
        except ApiError as error:
            log(
                f"/api/convert stream failed: status={error.status} "
                f"total_ms={round((time.monotonic() - started) * 1000)} "
                f"message={error.message}"
            )
            self.send_stream_event({"error": error.message})
        except OSError:
            # The client navigated away or closed the tab mid-stream.
            log("/api/convert stream client disconnected")
        except Exception as error:  # noqa: BLE001 - debugging live failures
            log_exception("Unexpected /api/convert stream error", error)
            self.send_stream_event(
                {"error": str(error) if DEBUG else "Internal server error."}
            )
        finally:
            try:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except OSError:
                # The client may have navigated away mid-stream.
                pass

    def send_stream_event(self, payload: dict) -> None:
        """Write one SSE event using HTTP/1.1 chunked framing."""
        data = f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
        chunk = f"{len(data):X}\r\n".encode("ascii") + data + b"\r\n"
        self.wfile.write(chunk)
        self.wfile.flush()

    def elapsed_ms(self) -> int:
        started = getattr(self, "request_started", None)
        return round((time.monotonic() - started) * 1000) if started else 0

    def send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Server-Timing", f"app;dur={self.elapsed_ms()}")
        self.send_header("X-Response-Time-Ms", str(self.elapsed_ms()))
        for name, value in CORS_HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)


def main() -> None:
    configure()

    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "5500"))

    log(f"Serving {ROOT} at http://{host}:{port}")
    log(f"AI provider selection: {CONFIG['provider']}")
    log(f"Configured providers: {', '.join(configured_providers()) or 'none'}")
    log(f"Gemini model: {CONFIG['model']}")
    ThreadingHTTPServer((host, port), AppHandler).serve_forever()


if __name__ == "__main__":
    main()
