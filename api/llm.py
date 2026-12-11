"""A chain of free LLM providers that respects their quotas.

Providers are tried in LLM_PROVIDER_ORDER. Each one is skipped when it has
no API key, has reached its daily cap, or is cooling down after a rate limit
or an auth/credit error; the state is kept in LLMProviderUsage so it holds
across the separate processes cron starts.
"""

import logging
import os
import time
from datetime import timedelta

import requests
from django.db.models import F
from django.utils import timezone

from .models import LLMProviderUsage

logger = logging.getLogger(__name__)

PROVIDERS = {
    "groq": {
        "kind": "openai",
        "url": "https://api.groq.com/openai/v1/chat/completions",
        "key_env": "GROQ_API_KEY",
        "model_env": "GROQ_MODEL",
        "default_model": "openai/gpt-oss-120b",
        "default_cap": 300,
    },
    "gemini": {
        "kind": "gemini",
        "key_env": "GEMINI_API_KEY",
        "model_env": "GEMINI_MODEL",
        "default_model": "gemini-3.8-flash",
        "default_cap": 150,
    },
    "openrouter": {
        "kind": "openai",
        "url": "https://openrouter.ai/api/v1/chat/completions",
        "key_env": "OPENROUTER_API_KEY",
        "model_env": "OPENROUTER_MODEL",
        "default_model": "meta-llama/llama-3.3-70b-instruct:free",
        "default_cap": 40,
    },
    "nvidia": {
        "kind": "openai",
        "url": "https://integrate.api.nvidia.com/v1/chat/completions",
        "key_env": "NVIDIA_API_KEY",
        "model_env": "NVIDIA_MODEL",
        # NVIDIA's free catalogue changes often (models get retired with HTTP
        # 410); set NVIDIA_MODEL to switch without a code change. Chosen after
        # testing: it wrote a full article that passed every check.
        "default_model": "minimaxai/minimax-m3.1-flash",
        "default_cap": 300,
        # Free endpoints generate slowly; a full article can take over a minute.
        "timeout": 180,
    },
    # Paid; only used when listed in LLM_PROVIDER_ORDER.
    "openai": {
        "kind": "openai",
        "url": "https://api.openai.com/v1/chat/completions",
        "key_env": "OPENAI_API_KEY",
        "model_env": "OPENAI_MODEL",
        "default_model": "gpt-4o-mini",
        "default_cap": 100,
    },
}
# OpenRouter is left out by default: its free models were rate-limited on
# every request when tested. Add it via LLM_PROVIDER_ORDER to try it again.
DEFAULT_ORDER = "groq,gemini,nvidia"
REQUEST_TIMEOUT = 60
# Cooldown after a 429 that gives no Retry-After.
DEFAULT_RATE_LIMIT_COOLDOWN = timedelta(minutes=2)
# When every provider is only briefly cooling down (per-minute limits),
# wait this long at most and try once more instead of giving up.
MAX_COOLDOWN_WAIT = timedelta(seconds=90)


class LLMUnavailable(Exception):
    """Every provider was skipped or failed."""


def provider_order():
    names = os.getenv("LLM_PROVIDER_ORDER", DEFAULT_ORDER).split(",")
    return [n.strip().lower() for n in names if n.strip().lower() in PROVIDERS]


def daily_cap(name):
    raw = os.getenv(f"LLM_DAILY_CAP_{name.upper()}")
    try:
        return int(raw) if raw else PROVIDERS[name]["default_cap"]
    except ValueError:
        return PROVIDERS[name]["default_cap"]


def _usage(name):
    usage, _ = LLMProviderUsage.objects.get_or_create(
        provider=name, date=timezone.localdate()
    )
    return usage


def _end_of_today():
    now = timezone.localtime()
    return now.replace(hour=23, minute=59, second=59, microsecond=0)


def _retry_after(response):
    try:
        seconds = int(float(response.headers.get("Retry-After", "")))
        return timedelta(seconds=max(seconds, 1))
    except ValueError:
        return DEFAULT_RATE_LIMIT_COOLDOWN


def _call(name, api_key, model, messages, max_tokens):
    config = PROVIDERS[name]
    if config["kind"] == "gemini":
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent"
        )
        system = "\n".join(m["content"] for m in messages if m["role"] == "system")
        user = "\n".join(m["content"] for m in messages if m["role"] != "system")
        payload = {
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": max_tokens},
        }
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        response = requests.post(
            url,
            headers={"x-goog-api-key": api_key},
            json=payload,
            timeout=config.get("timeout", REQUEST_TIMEOUT),
        )
        response.raise_for_status()
        return response.json()["candidates"][0]["content"]["parts"][0]["text"]

    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0.2,
        "max_tokens": max_tokens,
    }
    if name == "groq" and "gpt-oss" in model:
        # Reasoning models spend tokens thinking first; keep that short so
        # the answer fits and the per-minute token limit lasts longer.
        payload["reasoning_effort"] = "low"
    response = requests.post(
        config["url"],
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=config.get("timeout", REQUEST_TIMEOUT),
    )
    response.raise_for_status()
    choice = response.json()["choices"][0]
    if choice.get("finish_reason") == "length":
        raise ValueError("answer cut off at max_tokens")
    return choice["message"]["content"]


def complete(messages, max_tokens=6000, wait_for_cooldown=True):
    """Return (text, provider_name) from the first provider that answers.

    Raises LLMUnavailable when every provider is skipped or fails.
    """
    tried = []
    soonest_retry = None
    for name in provider_order():
        config = PROVIDERS[name]
        api_key = os.getenv(config["key_env"])
        if not api_key:
            continue
        usage = _usage(name)
        now = timezone.now()
        if usage.disabled_until and usage.disabled_until > now:
            tried.append(f"{name}: cooling down")
            if soonest_retry is None or usage.disabled_until < soonest_retry:
                soonest_retry = usage.disabled_until
            continue
        if usage.calls >= daily_cap(name):
            tried.append(f"{name}: daily cap reached")
            continue

        model = os.getenv(config["model_env"]) or config["default_model"]
        LLMProviderUsage.objects.filter(pk=usage.pk).update(calls=F("calls") + 1)
        try:
            text = _call(name, api_key, model, messages, max_tokens)
            if not (text or "").strip():
                raise ValueError("empty response")
            return text, name
        except requests.HTTPError as exc:
            code = exc.response.status_code if exc.response is not None else 0
            if code == 429:
                until = now + _retry_after(exc.response)
                if soonest_retry is None or until < soonest_retry:
                    soonest_retry = until
            elif code in (401, 402, 403):
                # Bad key or free credits used up: off for the rest of the day.
                until = _end_of_today()
            else:
                until = None
            _record_failure(usage, f"HTTP {code}", until)
            tried.append(f"{name}: HTTP {code}")
        except Exception as exc:  # timeouts, bad JSON, empty answers
            _record_failure(usage, f"{type(exc).__name__}: {exc}"[:255], None)
            tried.append(f"{name}: {type(exc).__name__}")

    if wait_for_cooldown and soonest_retry is not None:
        wait = (soonest_retry - timezone.now()).total_seconds()
        if 0 < wait <= MAX_COOLDOWN_WAIT.total_seconds():
            logger.info("All LLM providers cooling down; waiting %.0fs", wait)
            time.sleep(wait + 1)
            return complete(messages, max_tokens, wait_for_cooldown=False)
    raise LLMUnavailable("; ".join(tried) or "no LLM provider has an API key")


def _record_failure(usage, error, disabled_until):
    updates = {"failures": F("failures") + 1, "last_error": error[:255]}
    if disabled_until:
        updates["disabled_until"] = disabled_until
    LLMProviderUsage.objects.filter(pk=usage.pk).update(**updates)
    logger.warning("LLM provider %s failed: %s", usage.provider, error)
