"""LLM client wrappers.

Supports:
  * google    — Gemini free tier (https://aistudio.google.com/apikey)
  * groq      — free-tier friendly (https://console.groq.com/keys)
  * xai       — Grok models (https://console.x.ai/)
  * anthropic — Claude (paid)
  * openai    — any OpenAI-compatible endpoint via LLM_BASE_URL + LLM_API_KEY

All providers expose `generate(system, user) -> str` so the rest of the
pipeline stays provider-agnostic.
"""
from __future__ import annotations

import time
from typing import Optional

import httpx

from ..config import settings
from ..logging_config import get_logger

logger = get_logger(__name__)

_PLACEHOLDER_FRAGMENTS = ("REPLACE", "your-key-here", "YOUR_KEY", "xxx")


class LLMNotConfigured(Exception):
    """Key missing, invalid or expired, or the model name is wrong. Needs a config fix."""


class LLMQuotaExceeded(Exception):
    """The provider's quota for this key is used up (e.g. Gemini free-tier daily limit)."""


class LLMBusy(Exception):
    """The provider is overloaded or timed out. Retrying later should work."""


def _is_bad_key_response(status: int, text: str) -> bool:
    """Gemini answers 400 (not 401) for an invalid or expired key."""
    if status in (401, 403):
        return True
    lower = text.lower()
    return status == 400 and (
        "api_key_invalid" in lower or "api key not valid" in lower or "api key expired" in lower
    )


def _is_quota_exhausted(status: int, text: str) -> bool:
    """A 429 for a daily limit (or a model with no free quota at all), not a
    short per-minute burst. Gemini names the quota in the error body, e.g.
    GenerateRequestsPerDayPerProjectPerModel-FreeTier, or says "limit: 0"."""
    lower = text.lower().replace(" ", "")
    return status == 429 and ("perday" in lower or "limit:0" in lower)


def _is_placeholder(key: Optional[str]) -> bool:
    if not key or not key.strip():
        return True
    upper = key.upper()
    return any(frag.upper() in upper for frag in _PLACEHOLDER_FRAGMENTS)


class GeminiLLM:
    """Google Gemini via the Generative Language REST API."""

    # Tried in order when the primary model is overloaded (503) or rate-limited.
    # Current models only (gemini-2.0-* shut down June 2026). Flash-Lite
    # models come first: they answer in a few seconds, which is what a short
    # grounded answer from 5 chunks needs.
    _FALLBACKS = (
        "gemini-3.5-flash-lite",
        "gemini-2.5-flash-lite",
        "gemini-flash-lite-latest",
        "gemini-3.8-flash",
    )

    # Attempts per model before moving to the next fallback.
    _ATTEMPTS_PER_MODEL = 2

    def __init__(
        self,
        api_key: Optional[str],
        model: str,
        max_tokens: int,
        timeout_seconds: float = 30.0,
        thinking_budget: int = 0,
        attempt_timeout_seconds: float = 12.0,
    ):
        self._api_key = api_key
        self._model = model
        self._max_tokens = max_tokens
        self._timeout = timeout_seconds
        # One slow request must not eat the whole budget: after this long
        # without a reply, give up on that model and try the next one.
        self._attempt_timeout = attempt_timeout_seconds
        # Flash models "think" before answering by default, which added ~10s per
        # answer. Short grounded answers from 5 chunks don't need it, so the
        # default budget is 0 (off). A negative value leaves the model default.
        self._thinking_budget = thinking_budget

    @property
    def model(self) -> str:
        return self._model

    def _require_key(self) -> str:
        if _is_placeholder(self._api_key):
            raise LLMNotConfigured(
                "GOOGLE_API_KEY / GEMINI_API_KEY is missing or still a placeholder. "
                "Get a free key at https://aistudio.google.com/apikey and set it in backend/.env."
            )
        return self._api_key.strip()  # type: ignore[union-attr]

    def _model_candidates(self) -> list[str]:
        primary = self._model[len("models/") :] if self._model.startswith("models/") else self._model
        seen: set[str] = set()
        ordered: list[str] = []
        for name in (primary, *self._FALLBACKS):
            if name and name not in seen:
                seen.add(name)
                ordered.append(name)
        return ordered

    # Ways to ask for "little or no thinking", fastest first. Gemini 3.x models
    # use thinkingLevel and can't switch thinking fully off; 2.x models use
    # thinkingBudget. A model that rejects one form gets the next. The form
    # that worked is remembered per model, so later questions don't pay for a
    # rejected request first.
    _THINKING_MODES = ("minimal", "low", "budget", "none")
    _thinking_mode_by_model: dict[str, str] = {}

    def _first_thinking_mode(self, model: str) -> str:
        if self._thinking_budget < 0:
            return "none"  # leave the model's own default
        known = self._thinking_mode_by_model.get(model)
        if known:
            return known
        if model.startswith("gemini-2"):
            return "budget"
        # gemini-3.x and the -latest aliases (which now point at 3.x).
        return "minimal"

    @staticmethod
    def _is_gemini3(model: str) -> bool:
        return not model.startswith("gemini-2")

    def _payload(self, system: str, user: str, model: str, thinking_mode: str) -> dict:
        generation_config: dict = {"maxOutputTokens": self._max_tokens}
        # Google advises against temperature changes on Gemini 3.x (it can make
        # answers loop or run long); keep 0 only for 2.x.
        if not self._is_gemini3(model):
            generation_config["temperature"] = 0
        if thinking_mode in ("minimal", "low"):
            generation_config["thinkingConfig"] = {"thinkingLevel": thinking_mode}
        elif thinking_mode == "budget":
            generation_config["thinkingConfig"] = {"thinkingBudget": self._thinking_budget}
        return {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": generation_config,
        }

    def generate(self, system: str, user: str) -> str:
        key = self._require_key()
        # One deadline for the whole answer. Before this, 6 models x 3 attempts
        # with 120s timeouts and back-off sleeps could hold a request for minutes.
        deadline = time.monotonic() + self._timeout
        last_err = "Google Gemini unavailable"
        quota_hit = False
        busy_seen = False
        not_found: list[str] = []
        candidates = self._model_candidates()
        with httpx.Client() as client:
            for model in candidates:
                url = (
                    "https://generativelanguage.googleapis.com/v1beta/models/"
                    f"{model}:generateContent"
                )
                thinking_mode = self._first_thinking_mode(model)
                attempt = 0
                while attempt < self._ATTEMPTS_PER_MODEL:
                    attempt += 1
                    remaining = deadline - time.monotonic()
                    if remaining < 1.0:
                        logger.error("Gemini timed out", extra={"extra": {"last_error": last_err}})
                        if quota_hit and not busy_seen:
                            raise LLMQuotaExceeded(last_err)
                        raise LLMBusy(
                            f"{last_err} Timed out after {self._timeout:.0f}s."
                        )
                    try:
                        resp = client.post(
                            url,
                            headers={
                                "Content-Type": "application/json",
                                "x-goog-api-key": key,
                            },
                            json=self._payload(system, user, model, thinking_mode),
                            timeout=min(remaining, self._attempt_timeout),
                        )
                    except httpx.TimeoutException:
                        busy_seen = True
                        last_err = (
                            f"Google Gemini model {model!r} gave no answer within "
                            f"{min(remaining, self._attempt_timeout):.0f}s"
                        )
                        logger.warning(
                            "Gemini model too slow; trying next model",
                            extra={"extra": {"model": model, "thinking": thinking_mode}},
                        )
                        break  # a slow model will be slow again; move on
                    except httpx.HTTPError as exc:
                        busy_seen = True
                        last_err = f"Google Gemini request failed: {exc}"
                        continue

                    if _is_bad_key_response(resp.status_code, resp.text):
                        logger.error(
                            "Gemini rejected the API key",
                            extra={"extra": {"status": resp.status_code, "body": resp.text[:300]}},
                        )
                        raise LLMNotConfigured(
                            "Google rejected the API key (invalid, restricted, or expired). "
                            "Create a free key at https://aistudio.google.com/apikey and set "
                            "GOOGLE_API_KEY on the server."
                        )
                    if _is_quota_exhausted(resp.status_code, resp.text):
                        # Each model has its own free-tier quota, so try the next one.
                        quota_hit = True
                        last_err = f"Google Gemini error 429 (quota): {resp.text[:300]}"
                        logger.warning(
                            "Gemini quota used up for model",
                            extra={"extra": {"model": model, "body": resp.text[:300]}},
                        )
                        break
                    if resp.status_code == 404:
                        not_found.append(model)
                        last_err = f"Google Gemini model {model!r} not found: {resp.text[:300]}"
                        logger.warning("Gemini model not found", extra={"extra": {"model": model}})
                        break
                    if resp.status_code in (429, 500, 503, 504):
                        busy_seen = True
                        last_err = f"Google Gemini error {resp.status_code}: {resp.text[:300]}"
                        logger.warning(
                            "Gemini overloaded; retrying",
                            extra={"extra": {"model": model, "attempt": attempt}},
                        )
                        pause = min(1.0 * attempt, deadline - time.monotonic() - 1.0)
                        # No wait before moving on to the next model.
                        if pause > 0 and attempt < self._ATTEMPTS_PER_MODEL:
                            time.sleep(pause)
                        continue
                    if (
                        resp.status_code == 400
                        and thinking_mode != "none"
                        and "thinking" in resp.text.lower()
                    ):
                        # This model doesn't take that thinking setting; try the
                        # next form without spending a retry on it.
                        idx = self._THINKING_MODES.index(thinking_mode)
                        thinking_mode = self._THINKING_MODES[idx + 1]
                        logger.info(
                            "Gemini rejected thinking setting; trying next",
                            extra={
                                "extra": {
                                    "model": model,
                                    "next": thinking_mode,
                                    "body": resp.text[:300],
                                }
                            },
                        )
                        attempt -= 1  # a settings mismatch is not a failed attempt
                        continue
                    if resp.status_code >= 400:
                        last_err = f"Google Gemini error {resp.status_code}: {resp.text[:500]}"
                        break  # try next model

                    data = resp.json()
                    try:
                        parts = data["candidates"][0]["content"]["parts"]
                        text = "".join(p.get("text", "") for p in parts).strip()
                        if not text:
                            raise KeyError("empty text")
                        self._model = model
                        self._thinking_mode_by_model[model] = thinking_mode
                        return text
                    except (KeyError, IndexError, TypeError) as exc:
                        last_err = f"Unexpected Google Gemini response: {data}"
                        raise RuntimeError(last_err) from exc

        logger.error("Gemini failed on every model", extra={"extra": {"last_error": last_err}})
        if len(not_found) == len(candidates):
            raise LLMNotConfigured(
                f"None of the Gemini models exist for this key ({', '.join(candidates)}). "
                "Set LLM_MODEL to a current model name."
            )
        if busy_seen:
            raise LLMBusy(last_err)
        if quota_hit:
            raise LLMQuotaExceeded(last_err)
        # Every model gave a non-retryable error: a request/config problem, not load.
        raise RuntimeError(last_err)


class OpenAICompatibleLLM:
    """Groq / xAI / any OpenAI-compatible chat completions API."""

    def __init__(
        self,
        api_key: Optional[str],
        model: str,
        max_tokens: int,
        base_url: str,
        provider_name: str,
        key_hint: str,
        timeout_seconds: float = 30.0,
    ):
        self._api_key = api_key
        self._model = model
        self._max_tokens = max_tokens
        self._base_url = base_url.rstrip("/")
        self._provider_name = provider_name
        self._key_hint = key_hint
        self._timeout = timeout_seconds

    @property
    def model(self) -> str:
        return self._model

    def _require_key(self) -> str:
        if _is_placeholder(self._api_key):
            raise LLMNotConfigured(
                f"{self._provider_name} API key is missing or still a placeholder. "
                f"{self._key_hint}"
            )
        return self._api_key.strip()  # type: ignore[union-attr]

    def generate(self, system: str, user: str) -> str:
        key = self._require_key()
        url = f"{self._base_url}/chat/completions"
        payload = {
            "model": self._model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_tokens": self._max_tokens,
            "temperature": 0,
        }
        try:
            with httpx.Client(timeout=self._timeout) as client:
                resp = client.post(
                    url,
                    headers={
                        "Authorization": f"Bearer {key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
        except httpx.HTTPError as exc:
            raise RuntimeError(f"{self._provider_name} request failed: {exc}") from exc

        if resp.status_code in (401, 403):
            raise LLMNotConfigured(
                f"{self._provider_name} rejected the API key (invalid or expired). "
                f"{self._key_hint}"
            )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"{self._provider_name} error {resp.status_code}: {resp.text[:500]}"
            )

        data = resp.json()
        try:
            return data["choices"][0]["message"]["content"].strip()
        except (KeyError, IndexError, TypeError, AttributeError) as exc:
            raise RuntimeError(f"Unexpected {self._provider_name} response: {data}") from exc


class AnthropicLLM:
    def __init__(self, api_key: Optional[str], model: str, max_tokens: int, effort: str):
        self._api_key = api_key
        self._model = model
        self._max_tokens = max_tokens
        self._effort = effort
        self._client = None

    @property
    def model(self) -> str:
        return self._model

    def _ensure_client(self):
        if _is_placeholder(self._api_key):
            raise LLMNotConfigured(
                "ANTHROPIC_API_KEY is missing or still a placeholder. "
                "Set a real key in backend/.env (starts with sk-ant-) and restart the backend."
            )
        if self._client is None:
            import anthropic

            self._client = anthropic.Anthropic(api_key=self._api_key.strip())
        return self._client

    def generate(self, system: str, user: str) -> str:
        client = self._ensure_client()
        import anthropic

        try:
            message = client.messages.create(
                model=self._model,
                max_tokens=self._max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
                extra_body={"output_config": {"effort": self._effort}},
            )
        except anthropic.AuthenticationError as exc:
            raise LLMNotConfigured(
                "Anthropic rejected ANTHROPIC_API_KEY (invalid or expired). "
                "Update backend/.env with a valid key and restart the backend."
            ) from exc
        return "".join(
            block.text for block in message.content if block.type == "text"
        ).strip()


def build_llm():
    provider = (settings.llm_provider or "google").strip().lower()

    if provider in {"google", "gemini"}:
        return GeminiLLM(
            api_key=settings.google_api_key or settings.gemini_api_key or settings.llm_api_key,
            model=settings.llm_model or "gemini-3.5-flash-lite",
            max_tokens=settings.llm_max_tokens,
            timeout_seconds=settings.llm_timeout_seconds,
            thinking_budget=settings.llm_thinking_budget,
            attempt_timeout_seconds=settings.llm_attempt_timeout_seconds,
        )

    if provider == "anthropic":
        return AnthropicLLM(
            api_key=settings.anthropic_api_key,
            model=settings.llm_model,
            max_tokens=settings.llm_max_tokens,
            effort=settings.llm_effort,
        )

    if provider == "xai":
        return OpenAICompatibleLLM(
            api_key=settings.xai_api_key or settings.llm_api_key,
            model=settings.llm_model or "grok-2-latest",
            max_tokens=settings.llm_max_tokens,
            base_url=settings.llm_base_url or "https://api.x.ai/v1",
            provider_name="xAI (Grok)",
            timeout_seconds=settings.llm_timeout_seconds,
            key_hint="Get a key at https://console.x.ai/ and set XAI_API_KEY in backend/.env.",
        )

    if provider in {"openai", "custom", "explabs"}:
        return OpenAICompatibleLLM(
            api_key=settings.llm_api_key,
            model=settings.llm_model or "gemini-flash-latest",
            max_tokens=settings.llm_max_tokens,
            base_url=settings.llm_base_url or "https://api.openai.com/v1",
            provider_name="OpenAI-compatible endpoint",
            timeout_seconds=settings.llm_timeout_seconds,
            key_hint="Set LLM_API_KEY and LLM_BASE_URL in backend/.env.",
        )

    if provider == "groq":
        return OpenAICompatibleLLM(
            api_key=settings.groq_api_key or settings.llm_api_key,
            model=settings.llm_model or "llama-3.3-70b-versatile",
            max_tokens=settings.llm_max_tokens,
            base_url=settings.llm_base_url or "https://api.groq.com/openai/v1",
            provider_name="Groq",
            timeout_seconds=settings.llm_timeout_seconds,
            key_hint="Get a free key at https://console.groq.com/keys and set GROQ_API_KEY in backend/.env.",
        )

    raise LLMNotConfigured(
        f"Unknown LLM_PROVIDER={provider!r}. "
        "Use google, groq, xai, anthropic, or openai (any OpenAI-compatible base URL)."
    )


llm = build_llm()
