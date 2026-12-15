"""Bounded OpenAI-compatible chat provider adapter.

Supports cloud endpoints and local Ollama-compatible endpoints without adding
runtime dependencies. Credentials are read from the environment at call time and
are never included in errors or returned data.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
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
    """Explicit provider selection; never silently switches models on failure."""

    def __init__(self, *, default_provider_id: str | None = None) -> None:
        self._providers: dict[str, OpenAICompatibleProvider] = {}
        self._default_provider_id = default_provider_id

    def register(self, config: ProviderConfig, *, make_default: bool = False) -> None:
        if config.provider_id in self._providers:
            raise ValueError("Provider ID is already registered.")
        self._providers[config.provider_id] = OpenAICompatibleProvider(config)
        if make_default or self._default_provider_id is None:
            self._default_provider_id = config.provider_id

    def provider_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._providers))

    @property
    def default_provider_id(self) -> str | None:
        return self._default_provider_id

    def complete(self, messages, *, provider_id: str | None = None,
                 temperature: float = 0.2, max_tokens: int = 1024,
                 json_mode: bool = False) -> ProviderResponse:
        """Try the selected provider first, then independent registered backups.

        Only provider request failures trigger failover. Input validation and
        application errors are not retried against another provider.
        """
        selected = provider_id or self._default_provider_id
        if selected is None:
            raise ProviderError("No model provider has been configured.")
        if selected not in self._providers:
            raise ProviderError("Requested model provider is not registered.")

        order = []
        seen_targets = set()
        for candidate in [selected, *(item for item in self._providers if item != selected)]:
            config = getattr(self._providers[candidate], "config", None)
            if config is not None:
                target = (config.base_url.lower().rstrip("/"), config.model)
                if target in seen_targets:
                    # Different IDs pointing at the same endpoint and model are
                    # not independent backups. Retrying the same local model can
                    # waste another full provider timeout window.
                    continue
                seen_targets.add(target)
            order.append(candidate)
        failures = []
        for candidate in order:
            try:
                return self._providers[candidate].complete(
                    messages, temperature=temperature, max_tokens=max_tokens,
                    json_mode=json_mode,
                )
            except ProviderError as exc:
                # ProviderError messages are deliberately sanitized by adapters.
                failures.append(f"{candidate}: {str(exc)[:240]}")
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