"""Rate-limited async LLM client with structured output and repair."""

from __future__ import annotations

import asyncio
import random
import re
import time
from typing import Any, Awaitable, Callable, Literal, TypeVar

import litellm
from pydantic import BaseModel, ConfigDict, ValidationError

from .config import Settings

T = TypeVar("T", bound=BaseModel)
Role = Literal["advocate", "skeptic", "framer", "judge"]

_NEMOTRON_MARKER = "nemotron-3-super"
_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*(.*?)\s*```", re.DOTALL)


class LLMUsage(BaseModel):
    """Token and latency accounting for one completed structured call."""

    model_config = ConfigDict(extra="forbid")

    model: str
    prompt_tokens: int
    completion_tokens: int
    latency_ms: float


class AsyncTokenBucket:
    """Async token bucket that spaces requests at a fixed rate.

    Uses an ``asyncio.Lock`` and a monotonic clock. Callers reserve a slot
    under the lock, then sleep outside the lock, so parallel tasks are served
    in order and no task is starved.
    """

    def __init__(self, rpm: int, burst: int = 1) -> None:
        if rpm <= 0:
            raise ValueError("rpm must be greater than 0")
        if burst <= 0:
            raise ValueError("burst must be greater than 0")
        self.rpm = rpm
        self.burst = burst
        self._interval = 60.0 / rpm
        self._tokens = float(burst)
        self._last = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        """Wait until one request slot is available, then consume it."""
        async with self._lock:
            now = time.monotonic()
            last = self._last
            elapsed = max(0.0, now - last)
            self._tokens = min(float(self.burst), self._tokens + elapsed / self._interval)
            if self._tokens >= 1.0:
                self._tokens -= 1.0
                self._last = now
                wait = 0.0
            else:
                deficit = 1.0 - self._tokens
                base = max(last, now)
                slot = base + deficit * self._interval
                wait = slot - now
                self._tokens = 0.0
                self._last = slot  # reserve this slot; next caller queues after it
        if wait > 0:
            await asyncio.sleep(wait)


def _retryable_exception_types() -> tuple[type[BaseException], ...]:
    names = (
        "RateLimitError",
        "APIConnectionError",
        "Timeout",
        "ServiceUnavailableError",
        "InternalServerError",
    )
    found = []
    for name in names:
        exc_type = getattr(litellm, name, None)
        if isinstance(exc_type, type) and issubclass(exc_type, BaseException):
            found.append(exc_type)
    return tuple(found)


_RETRYABLE_TYPES = _retryable_exception_types()
_RETRYABLE_NAMES = {
    "RateLimitError",
    "APIConnectionError",
    "Timeout",
    "ServiceUnavailableError",
    "InternalServerError",
}


def _is_retryable(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    if status == 429:
        return True
    if isinstance(exc, _RETRYABLE_TYPES):
        return True
    if type(exc).__name__ in _RETRYABLE_NAMES:
        return True
    return status in {500, 502, 503, 504}


def _strip_code_fences(text: str) -> str:
    stripped = text.strip()
    match = _FENCE_RE.search(stripped)
    if match:
        return match.group(1).strip()
    return stripped


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


class HybridLLMClient:
    """Routes roles to LiteLLM models with shared NIM rate limiting and retries."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        token_bucket: AsyncTokenBucket | None = None,
        backoff_base_seconds: float = 0.5,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self.settings = settings or Settings()
        self.token_bucket = token_bucket or AsyncTokenBucket(self.settings.nim_rpm_limit)
        self.backoff_base_seconds = backoff_base_seconds
        self._sleep = sleep or asyncio.sleep

    def model_for_role(self, role: Role) -> str:
        mapping = {
            "advocate": self.settings.advocate_model,
            "skeptic": self.settings.skeptic_model,
            "framer": self.settings.framer_model,
            "judge": self.settings.judge_model,
        }
        try:
            return mapping[role]
        except KeyError:
            raise ValueError(f"Unknown role: {role!r}") from None

    async def complete_structured(
        self,
        role: Role,
        system_prompt: str,
        user_prompt: str,
        response_model: type[T],
        *,
        temperature: float | None = None,
        top_p: float | None = None,
        max_tokens: int | None = None,
    ) -> tuple[T, LLMUsage]:
        """Call the role's model and validate its JSON reply into ``response_model``.

        On a parse or validation error, one repair call is made with the
        validation error fed back to the model. Usage from both calls is summed.
        """
        model = self.model_for_role(role)
        messages: list[dict[str, str]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        raw_content, usage = await self._call(
            model,
            messages,
            temperature=temperature,
            top_p=top_p,
            max_tokens=max_tokens,
        )
        try:
            return self._parse(raw_content, response_model), usage
        except (ValidationError, ValueError) as exc:
            repair_messages = messages + [
                {"role": "assistant", "content": raw_content},
                {
                    "role": "user",
                    "content": (
                        f"Your previous response could not be parsed as valid "
                        f"{response_model.__name__}. Error:\n{exc}\n\n"
                        "Return ONLY a corrected JSON object that matches the "
                        "schema. Do not add prose or markdown fences."
                    ),
                },
            ]
            repaired_content, repair_usage = await self._call(
                model,
                repair_messages,
                temperature=temperature,
                top_p=top_p,
                max_tokens=max_tokens,
            )
            parsed = self._parse(repaired_content, response_model)
            total_usage = LLMUsage(
                model=model,
                prompt_tokens=usage.prompt_tokens + repair_usage.prompt_tokens,
                completion_tokens=(
                    usage.completion_tokens + repair_usage.completion_tokens
                ),
                latency_ms=usage.latency_ms + repair_usage.latency_ms,
            )
            return parsed, total_usage

    @staticmethod
    def _parse(content: str, response_model: type[T]) -> T:
        cleaned = _strip_code_fences(content)
        # Raises pydantic ValidationError for both malformed JSON and schema errors.
        return response_model.model_validate_json(cleaned)

    async def _call(
        self,
        model: str,
        messages: list[dict[str, str]],
        *,
        temperature: float | None = None,
        top_p: float | None = None,
        max_tokens: int | None = None,
    ) -> tuple[str, LLMUsage]:
        kwargs = self._build_kwargs(
            model,
            messages,
            temperature=temperature,
            top_p=top_p,
            max_tokens=max_tokens,
        )
        uses_nim = model.startswith("nvidia_nim/")
        max_attempts = self.settings.max_retries + 1
        for attempt in range(max_attempts):
            if uses_nim:
                await self.token_bucket.acquire()
            started = time.perf_counter()
            try:
                response = await litellm.acompletion(**kwargs)
            except Exception as exc:
                if not _is_retryable(exc) or attempt >= max_attempts - 1:
                    raise
                delay = min(
                    30.0,
                    self.backoff_base_seconds * (2**attempt)
                    + random.uniform(0.0, 0.25 * self.backoff_base_seconds),
                )
                await self._sleep(delay)
                continue
            latency_ms = (time.perf_counter() - started) * 1000.0
            content = self._extract_content(response)
            usage = _field(response, "usage")
            return content, LLMUsage(
                model=model,
                prompt_tokens=int(_field(usage, "prompt_tokens", 0) or 0),
                completion_tokens=int(_field(usage, "completion_tokens", 0) or 0),
                latency_ms=latency_ms,
            )
        raise RuntimeError("Unreachable retry loop exit")  # pragma: no cover

    def _build_kwargs(
        self,
        model: str,
        messages: list[dict[str, str]],
        *,
        temperature: float | None,
        top_p: float | None,
        max_tokens: int | None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "num_retries": 0,
        }
        if model.startswith("nvidia_nim/"):
            api_key = self.settings.nvidia_nim_api_key.get_secret_value()
            if api_key:
                kwargs["api_key"] = api_key
            if self.settings.nvidia_nim_api_base:
                kwargs["api_base"] = self.settings.nvidia_nim_api_base
        elif model.startswith("openrouter/"):
            api_key = self.settings.openrouter_api_key.get_secret_value()
            if api_key:
                kwargs["api_key"] = api_key
            if self.settings.openrouter_api_base:
                kwargs["api_base"] = self.settings.openrouter_api_base

        if _NEMOTRON_MARKER in model.lower():
            resolved_temperature = 1.0 if temperature is None else temperature
            resolved_top_p = 0.95 if top_p is None else top_p
        else:
            resolved_temperature = temperature
            resolved_top_p = top_p

        if resolved_temperature is not None:
            kwargs["temperature"] = resolved_temperature
        if resolved_top_p is not None:
            kwargs["top_p"] = resolved_top_p
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        return kwargs

    @staticmethod
    def _extract_content(response: Any) -> str:
        choices = _field(response, "choices")
        if not choices:
            raise ValueError("Model response has no choices")
        message = _field(choices[0], "message")
        content = _field(message, "content")
        if content is None:
            return ""
        return str(content)
