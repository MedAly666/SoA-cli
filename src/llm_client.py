"""
Unified LLM API client for SurGen.

Transport is HTTP only. There are no CLI subprocesses.

Supported wire formats
----------------------
``openai``
    ``POST {base}/chat/completions``. Works with OpenAI, OpenRouter,
    NVIDIA NIM, Groq, DeepSeek, Together, Mistral, Ollama, LM Studio,
    vLLM, and any other OpenAI-compatible server.

``anthropic``
    ``POST {base}/messages`` (Claude Messages API).

``gemini``
    ``POST {base}/models/{model}:generateContent`` (Google Gemini API).

Configuration is environment-driven. See ``.env.example`` for the full list.
"""

from __future__ import annotations

import json
import os
import sys
import time
import weakref
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlparse

import requests

try:
    from .logging_config import NODE_CTX, capture_prompt, get_logger, kv, safe_base
except ImportError:  # imported as a top-level module (src/ on sys.path)
    import sys as _sys
    import os as _os

    _src_dir = _os.path.dirname(_os.path.abspath(__file__))
    if _src_dir not in _sys.path:
        _sys.path.insert(0, _src_dir)
    from logging_config import NODE_CTX, capture_prompt, get_logger, kv, safe_base

try:
    from dotenv import load_dotenv

    # Keep standalone entry points (theme builder, paper fetcher, scripts)
    # working without requiring callers to load .env first.
    load_dotenv()
except Exception:
    pass

FAILURE_PREFIX = "__LLM_FAILURE__:"

# Optional per-call sink (the pipeline installs one to persist ``llm_calls``).
# Kept module-level so short-lived clients share it.
_CALL_SINK: Any = None


def set_call_sink(sink) -> None:
    """Install (or clear) a callback that receives one dict per LLM call."""
    global _CALL_SINK
    _CALL_SINK = sink


def _emit_call(
    config: Any,
    role: str,
    prompt_chars: int,
    response_chars: int,
    started: float,
    attempt: int,
    outcome: str,
    error: str | None = None,
) -> None:
    sink = _CALL_SINK
    if sink is None:
        return
    try:
        sink(
            {
                "node": NODE_CTX.get(),
                "purpose": role,
                "api_style": config.style,
                "model": config.model,
                "prompt_chars": prompt_chars,
                "response_chars": response_chars,
                "latency_ms": int((time.time() - started) * 1000),
                "http_attempt": attempt,
                "outcome": outcome,
                "error_message": (error or "")[:1000] or None,
            }
        )
    except Exception:  # never let telemetry break a run
        return

_DEFAULT_BASES = {
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
}

_STYLE_ALIASES = {
    "openai-compatible": "openai",
    "openai_compatible": "openai",
    "compatible": "openai",
    "claude": "anthropic",
    "google": "gemini",
}

_RETRYABLE_STATUS = {408, 409, 425, 429}


class LLMConfigError(RuntimeError):
    """Raised when the API configuration is invalid or incomplete."""


class _RetryableError(RuntimeError):
    def __init__(self, message: str, retry_after: Optional[str] = None):
        super().__init__(message)
        self.retry_after = retry_after


class _FatalError(RuntimeError):
    """Non-retryable request or response error."""


@dataclass(frozen=True)
class LLMConfig:
    style: str
    base_url: str
    api_key: str
    model: str
    timeout: int
    temperature: Optional[float]
    max_tokens: Optional[int]
    max_tokens_field: str
    auth_mode: str
    allow_no_key: bool
    extra_headers: dict[str, str]
    disable_thinking: bool = False


def _clean(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    value = value.strip()
    return value or None


def _normalise_style(raw: str) -> str:
    style = (raw or "").strip().lower()
    style = _STYLE_ALIASES.get(style, style)
    if style not in _DEFAULT_BASES:
        raise LLMConfigError(
            f"Unsupported LLM_API_STYLE={raw!r}. "
            f"Use one of: {', '.join(sorted(_DEFAULT_BASES))}."
        )
    return style


def _main_style() -> str:
    return _normalise_style(_clean(os.getenv("LLM_API_STYLE")) or "openai")


def _optional_float(raw: Optional[str], name: str) -> Optional[float]:
    text = _clean(raw)
    if text is None or text.lower() in {"none", "null", "off"}:
        return None
    try:
        return float(text)
    except ValueError as exc:
        raise LLMConfigError(f"{name} must be a number, got {raw!r}.") from exc


def _optional_int(raw: Optional[str], name: str) -> Optional[int]:
    text = _clean(raw)
    if text is None or text.lower() in {"none", "null", "off", "0"}:
        return None
    try:
        value = int(float(text))
    except ValueError as exc:
        raise LLMConfigError(f"{name} must be an integer, got {raw!r}.") from exc
    return value if value > 0 else None


def _is_local(base_url: str) -> bool:
    host = (urlparse(base_url).hostname or "").lower()
    return host in {"localhost", "127.0.0.1", "::1", "0.0.0.0"} or host.endswith(".local")


def _default_api_key(style: str) -> str:
    names = {
        "openai": ("OPENAI_API_KEY",),
        "anthropic": ("ANTHROPIC_API_KEY",),
        "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    }.get(style, ())
    for name in names:
        value = _clean(os.getenv(name))
        if value:
            return value
    return ""


def _role_env(role: str, name: str) -> Optional[str]:
    """Read a reviewer-specific value first, then the main value."""
    if role == "reviewer":
        value = _clean(os.getenv(f"REVIEWER_{name}"))
        if value is not None:
            return value
    return _clean(os.getenv(name))


def _role_env_for_style(role: str, name: str, same_style: bool) -> Optional[str]:
    """Like :func:`_role_env`, but never inherit main values across API styles."""
    if role == "reviewer":
        value = _clean(os.getenv(f"REVIEWER_{name}"))
        if value is not None:
            return value
        if not same_style:
            return None
    return _clean(os.getenv(name))


def _parse_extra_headers(raw: Optional[str], role: str) -> dict[str, str]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LLMConfigError(
            f"LLM_API_EXTRA_HEADERS ({role}) must be a JSON object, got {raw!r}."
        ) from exc
    if not isinstance(parsed, dict):
        raise LLMConfigError(
            f"LLM_API_EXTRA_HEADERS ({role}) must be a JSON object."
        )
    return {str(key): str(value) for key, value in parsed.items()}


def _default_auth_mode(style: str) -> str:
    return {
        "openai": "bearer",
        "anthropic": "x-api-key",
        "gemini": "x-goog-api-key",
    }[style]


def resolve_config(role: str = "default", style_override: Optional[str] = None) -> LLMConfig:
    """Resolve an :class:`LLMConfig` from environment variables.

    The reviewer role uses ``REVIEWER_LLM_*`` values when present. Values that
    describe the wire format (style, base URL, key, model) are inherited from
    the main configuration only when the reviewer uses the same style.
    """
    main_style = _main_style()

    if role == "reviewer":
        reviewer_style = _clean(os.getenv("REVIEWER_LLM_API_STYLE"))
        style = _normalise_style(style_override or reviewer_style or main_style)
        same_style = style == main_style

        base_raw = _clean(os.getenv("REVIEWER_LLM_API_BASE"))
        if base_raw is None and same_style:
            base_raw = _clean(os.getenv("LLM_API_BASE"))

        key = _clean(os.getenv("REVIEWER_LLM_API_KEY"))
        if key is None and same_style:
            key = _clean(os.getenv("LLM_API_KEY"))

        model = _clean(os.getenv("REVIEWER_LLM_MODEL"))
        if model is None and same_style:
            model = _clean(os.getenv("LLM_MODEL"))
    else:
        style = _normalise_style(style_override or main_style)
        same_style = True
        base_raw = _clean(os.getenv("LLM_API_BASE"))
        key = _clean(os.getenv("LLM_API_KEY"))
        model = _clean(os.getenv("LLM_MODEL"))

    base_url = (base_raw or _DEFAULT_BASES[style]).rstrip("/")
    api_key = key or _default_api_key(style)
    model = model or ""

    timeout_raw = _role_env(role, "LLM_TIMEOUT") or "120"
    try:
        timeout = int(float(timeout_raw))
    except ValueError as exc:
        raise LLMConfigError(f"LLM_TIMEOUT must be a number, got {timeout_raw!r}.") from exc
    if timeout <= 0:
        timeout = 120

    temperature_raw = _role_env(role, "LLM_TEMPERATURE")
    temperature = (
        _optional_float(temperature_raw, "LLM_TEMPERATURE")
        if temperature_raw is not None
        else 0.3
    )

    max_tokens_raw = _role_env(role, "LLM_MAX_TOKENS")
    max_tokens = _optional_int(max_tokens_raw, "LLM_MAX_TOKENS")
    if max_tokens_raw is None:
        max_tokens = 8192

    max_tokens_field = (
        _role_env_for_style(role, "LLM_MAX_TOKENS_FIELD", same_style) or "max_tokens"
    ).strip().lower()
    if max_tokens_field not in {"max_tokens", "max_completion_tokens", "none"}:
        raise LLMConfigError(
            "LLM_MAX_TOKENS_FIELD must be max_tokens, max_completion_tokens, or none."
        )

    auth_mode = (
        _role_env_for_style(role, "LLM_API_AUTH", same_style)
        or _default_auth_mode(style)
    ).strip().lower()
    if auth_mode not in {
        "bearer",
        "x-api-key",
        "api-key",
        "x-goog-api-key",
        "query",
        "none",
    }:
        raise LLMConfigError(
            "LLM_API_AUTH must be bearer, x-api-key, api-key, "
            "x-goog-api-key, query, or none."
        )

    allow_no_key_raw = (
        _role_env_for_style(role, "LLM_API_ALLOW_NO_KEY", same_style) or "false"
    )
    allow_no_key = allow_no_key_raw.strip().lower() in {"1", "true", "yes", "on"}
    allow_no_key = allow_no_key or _is_local(base_url)

    extra_headers = _parse_extra_headers(
        _role_env_for_style(role, "LLM_API_EXTRA_HEADERS", same_style), role
    )
    referer = _role_env_for_style(role, "LLM_API_REFERER", same_style)
    title = _role_env_for_style(role, "LLM_API_TITLE", same_style)
    if referer:
        extra_headers.setdefault("HTTP-Referer", referer)
    if title:
        extra_headers.setdefault("X-Title", title)

    disable_thinking_raw = (
        _role_env_for_style(role, "LLM_DISABLE_THINKING", same_style) or "false"
    )
    disable_thinking = disable_thinking_raw.strip().lower() in {"1", "true", "yes", "on"}

    return LLMConfig(
        style=style,
        base_url=base_url,
        api_key=api_key,
        model=model,
        timeout=timeout,
        temperature=temperature,
        max_tokens=max_tokens,
        max_tokens_field=max_tokens_field,
        auth_mode=auth_mode,
        allow_no_key=allow_no_key,
        extra_headers=extra_headers,
        disable_thinking=disable_thinking,
    )


class LLMClient:
    """Unified synchronous HTTP client for LLM chat completion APIs.

    ``call(system, user)`` returns the model's text. Runtime failures are
    returned as ``__LLM_FAILURE__: ...`` strings, matching the previous CLI
    client contract so node-level fallbacks keep working.
    """

    def __init__(
        self,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        timeout: Optional[int] = None,
        role: str = "default",
    ):
        self.role = role
        self.config = resolve_config(role=role, style_override=provider)
        if model:
            self.config = replace(self.config, model=model.strip())
        if timeout:
            self.config = replace(self.config, timeout=int(timeout))

        # Backward-compatible attributes.
        self.provider = self.config.style
        self.model = self.config.model
        self.timeout = self.config.timeout
        self.max_retries = 3
        self.retry_delays = [2, 4, 8]

        # Per-instance call statistics (see also module-level get_llm_stats).
        self.stats: dict[str, Any] = {
            "calls": 0,
            "attempts": 0,
            "retries": 0,
            "failures": 0,
            "prompt_chars": 0,
            "response_chars": 0,
            "total_seconds": 0.0,
        }
        _CLIENTS.add(self)

    def call(self, system: str, user: str) -> str:
        """Call the configured chat API.

        Args:
            system: System/instruction text.
            user: User payload (usually serialized JSON or Markdown input).

        Returns:
            The model's text response, or a ``__LLM_FAILURE__: ...`` string.
        """
        log = get_logger("llm")
        started = time.time()
        self.stats["calls"] += 1
        _record_stats(self.config, "calls", 1)
        prompt_chars = len(system or "") + len(user or "")
        self.stats["prompt_chars"] += prompt_chars
        _record_stats(self.config, "prompt_chars", prompt_chars)

        if not self.config.model:
            message = (
                f"{FAILURE_PREFIX} No model configured. Set LLM_MODEL"
                + (
                    " (and REVIEWER_LLM_MODEL when the reviewer uses a different API style)"
                    if self.role == "reviewer"
                    else ""
                )
                + "."
            )
            self.stats["failures"] += 1
            _record_stats(self.config, "failures", 1)
            log.error(kv("llm.config_error", role=self.role, reason="model_missing"))
            return message

        if not self.config.api_key and not self.config.allow_no_key:
            message = (
                f"{FAILURE_PREFIX} LLM_API_KEY is not set for style="
                f"{self.config.style}. Set it in .env, or set "
                "LLM_API_ALLOW_NO_KEY=true for a keyless local server."
            )
            self.stats["failures"] += 1
            _record_stats(self.config, "failures", 1)
            log.error(kv("llm.config_error", role=self.role, reason="api_key_missing"))
            return message

        label = f"{self.config.style}:{self.config.model}"
        log.debug(
            kv(
                "llm.request",
                role=self.role,
                model=self.config.model,
                style=self.config.style,
                base=safe_base(self.config.base_url),
                system_chars=len(system or ""),
                user_chars=len(user or ""),
                max_tokens=self.config.max_tokens,
                temperature=self.config.temperature,
                timeout=self.config.timeout,
            )
        )

        last_error = "unknown error"
        for attempt in range(self.max_retries):
            self.stats["attempts"] += 1
            _record_stats(self.config, "attempts", 1)
            try:
                raw = self._call_api(system, user)
                cleaned = self._clean_output(raw)
                elapsed = time.time() - started
                self.stats["response_chars"] += len(cleaned)
                _record_stats(self.config, "response_chars", len(cleaned))
                self.stats["total_seconds"] += elapsed
                _record_stats(self.config, "total_seconds", elapsed)
                log.info(
                    kv(
                        "llm.response",
                        role=self.role,
                        model=self.config.model,
                        http_attempt=attempt + 1,
                        http_max_attempts=self.max_retries,
                        seconds=elapsed,
                        response_chars=len(cleaned),
                    )
                )
                _emit_call(
                    self.config,
                    self.role,
                    prompt_chars,
                    len(cleaned),
                    started,
                    attempt + 1,
                    "success",
                )
                return cleaned
            except _RetryableError as exc:
                last_error = str(exc)
                if attempt < self.max_retries - 1:
                    delay = self.retry_delays[attempt]
                    if exc.retry_after:
                        try:
                            delay = max(delay, min(float(exc.retry_after), 60.0))
                        except ValueError:
                            pass
                    self.stats["retries"] += 1
                    _record_stats(self.config, "retries", 1)
                    log.warning(
                        kv(
                            "llm.retry",
                            role=self.role,
                            model=self.config.model,
                            http_attempt=attempt + 1,
                            http_max_attempts=self.max_retries,
                            delay_seconds=delay,
                            error=last_error.replace("\n", " | "),
                        )
                    )
                    time.sleep(delay)
            except _FatalError as exc:
                elapsed = time.time() - started
                self.stats["failures"] += 1
                _record_stats(self.config, "failures", 1)
                self.stats["total_seconds"] += elapsed
                _record_stats(self.config, "total_seconds", elapsed)
                log.error(
                    kv(
                        "llm.failed",
                        role=self.role,
                        model=self.config.model,
                        http_attempt=attempt + 1,
                        seconds=elapsed,
                        error=str(exc).replace("\n", " | "),
                    )
                )
                _emit_call(
                    self.config,
                    self.role,
                    prompt_chars,
                    0,
                    started,
                    attempt + 1,
                    "failure",
                    str(exc),
                )
                return f"{FAILURE_PREFIX} {exc}"
            except Exception as exc:  # keep the string-failure contract
                elapsed = time.time() - started
                self.stats["failures"] += 1
                _record_stats(self.config, "failures", 1)
                self.stats["total_seconds"] += elapsed
                _record_stats(self.config, "total_seconds", elapsed)
                log.exception(
                    kv(
                        "llm.error",
                        role=self.role,
                        model=self.config.model,
                        http_attempt=attempt + 1,
                        seconds=elapsed,
                    )
                )
                _emit_call(
                    self.config,
                    self.role,
                    prompt_chars,
                    0,
                    started,
                    attempt + 1,
                    "failure",
                    str(exc),
                )
                return f"{FAILURE_PREFIX} unexpected error: {exc}"

        elapsed = time.time() - started
        self.stats["failures"] += 1
        _record_stats(self.config, "failures", 1)
        self.stats["total_seconds"] += elapsed
        _record_stats(self.config, "total_seconds", elapsed)
        log.error(
            kv(
                "llm.exhausted",
                role=self.role,
                model=self.config.model,
                http_attempts=self.max_retries,
                seconds=elapsed,
                error=last_error.replace("\n", " | "),
            )
        )
        _emit_call(
            self.config,
            self.role,
            prompt_chars,
            0,
            started,
            self.max_retries,
            "retry_exhausted",
            last_error,
        )
        return (
            f"{FAILURE_PREFIX} LLM API call failed after {self.max_retries} attempts\n"
            f"Style: {self.config.style}\n"
            f"Model: {self.config.model}\n"
            f"Error: {last_error}"
        )

    # ------------------------------------------------------------------
    # HTTP transport
    # ------------------------------------------------------------------

    def preflight(
        self,
        timeout: Optional[int] = None,
        attempts: int = 3,
    ) -> tuple[bool, str]:
        """Probe the API with a minimal request to validate the configuration.

        Sends a tiny "reply with OK" prompt using a short timeout so a dead
        endpoint, a wrong model id or an exhausted quota is detected in
        seconds instead of after hours of pipeline retries.

        Transient timeouts (cold provider starts) are retried up to
        ``attempts`` times before the probe is declared failed, because a
        single slow response should not abort a whole run.

        Returns:
            ``(ok, detail)`` where ``detail`` explains a failure.
        """
        log = get_logger("llm")
        started = time.time()
        probe_timeout = timeout or min(self.config.timeout, 30)
        last_detail = "preflight did not run"

        for attempt in range(1, max(1, attempts) + 1):
            try:
                raw = self._call_api_with_timeout(
                    "You are a connectivity probe. Reply with exactly: OK",
                    "ping",
                    probe_timeout,
                )
            except _RetryableError as exc:
                last_detail = str(exc)
                log.warning(
                    kv(
                        "llm.preflight_retry",
                        style=self.config.style,
                        model=self.config.model,
                        base=safe_base(self.config.base_url),
                        attempt=attempt,
                        max_attempts=attempts,
                        seconds=round(time.time() - started, 2),
                        error=last_detail.replace("\n", " | "),
                    )
                )
                time.sleep(min(2 ** attempt, 8))
                continue
            except _FatalError as exc:
                # A 4xx/auth error will not fix itself; do not retry.
                last_detail = str(exc)
                break
            except Exception as exc:
                last_detail = f"unexpected error: {exc}"
                log.exception(
                    kv(
                        "llm.preflight_failed",
                        style=self.config.style,
                        model=self.config.model,
                        seconds=round(time.time() - started, 2),
                    )
                )
                break

            elapsed = round(time.time() - started, 2)
            log.info(
                kv(
                    "llm.preflight_ok",
                    style=self.config.style,
                    model=self.config.model,
                    base=safe_base(self.config.base_url),
                    seconds=elapsed,
                    attempts=attempt,
                    response_chars=len(raw),
                )
            )
            return True, f"provider reachable in {elapsed}s"

        log.error(
            kv(
                "llm.preflight_failed",
                style=self.config.style,
                model=self.config.model,
                base=safe_base(self.config.base_url),
                seconds=round(time.time() - started, 2),
                attempts=attempts,
                error=last_detail.replace("\n", " | "),
            )
        )
        return False, last_detail

    def _call_api_with_timeout(
        self, system: str, user: str, timeout: int
    ) -> str:
        """Like :meth:`_call_api` but with an explicit timeout override."""
        original = self.config.timeout
        self.config = replace(self.config, timeout=int(timeout))
        try:
            return self._call_api(system, user)
        finally:
            self.config = replace(self.config, timeout=original)

    def _call_api(self, system: str, user: str) -> str:
        payload = self._build_payload(system, user)
        endpoint = self._endpoint()
        log = get_logger("llm")
        log.debug(
            kv(
                "llm.http",
                method="POST",
                endpoint=safe_base(endpoint),
                payload_keys=sorted(payload.keys()),
                bytes=len(json.dumps(payload, ensure_ascii=False)),
            )
        )
        capture_prompt("system", f"{self.config.style}_{self.config.model}", system or "")
        capture_prompt("user", f"{self.config.style}_{self.config.model}", user or "")
        try:
            response = requests.post(
                endpoint,
                headers=self._headers(),
                params=self._params(),
                json=payload,
                timeout=self.config.timeout,
            )
        except requests.exceptions.Timeout as exc:
            raise _RetryableError(
                f"request timed out after {self.config.timeout}s"
            ) from exc
        except requests.exceptions.ConnectionError as exc:
            raise _RetryableError(f"connection error: {exc}") from exc
        except requests.exceptions.RequestException as exc:
            raise _FatalError(f"request error: {exc}") from exc

        if response.status_code >= 400:
            body = (response.text or "").strip()[:1000]
            message = (
                f"HTTP {response.status_code} from {self.config.style} API: "
                f"{body or response.reason}"
            )
            hint = self._quota_hint(response, body)
            if hint:
                message = f"{message}\n{hint}"
            retryable = (
                response.status_code in _RETRYABLE_STATUS
                or 500 <= response.status_code < 600
            )
            if retryable:
                raise _RetryableError(
                    message, retry_after=response.headers.get("Retry-After")
                )
            raise _FatalError(message)

        try:
            data = response.json()
        except ValueError as exc:
            raise _FatalError(
                f"non-JSON response from {self.config.style} API: "
                f"{(response.text or '')[:500]!r}"
            ) from exc

        text = self._extract_text(data)
        capture_prompt("response", f"{self.config.style}_{self.config.model}", text)
        return text

    def _quota_hint(self, response: Any, body: str) -> Optional[str]:
        """Turn provider quota errors into an actionable hint."""
        if response.status_code != 429:
            return None

        limit = response.headers.get("X-RateLimit-Limit")
        remaining = response.headers.get("X-RateLimit-Remaining")
        reset = response.headers.get("X-RateLimit-Reset")

        daily = "free-models-per-day" in body or "daily_limit" in body
        per_minute = "requests per minute" in body or "rate limit" in body.lower()

        if daily:
            reset_note = ""
            if reset:
                try:
                    reset_at = datetime.fromtimestamp(int(reset) / 1000, tz=timezone.utc)
                    reset_note = (
                        f" Quota resets at {reset_at.strftime('%Y-%m-%d %H:%M UTC')}."
                    )
                except (TypeError, ValueError, OSError):
                    reset_note = ""
            return (
                "Provider daily free-tier limit reached"
                + (f" ({limit} requests/day, remaining {remaining})" if limit else "")
                + "."
                + reset_note
                + " Options: wait for the reset, add credits to raise the cap, switch"
                " to another provider (Groq / Google AI Studio / local Ollama), or"
                " reduce the number of papers."
            )

        if per_minute and limit and remaining == "0":
            return (
                f"Provider per-minute rate limit reached ({limit} requests/minute)."
                " Lower MAX_WORKERS, add credits, or switch provider."
            )

        return None

    def _endpoint(self) -> str:
        base = self.config.base_url.rstrip("/")
        style = self.config.style

        if style == "openai":
            return base if base.endswith("/chat/completions") else f"{base}/chat/completions"

        if style == "anthropic":
            return base if base.endswith("/messages") else f"{base}/messages"

        if style == "gemini":
            model = self.config.model
            if model.startswith("models/"):
                model = model[len("models/"):]
            if base.endswith("/models"):
                return f"{base}/{model}:generateContent"
            return f"{base}/models/{model}:generateContent"

        raise _FatalError(f"unsupported API style: {style}")

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        headers.update(self.config.extra_headers)

        if self.config.style == "anthropic":
            headers.setdefault("anthropic-version", "2023-06-01")

        auth = self.config.auth_mode
        key = self.config.api_key
        if auth == "none" or not key:
            return headers

        if auth == "bearer":
            headers["Authorization"] = f"Bearer {key}"
        elif auth == "x-api-key":
            headers["x-api-key"] = key
        elif auth == "api-key":
            headers["api-key"] = key
        elif auth == "x-goog-api-key":
            headers["x-goog-api-key"] = key
        elif auth == "query":
            pass
        else:
            raise _FatalError(f"unsupported LLM_API_AUTH: {auth}")

        return headers

    def _params(self) -> dict[str, str]:
        if self.config.auth_mode == "query" and self.config.api_key:
            return {"key": self.config.api_key}
        return {}

    def _build_payload(self, system: str, user: str) -> dict[str, Any]:
        style = self.config.style

        if style == "openai":
            messages: list[dict[str, str]] = []
            if system.strip():
                messages.append({"role": "system", "content": system})
            messages.append({"role": "user", "content": user})

            payload: dict[str, Any] = {
                "model": self.config.model,
                "messages": messages,
            }
            if self.config.temperature is not None:
                payload["temperature"] = self.config.temperature
            if (
                self.config.max_tokens is not None
                and self.config.max_tokens_field != "none"
            ):
                payload[self.config.max_tokens_field] = self.config.max_tokens
            # Reasoning models (DeepSeek-R1 style, Qwen3 thinking mode, ...) can
            # spend the whole completion budget on hidden reasoning and return
            # empty ``content`` with ``finish_reason='length'``. Providers that
            # support the switch accept an explicit opt-out; it is opt-in here
            # because unknown fields break stricter servers.
            if self.config.disable_thinking:
                payload["thinking"] = {"type": "disabled"}
            return payload

        if style == "anthropic":
            payload = {
                "model": self.config.model,
                "max_tokens": self.config.max_tokens or 8192,
                "messages": [{"role": "user", "content": user}],
            }
            if system.strip():
                payload["system"] = system
            if self.config.temperature is not None:
                payload["temperature"] = self.config.temperature
            return payload

        if style == "gemini":
            payload: dict[str, Any] = {
                "contents": [{"role": "user", "parts": [{"text": user}]}],
            }
            if system.strip():
                payload["systemInstruction"] = {"parts": [{"text": system}]}
            generation: dict[str, Any] = {}
            if self.config.temperature is not None:
                generation["temperature"] = self.config.temperature
            if self.config.max_tokens is not None:
                generation["maxOutputTokens"] = self.config.max_tokens
            if generation:
                payload["generationConfig"] = generation
            return payload

        raise _FatalError(f"unsupported API style: {style}")

    def _extract_text(self, data: dict[str, Any]) -> str:
        style = self.config.style

        if style == "openai":
            choices = data.get("choices") or []
            if not choices:
                raise _FatalError(
                    f"no choices in response: {data.get('error') or data}"
                )
            choice = choices[0] or {}
            message = choice.get("message") or {}
            content = message.get("content")

            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                text = "".join(
                    part.get("text", "")
                    for part in content
                    if isinstance(part, dict)
                )
            else:
                text = choice.get("text") or ""

            if not text.strip():
                reasoning = message.get("reasoning_content") or ""
                truncated = choice.get("finish_reason") == "length"
                hint = (
                    " — the completion budget was consumed by hidden reasoning; "
                    "set LLM_DISABLE_THINKING=true or raise LLM_MAX_TOKENS"
                    if truncated
                    else ""
                )
                raise _FatalError(
                    "empty OpenAI-compatible response "
                    f"(finish_reason={choice.get('finish_reason')!r}, "
                    f"reasoning_chars={len(reasoning) if isinstance(reasoning, str) else 0})"
                    f"{hint}"
                )
            if choice.get("finish_reason") == "length":
                get_logger("llm").warning(
                    kv(
                        "llm.truncated",
                        style="openai",
                        model=self.config.model,
                        reason="max_tokens",
                    )
                )
            return text

        if style == "anthropic":
            blocks = data.get("content") or []
            text = "".join(
                block.get("text", "")
                for block in blocks
                if isinstance(block, dict) and block.get("type") == "text"
            )
            if not text.strip():
                raise _FatalError(
                    "empty Anthropic response "
                    f"(stop_reason={data.get('stop_reason')!r})"
                )
            if data.get("stop_reason") == "max_tokens":
                get_logger("llm").warning(
                    kv(
                        "llm.truncated",
                        style="anthropic",
                        model=self.config.model,
                        reason="max_tokens",
                    )
                )
            return text

        if style == "gemini":
            candidates = data.get("candidates") or []
            if not candidates:
                feedback = data.get("promptFeedback") or {}
                raise _FatalError(
                    "no candidates in Gemini response "
                    f"(blockReason={feedback.get('blockReason')!r})"
                )
            candidate = candidates[0] or {}
            parts = (candidate.get("content") or {}).get("parts") or []
            text = "".join(
                part.get("text", "")
                for part in parts
                if isinstance(part, dict)
            )
            if not text.strip():
                raise _FatalError(
                    "empty Gemini response "
                    f"(finishReason={candidate.get('finishReason')!r})"
                )
            if candidate.get("finishReason") == "MAX_TOKENS":
                get_logger("llm").warning(
                    kv(
                        "llm.truncated",
                        style="gemini",
                        model=self.config.model,
                        reason="max_tokens",
                    )
                )
            return text

        raise _FatalError(f"unsupported API style: {style}")

    def _clean_output(self, output: str) -> str:
        text = (output or "").strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if len(lines) >= 2:
                end = len(lines)
                for index in range(len(lines) - 1, 0, -1):
                    if lines[index].strip() == "```":
                        end = index
                        break
                text = "\n".join(lines[1:end]).strip()
        return text


_CLIENTS: "weakref.WeakSet[LLMClient]" = weakref.WeakSet()

# Process-wide cumulative statistics.
#
# ``_CLIENTS`` is a WeakSet, so a client that is garbage-collected takes its
# per-instance stats with it. The pipeline creates a fresh ``LLMClient`` for
# every prompt (and often for every retry), so relying on the WeakSet alone
# loses nearly all statistics by the time the run summary is written.
# This module-level accumulator is never collected and is the single source
# of truth for :func:`get_llm_stats`.
_GLOBAL_STATS: dict[str, Any] = {
    "calls": 0,
    "attempts": 0,
    "retries": 0,
    "failures": 0,
    "prompt_chars": 0,
    "response_chars": 0,
    "total_seconds": 0.0,
    "by_model": {},
}


def _record_stats(config: Any, key: str, value: Any) -> None:
    """Add ``value`` to the process-wide totals for ``key``."""
    try:
        _GLOBAL_STATS[key] = _GLOBAL_STATS.get(key, 0) + value
    except TypeError:
        return
    if key == "total_seconds":
        return
    model_key = f"{config.style}:{config.model}"
    bucket = _GLOBAL_STATS["by_model"].setdefault(
        model_key,
        {"calls": 0, "failures": 0, "retries": 0, "total_seconds": 0.0},
    )
    if key in bucket:
        bucket[key] += value


def get_llm_stats() -> dict[str, Any]:
    """Aggregate statistics for every LLM call made in this process.

    The process-wide accumulator is the single source of truth: per-client
    stats are mirrored into it on every mutation, so short-lived clients
    (the pipeline creates one per prompt) do not lose their numbers when
    they are garbage-collected.
    """
    totals = {
        "calls": 0,
        "attempts": 0,
        "retries": 0,
        "failures": 0,
        "prompt_chars": 0,
        "response_chars": 0,
        "total_seconds": 0.0,
        "by_model": {},
    }
    for key in ("calls", "attempts", "retries", "failures", "prompt_chars", "response_chars"):
        totals[key] = _GLOBAL_STATS.get(key, 0)
    totals["total_seconds"] = _GLOBAL_STATS.get("total_seconds", 0.0)

    for model_key, bucket in _GLOBAL_STATS["by_model"].items():
        totals["by_model"][model_key] = dict(bucket)

    totals["total_seconds"] = round(totals["total_seconds"], 2)
    for bucket in totals["by_model"].values():
        bucket["total_seconds"] = round(bucket["total_seconds"], 2)
    return totals


def verify_llm_config_or_exit() -> None:
    """Validate the main LLM API configuration and exit with a clear error."""
    log = get_logger("llm")
    try:
        config = resolve_config()
    except LLMConfigError as exc:
        log.error(kv("llm.config_invalid", error=str(exc)))
        sys.exit(1)

    if not config.model:
        log.error(
            kv(
                "llm.config_invalid",
                reason="model_missing",
                hint="Set LLM_MODEL in .env (e.g. LLM_MODEL=gpt-4o-mini).",
            )
        )
        sys.exit(1)

    if not config.api_key and not config.allow_no_key:
        log.error(
            kv(
                "llm.config_invalid",
                reason="api_key_missing",
                style=config.style,
                hint=(
                    "Set LLM_API_KEY (or the provider-specific key) in .env, "
                    "or set LLM_API_ALLOW_NO_KEY=true for a keyless local server."
                ),
            )
        )
        sys.exit(1)

    safe_base = config.base_url.split("?", 1)[0]
    log.info(
        kv(
            "llm.config",
            style=config.style,
            model=config.model,
            base=safe_base,
            max_tokens=config.max_tokens,
            temperature=config.temperature,
            timeout=config.timeout,
            auth=config.auth_mode,
        )
    )

    reviewer_override = any(
        os.getenv(name)
        for name in (
            "REVIEWER_LLM_MODEL",
            "REVIEWER_LLM_API_BASE",
            "REVIEWER_LLM_API_KEY",
            "REVIEWER_LLM_API_STYLE",
        )
    )
    if not reviewer_override:
        return

    try:
        reviewer = resolve_config("reviewer")
    except LLMConfigError as exc:
        log.warning(kv("llm.reviewer_warning", error=str(exc)))
        return

    if not reviewer.model:
        log.warning(
            kv(
                "llm.reviewer_warning",
                reason="model_missing",
                hint="The reviewer will fail and be skipped.",
            )
        )
    elif not reviewer.api_key and not reviewer.allow_no_key:
        log.warning(
            kv(
                "llm.reviewer_warning",
                reason="api_key_missing",
                hint="The reviewer will fail and be skipped.",
            )
        )
