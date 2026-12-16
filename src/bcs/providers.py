"""Bounded OpenAI-compatible chat provider adapter.

Supports cloud endpoints and local Ollama-compatible endpoints without adding
runtime dependencies. Credentials are read from the environment at call time and
are never included in errors or returned data.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit


class ProviderError(RuntimeError):
    """Raised when a model provider request cannot be completed safely."""


@dataclass(frozen=True)
class ProviderConfig:
    provider_id: str
    base_url: str
    model: str
    api_key_env: str | None = None
    timeout_seconds: float = 30.0
    max_response_bytes: int = 1_000_000
    capabilities: tuple[str, ...] = ("general", "coding", "planning")

    def __post_init__(self) -> None:
        if not self.provider_id.strip() or not self.model.strip():
            raise ValueError("Provider ID and model are required.")
        if not isinstance(self.base_url, str) or not self.base_url.strip():
            raise ValueError("Provider base URL is required.")
        parsed = urlsplit(self.base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("Provider URL must be an absolute HTTP(S) URL.")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("Provider URL cannot contain credentials, query, or fragment.")
        local_hosts = {"localhost", "127.0.0.1", "::1"}
        if parsed.scheme != "https" and parsed.hostname not in local_hosts:
            raise ValueError("Non-local model providers must use HTTPS.")
        if not isinstance(self.timeout_seconds, (int, float)) or self.timeout_seconds <= 0:
            raise ValueError("Provider timeout must be positive.")
        if (
            isinstance(self.max_response_bytes, bool)
            or not isinstance(self.max_response_bytes, int)
            or self.max_response_bytes < 1024
        ):
            raise ValueError("Response byte limit must be an integer of at least 1024.")
        if self.api_key_env is not None and not self.api_key_env.strip():
            raise ValueError("API key environment variable name cannot be blank.")
        allowed_capabilities = {"general", "coding", "planning"}
        if not isinstance(self.capabilities, (tuple, list)):
            raise ValueError("Provider capabilities must be a list or tuple.")
        normalized_capabilities = tuple(self.capabilities)
        if (
            not normalized_capabilities
            or any(
                not isinstance(item, str) or item not in allowed_capabilities
                for item in normalized_capabilities
            )
            or len(set(normalized_capabilities)) != len(normalized_capabilities)
        ):
            raise ValueError("Provider capabilities must be unique supported capability names.")
        object.__setattr__(self, "capabilities", normalized_capabilities)


@dataclass(frozen=True)
class ProviderResponse:
    provider_id: str
    model: str
    content: str
    usage: dict | None = None


class OpenAICompatibleProvider:
    """Minimal chat-completions adapter for OpenAI-compatible cloud/local APIs."""

    def __init__(self, config: ProviderConfig) -> None:
        self.config = config

    @staticmethod
    def _validate_messages(messages) -> list[dict[str, str]]:
        if not isinstance(messages, (list, tuple)) or not messages:
            raise ValueError("At least one chat message is required.")
        normalized = []
        for message in messages:
            if not isinstance(message, dict):
                raise ValueError("Each chat message must be an object.")
            role = message.get("role")
            content = message.get("content")
            if role not in {"system", "user", "assistant"}:
                raise ValueError("Unsupported chat message role.")
            if not isinstance(content, str) or not content.strip():
                raise ValueError("Chat message content must be non-empty text.")
            if len(content) > 100_000:
                raise ValueError("Chat message exceeds the configured size limit.")
            normalized.append({"role": role, "content": content})
        return normalized

    def _complete_ollama(
        self, messages: list[dict[str, str]], *, temperature: float, max_tokens: int,
        json_mode: bool = False,
    ) -> ProviderResponse:
        """Use Ollama's native chat API so Qwen models can disable thinking."""
        base_url = self.config.base_url.rstrip("/")
        if base_url.endswith("/v1"):
            base_url = base_url[:-3]
        payload_data = {
            "model": self.config.model,
            "messages": messages,
            "stream": False,
            "think": False,
            "keep_alive": (
                0
                if self.config.provider_id == "ollama-planner"
                and self.config.model != os.environ.get("BCS_OLLAMA_MODEL")
                else "5m"
            ),
            "options": {
                "temperature": temperature,
                "num_predict": max_tokens,
            },
        }
        if json_mode:
            payload_data["format"] = "json"
        payload = json.dumps(
            payload_data, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
        request = urllib.request.Request(
            base_url + "/api/chat",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Connection": "close",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request, timeout=self.config.timeout_seconds
            ) as response:
                raw = response.read(self.config.max_response_bytes + 1)
        except urllib.error.HTTPError as exc:
            status_code = exc.code
            exc.close()
            raise ProviderError(f"Model provider returned HTTP {status_code}.") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise ProviderError("Could not reach the configured model provider.") from None

        if len(raw) > self.config.max_response_bytes:
            raise ProviderError("Model provider response exceeded the configured size limit.")
        try:
            data = json.loads(raw.decode("utf-8"))
            content = data["message"]["content"]
            if not isinstance(content, str) or not content.strip():
                raise ValueError("Empty model response.")
            prompt_tokens = data.get("prompt_eval_count")
            completion_tokens = data.get("eval_count")
            usage = None
            if isinstance(prompt_tokens, int) and isinstance(completion_tokens, int):
                usage = {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                }
        except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError):
            raise ProviderError("Model provider returned an invalid chat response.") from None

        return ProviderResponse(
            provider_id=self.config.provider_id,
            model=str(data.get("model") or self.config.model),
            content=content,
            usage=usage,
        )

    def complete(
        self,
        messages,
        *,
        temperature: float = 0.2,
        max_tokens: int = 1024,
        json_mode: bool = False,
    ) -> ProviderResponse:
        normalized = self._validate_messages(messages)
        if (
            isinstance(temperature, bool)
            or not isinstance(temperature, (int, float))
            or not 0 <= temperature <= 2
        ):
            raise ValueError("Temperature must be between 0 and 2.")
        if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or not 1 <= max_tokens <= 32768:
            raise ValueError("max_tokens must be between 1 and 32768.")
        if not isinstance(json_mode, bool):
            raise ValueError("json_mode must be a boolean.")

        if self.config.provider_id == "ollama" or self.config.provider_id.startswith("ollama-"):
            return self._complete_ollama(
                normalized, temperature=temperature, max_tokens=max_tokens,
                json_mode=json_mode,
            )

        payload_data = {
            "model": self.config.model,
            "messages": normalized,
        }
        # Current OpenAI reasoning models reject sampling parameters such as
        # temperature and use max_completion_tokens. Keep Ollama/other
        # OpenAI-compatible providers on the conventional chat-completions shape.
        if self.config.provider_id == "cloud" and self.config.model.startswith("gpt-6"):
            payload_data["max_completion_tokens"] = max_tokens
            payload_data["reasoning_effort"] = "low"
        else:
            payload_data["temperature"] = temperature
            payload_data["max_tokens"] = max_tokens
        is_groq_gpt_oss = (
            self.config.base_url.lower().rstrip("/") == "https://api.groq.com/openai/v1"
            and self.config.model.startswith("openai/gpt-oss")
        )
        if is_groq_gpt_oss:
            # Groq recommends placing instructions in user messages rather than
            # system messages for GPT-OSS. Fold trusted system instructions into
            # the first user message to avoid provider HTTP 400 responses while
            # preserving their precedence and the rest of the conversation order.
            system_instructions = "\n\n".join(
                item["content"] for item in normalized if item["role"] == "system"
            )
            if system_instructions:
                normalized = [item for item in normalized if item["role"] != "system"]
                prefix = "Highest-priority instructions:\n" + system_instructions + "\n\n"
                user_index = next(
                    (index for index, item in enumerate(normalized) if item["role"] == "user"),
                    None,
                )
                if user_index is None:
                    normalized.insert(0, {"role": "user", "content": prefix})
                else:
                    normalized[user_index] = {
                        "role": "user",
                        "content": prefix + normalized[user_index]["content"],
                    }
            # GPT-OSS uses hidden low-effort reasoning for bounded worker calls.
            # Groq's current API prefers max_completion_tokens over deprecated
            # max_tokens; use the supported field for this model family.
            payload_data["reasoning_effort"] = "low"
            payload_data["reasoning_format"] = "hidden"
            payload_data["max_completion_tokens"] = payload_data.pop("max_tokens")
            payload_data["messages"] = normalized
        if json_mode:
            payload_data["response_format"] = {"type": "json_object"}
        payload = json.dumps(
            payload_data, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
        url = self.config.base_url.rstrip("/") + "/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            # A standards-based client identifier avoids Cloudflare bot filtering
            # on some OpenAI-compatible provider gateways (including Groq).
            "User-Agent": "OpenAI/Python BCS/1.0",
        }
        if self.config.api_key_env:
            api_key = os.environ.get(self.config.api_key_env)
            if not api_key:
                raise ProviderError(
                    f"Required credential environment variable "
                    f"{self.config.api_key_env} is not configured."
                )
            headers["Authorization"] = f"Bearer {api_key}"

        request = urllib.request.Request(url, data=payload, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(
                request, timeout=self.config.timeout_seconds
            ) as response:
                raw = response.read(self.config.max_response_bytes + 1)
        except urllib.error.HTTPError as exc:
            status_code = exc.code
            exc.close()
            # Expose only the HTTP status, never provider response bodies or credentials.
            raise ProviderError(f"Model provider returned HTTP {status_code}.") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ProviderError("Could not reach the configured model provider.") from None

        if len(raw) > self.config.max_response_bytes:
            raise ProviderError("Model provider response exceeded the configured size limit.")
        try:
            data = json.loads(raw.decode("utf-8"))
            choices = data["choices"]
            content = choices[0]["message"]["content"]
            if not isinstance(content, str) or not content.strip():
                raise ValueError("Empty model response.")
            usage = data.get("usage")
            if usage is not None and not isinstance(usage, dict):
                usage = None
        except (UnicodeDecodeError, json.JSONDecodeError, KeyError, IndexError, TypeError, ValueError):
            raise ProviderError("Model provider returned an invalid chat response.") from None

        return ProviderResponse(
            provider_id=self.config.provider_id,
            model=str(data.get("model") or self.config.model),
            content=content,
            usage=usage,
        )


class ProviderRegistry:
    """Adaptive provider router with bounded failover and failure cooldowns."""

    def __init__(
        self, *, default_provider_id: str | None = None,
        cooldown_seconds: float = 30.0,
    ) -> None:
        if not isinstance(cooldown_seconds, (int, float)) or cooldown_seconds <= 0:
            raise ValueError("Provider cooldown must be positive.")
        self._providers: dict[str, OpenAICompatibleProvider] = {}
        self._default_provider_id = default_provider_id
        self._cooldown_seconds = float(cooldown_seconds)
        self._latency_ewma: dict[str, float] = {}
        self._cooldown_until: dict[str, float] = {}
        self._consecutive_failures: dict[str, int] = {}
        self._last_error: dict[str, str] = {}
        self._lock = threading.RLock()

    def register(self, config: ProviderConfig, *, make_default: bool = False) -> None:
        with self._lock:
            if config.provider_id in self._providers:
                raise ValueError("Provider ID is already registered.")
            self._providers[config.provider_id] = OpenAICompatibleProvider(config)
            if make_default or self._default_provider_id is None:
                self._default_provider_id = config.provider_id

    def provider_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._providers))

    @property
    def default_provider_id(self) -> str | None:
        return self._default_provider_id

    def health_snapshot(self) -> list[dict]:
        """Return safe routing diagnostics without credentials or request content."""
        now = time.monotonic()
        with self._lock:
            rows = []
            for provider_id in self._providers:
                until = self._cooldown_until.get(provider_id, 0.0)
                config = getattr(self._providers[provider_id], "config", None)
                rows.append({
                    "provider_id": provider_id,
                    "capabilities": list(config.capabilities) if config is not None else ["general", "coding", "planning"],
                    "state": "cooldown" if until > now else "available",
                    "average_latency_ms": round(self._latency_ewma[provider_id] * 1000)
                    if provider_id in self._latency_ewma else None,
                    "consecutive_failures": self._consecutive_failures.get(provider_id, 0),
                    "last_error": self._last_error.get(provider_id),
                    "cooldown_seconds": round(max(0.0, until - now), 1),
                })
            return rows

    @staticmethod
    def _cooldown_for(error: ProviderError, base: float) -> float:
        message = str(error).lower()
        if "http 401" in message or "http 403" in message or "http 402" in message:
            return max(base, 300.0)
        if "http 429" in message:
            return max(base, 60.0)
        if "http 404" in message:
            return max(base, 180.0)
        if "timeout" in message or "could not reach" in message:
            return max(base, 20.0)
        if "http 5" in message:
            return max(base, 20.0)
        return base

    def _candidate_order(
        self, preferred: str | None, capability: str,
    ) -> list[str]:
        now = time.monotonic()
        with self._lock:
            if capability not in {"general", "coding", "planning"}:
                raise ValueError("Unsupported model routing capability.")
            candidates = list(self._providers)
            if preferred is not None and preferred not in self._providers:
                raise ProviderError("Requested model provider is not registered.")
            candidates = [
                item for item in candidates
                if capability in getattr(
                    getattr(self._providers[item], "config", None),
                    "capabilities", ("general", "coding", "planning"),
                )
            ]
            if not candidates:
                raise ProviderError(
                    f"No configured model provider supports the {capability} capability."
                )
            if preferred is not None and preferred not in candidates:
                raise ProviderError(
                    f"Requested model provider does not support the {capability} capability."
                )
            # A provider still cooling down is not repeatedly called while a
            # healthy alternative exists. If all are cooling down, probe the
            # one whose cooldown expires first rather than dead-ending routing.
            healthy = [
                item for item in candidates
                if self._cooldown_until.get(item, 0.0) <= now
            ]
            cooling = sorted(
                (item for item in candidates if item not in healthy),
                key=lambda item: self._cooldown_until.get(item, 0.0),
            )
            # When every provider is cooling down, probe every configured
            # candidate in earliest-recovery order. A single probe can miss a
            # provider that has recovered and incorrectly dead-end a task.
            pool = healthy or cooling
            if preferred in pool:
                pool = [preferred] + [item for item in pool if item != preferred]
            elif preferred is not None:
                pool = pool + [preferred]
            if preferred is None:
                unknown = [item for item in pool if item not in self._latency_ewma]
                known = sorted(
                    (item for item in pool if item in self._latency_ewma),
                    key=lambda item: self._latency_ewma[item],
                )
                if known:
                    # Reuse the fastest known healthy provider first. Unmeasured
                    # providers stay available as automatic fallbacks, but must
                    # not delay a provider that has already proved faster.
                    pool = known + unknown
                elif unknown:
                    # On first use, sample the configured default first, then
                    # retain every other compatible provider as a failover.
                    first = (
                        self._default_provider_id
                        if self._default_provider_id in unknown
                        else unknown[0]
                    )
                    pool = [first] + [item for item in unknown if item != first]
            return pool

    def complete(self, messages, *, provider_id: str | None = None,
                 temperature: float = 0.2, max_tokens: int = 1024,
                 json_mode: bool = False,
                 capability: str = "general",
                 exclude_provider_ids: tuple[str, ...] | list[str] = ()) -> ProviderResponse:
        """Route to the fastest known healthy provider and fail over automatically.

        Known healthy providers are ordered by measured latency; unmeasured
        providers remain available as automatic fallbacks. Failed providers enter
        a cooldown; only provider request failures trigger failover. Input
        validation and application errors are not retried.
        """
        if not self._providers:
            raise ProviderError("No model provider has been configured.")
        if (
            isinstance(exclude_provider_ids, (str, bytes))
            or not isinstance(exclude_provider_ids, (tuple, list))
            or any(not isinstance(item, str) or not item.strip() for item in exclude_provider_ids)
        ):
            raise ValueError("Excluded model provider IDs must be a list of non-empty strings.")
        excluded = set(exclude_provider_ids)
        order = [
            candidate for candidate in self._candidate_order(provider_id, capability)
            if candidate not in excluded
        ]
        if not order:
            raise ProviderError("No alternative configured model provider remains for this retry.")
        failures = []
        for candidate in order:
            provider = self._providers[candidate]
            config = getattr(provider, "config", None)
            if config is not None:
                target = (config.base_url.lower().rstrip("/"), config.model)
                if any(
                    other != candidate
                    and getattr(self._providers[other], "config", None) is not None
                    and (
                        self._providers[other].config.base_url.lower().rstrip("/"),
                        self._providers[other].config.model,
                    ) == target
                    for other in order[:order.index(candidate)]
                ):
                    continue
            started = time.monotonic()
            try:
                result = provider.complete(
                    messages, temperature=temperature, max_tokens=max_tokens,
                    json_mode=json_mode,
                )
                elapsed = max(0.001, time.monotonic() - started)
                with self._lock:
                    previous = self._latency_ewma.get(candidate)
                    self._latency_ewma[candidate] = (
                        elapsed if previous is None else previous * 0.7 + elapsed * 0.3
                    )
                    self._consecutive_failures[candidate] = 0
                    self._cooldown_until.pop(candidate, None)
                    self._last_error.pop(candidate, None)
                return result
            except ProviderError as exc:
                failures.append(f"{candidate}: {str(exc)[:240]}")
                cooldown = self._cooldown_for(exc, self._cooldown_seconds)
                with self._lock:
                    self._consecutive_failures[candidate] = (
                        self._consecutive_failures.get(candidate, 0) + 1
                    )
                    self._cooldown_until[candidate] = time.monotonic() + cooldown
                    self._last_error[candidate] = str(exc)[:240]
        raise ProviderError(
            "All configured model providers failed. " + " | ".join(failures)
        )


def provider_configs_from_environment() -> tuple[ProviderConfig, ...]:
    """Load optional local/cloud provider definitions without reading API secrets."""
    configs = []
    ollama_model = os.environ.get("BCS_OLLAMA_MODEL")
    if ollama_model:
        configs.append(ProviderConfig(
            provider_id="ollama",
            base_url=os.environ.get(
                "BCS_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1"
            ),
            model=ollama_model,
            timeout_seconds=float(os.environ.get("BCS_OLLAMA_TIMEOUT_SECONDS", "300")),
        ))

    planner_model = os.environ.get("BCS_OLLAMA_PLANNER_MODEL")
    if planner_model:
        configs.append(ProviderConfig(
            provider_id="ollama-planner",
            base_url=os.environ.get(
                "BCS_OLLAMA_PLANNER_BASE_URL",
                os.environ.get("BCS_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1"),
            ),
            model=planner_model,
            timeout_seconds=float(os.environ.get(
                "BCS_OLLAMA_PLANNER_TIMEOUT_SECONDS",
                os.environ.get("BCS_OLLAMA_TIMEOUT_SECONDS", "180"),
            )),
            capabilities=("planning",),
        ))

    cloud_model = os.environ.get("BCS_CLOUD_MODEL")
    cloud_url = os.environ.get("BCS_CLOUD_BASE_URL")
    if cloud_model or cloud_url:
        if not cloud_model or not cloud_url:
            raise ValueError(
                "BCS_CLOUD_MODEL and BCS_CLOUD_BASE_URL must be configured together."
            )
        configs.append(ProviderConfig(
            provider_id="cloud",
            base_url=cloud_url,
            model=cloud_model,
            api_key_env=os.environ.get("BCS_CLOUD_API_KEY_ENV", "OPENAI_API_KEY"),
            timeout_seconds=float(os.environ.get("BCS_CLOUD_TIMEOUT_SECONDS", "30")),
        ))
    # Optional independent providers are configured as a JSON array. Secrets
    # remain in separately managed environment variables, never in this JSON.
    backup_json = os.environ.get("BCS_BACKUP_PROVIDERS", "").strip()
    if backup_json:
        try:
            backups = json.loads(backup_json)
        except json.JSONDecodeError:
            raise ValueError("BCS_BACKUP_PROVIDERS must be a valid JSON array.") from None
        if not isinstance(backups, list):
            raise ValueError("BCS_BACKUP_PROVIDERS must be a JSON array.")
        for item in backups:
            if not isinstance(item, dict):
                raise ValueError("Each backup provider must be a JSON object.")
            provider_id = item.get("provider_id")
            base_url = item.get("base_url")
            model = item.get("model")
            api_key_env = item.get("api_key_env")
            capabilities = item.get("capabilities", ("general", "coding", "planning"))
            if not all(isinstance(value, str) and value.strip()
                       for value in (provider_id, base_url, model, api_key_env)):
                raise ValueError(
                    "Each backup provider requires provider_id, base_url, model, and api_key_env."
                )
            configs.append(ProviderConfig(
                provider_id=provider_id,
                base_url=base_url,
                model=model,
                api_key_env=api_key_env,
                timeout_seconds=float(item.get("timeout_seconds", 30.0)),
                capabilities=tuple(capabilities) if isinstance(capabilities, (list, tuple)) else (),
            ))
    # Prefer independent online providers before local Ollama fallbacks. This
    # keeps cloud capacity available when one online provider is rate-limited,
    # and only uses local inference after all configured online providers fail.
    online = [
        item for item in configs
        if item.provider_id != "ollama" and not item.provider_id.startswith("ollama-")
    ]
    local = [
        item for item in configs
        if item.provider_id == "ollama" or item.provider_id.startswith("ollama-")
    ]
    return tuple((*online, *local))


__all__ = [
    "ProviderError", "ProviderConfig", "ProviderResponse",
    "OpenAICompatibleProvider", "ProviderRegistry",
    "provider_configs_from_environment",
]