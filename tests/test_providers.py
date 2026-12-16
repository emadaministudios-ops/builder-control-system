import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bcs.providers import (
    OpenAICompatibleProvider, ProviderConfig, ProviderError, ProviderResponse,
    ProviderRegistry, provider_configs_from_environment,
)


class FakeResponse:
    def __init__(self, body):
        self.body = body
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True

    def read(self, size=-1):
        return self.body[:size]


def response_body(content="Hello from model"):
    return json.dumps({
        "model": "test-model",
        "choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": 4, "completion_tokens": 3},
    }).encode()


class ProviderConfigTests(unittest.TestCase):
    def test_local_ollama_endpoint_allows_plain_http(self):
        config = ProviderConfig(
            provider_id="ollama-local",
            base_url="http://127.0.0.1:11434/v1",
            model="llama3.2",
        )
        self.assertEqual(config.model, "llama3.2")

    def test_remote_provider_requires_https(self):
        with self.assertRaises(ValueError):
            ProviderConfig(
                provider_id="remote", base_url="http://models.example.com/v1",
                model="model",
            )

    def test_url_credentials_and_query_are_rejected(self):
        for url in (
            "https://user:secret@models.example.com/v1",
            "https://models.example.com/v1?token=secret",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                ProviderConfig("remote", url, "model")


class OpenAICompatibleProviderTests(unittest.TestCase):
    def test_ollama_native_chat_request_disables_thinking(self):
        config = ProviderConfig(
            "ollama", "http://127.0.0.1:11434/v1/", "qwen3.5:4b"
        )
        provider = OpenAICompatibleProvider(config)
        fake = FakeResponse(json.dumps({
            "model": "qwen3.5:4b",
            "message": {"role": "assistant", "content": "READY"},
            "done": True,
            "prompt_eval_count": 5,
            "eval_count": 2,
        }).encode())
        with patch("urllib.request.urlopen", return_value=fake) as open_url:
            result = provider.complete(
                [{"role": "user", "content": "Reply with exactly READY"}],
                temperature=0, max_tokens=24, json_mode=True,
            )
        request = open_url.call_args.args[0]
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(request.full_url, "http://127.0.0.1:11434/api/chat")
        self.assertEqual(request.get_header("Connection"), "close")
        self.assertIsNone(request.get_header("Authorization"))
        self.assertEqual(payload["format"], "json")
        self.assertFalse(payload["think"])
        self.assertFalse(payload["stream"])
        self.assertEqual(payload["options"]["num_predict"], 24)
        self.assertEqual(payload["messages"][0]["content"], "Reply with exactly READY")
        self.assertEqual(result.content, "READY")
        self.assertEqual(result.model, "qwen3.5:4b")
        self.assertEqual(result.usage, {"prompt_tokens": 5, "completion_tokens": 2})

    def test_ollama_planner_provider_uses_native_chat_api(self):
        config = ProviderConfig(
            "ollama-planner", "http://127.0.0.1:11434/v1", "qwen3.5:0.8b"
        )
        fake = FakeResponse(json.dumps({
            "model": "qwen3.5:0.8b",
            "message": {"role": "assistant", "content": "READY"},
            "done": True,
            "prompt_eval_count": 5,
            "eval_count": 3,
        }).encode())
        with patch("urllib.request.urlopen", return_value=fake) as open_url:
            result = OpenAICompatibleProvider(config).complete(
                [{"role": "user", "content": "Return JSON."}],
                temperature=0, max_tokens=24, json_mode=True,
            )
        request = open_url.call_args.args[0]
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(request.full_url, "http://127.0.0.1:11434/api/chat")
        self.assertFalse(payload["think"])
        self.assertEqual(payload["keep_alive"], 0)
        self.assertEqual(payload["options"]["num_predict"], 24)
        self.assertEqual(result.model, "qwen3.5:0.8b")

    def test_ollama_planner_keeps_shared_worker_model_loaded(self):
        config = ProviderConfig(
            "ollama-planner", "http://127.0.0.1:11434/v1", "qwen3.5:4b"
        )
        fake = FakeResponse(json.dumps({
            "model": "qwen3.5:4b",
            "message": {"role": "assistant", "content": "READY"},
            "done": True,
        }).encode())
        with patch.dict(os.environ, {"BCS_OLLAMA_MODEL": "qwen3.5:4b"}):
            with patch("urllib.request.urlopen", return_value=fake) as open_url:
                OpenAICompatibleProvider(config).complete(
                    [{"role": "user", "content": "Reply READY."}],
                    temperature=0, max_tokens=8,
                )
        payload = json.loads(open_url.call_args.args[0].data.decode("utf-8"))
        self.assertEqual(payload["keep_alive"], "5m")

    def test_ollama_native_chat_rejects_empty_content(self):
        config = ProviderConfig("ollama", "http://localhost:11434/v1", "qwen3.5:4b")
        fake = FakeResponse(json.dumps({
            "model": "qwen3.5:4b",
            "message": {"role": "assistant", "content": ""},
            "done": True,
        }).encode())
        with patch("urllib.request.urlopen", return_value=fake):
            with self.assertRaises(ProviderError):
                OpenAICompatibleProvider(config).complete(
                    [{"role": "user", "content": "Hi"}]
                )

    def test_gpt6_cloud_provider_uses_reasoning_compatible_parameters(self):
        config = ProviderConfig(
            "cloud", "https://api.openai.com/v1", "gpt-6.2-sol",
            api_key_env="BCS_TEST_MODEL_KEY",
        )
        fake = FakeResponse(response_body())
        with patch.dict(os.environ, {"BCS_TEST_MODEL_KEY": "test-secret"}):
            with patch("urllib.request.urlopen", return_value=fake) as open_url:
                OpenAICompatibleProvider(config).complete(
                    [{"role": "user", "content": "Hi"}], max_tokens=256
                )
        request = open_url.call_args.args[0]
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(payload["max_completion_tokens"], 256)
        self.assertEqual(payload["reasoning_effort"], "low")
        self.assertNotIn("temperature", payload)
        self.assertNotIn("max_tokens", payload)

    def test_groq_gpt_oss_folds_system_instructions_and_uses_current_parameters(self):
        config = ProviderConfig(
            "groq", "https://api.groq.com/openai/v1", "openai/gpt-oss-120b",
            api_key_env="BCS_TEST_GROQ_KEY",
        )
        fake = FakeResponse(response_body('{"summary":"ok","edits":[],"blockers":[]}'))
        with patch.dict(os.environ, {"BCS_TEST_GROQ_KEY": "test-secret"}):
            with patch("urllib.request.urlopen", return_value=fake) as open_url:
                OpenAICompatibleProvider(config).complete(
                    [
                        {"role": "system", "content": "You are a trusted code specialist."},
                        {"role": "user", "content": "Create a small calculator."},
                    ],
                    temperature=0.1, max_tokens=2048, json_mode=True,
                )
        request = open_url.call_args.args[0]
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(payload["reasoning_effort"], "low")
        self.assertEqual(payload["reasoning_format"], "hidden")
        self.assertEqual(payload["max_completion_tokens"], 2048)
        self.assertNotIn("max_tokens", payload)
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertEqual(len(payload["messages"]), 1)
        self.assertEqual(payload["messages"][0]["role"], "user")
        self.assertIn("Highest-priority instructions:", payload["messages"][0]["content"])
        self.assertIn("You are a trusted code specialist.", payload["messages"][0]["content"])
        self.assertIn("Create a small calculator.", payload["messages"][0]["content"])

    def test_cloud_provider_uses_environment_credential(self):
        config = ProviderConfig(
            "cloud", "https://api.example.com/v1", "cloud-model",
            api_key_env="BCS_TEST_MODEL_KEY",
        )
        fake = FakeResponse(response_body())
        with patch.dict(os.environ, {"BCS_TEST_MODEL_KEY": "test-secret"}):
            with patch("urllib.request.urlopen", return_value=fake) as open_url:
                OpenAICompatibleProvider(config).complete(
                    [{"role": "user", "content": "Hi"}]
                )
        request = open_url.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer test-secret")
        self.assertEqual(request.get_header("User-agent"), "OpenAI/Python BCS/1.0")

    def test_openai_compatible_json_mode_requests_json_object(self):
        config = ProviderConfig(
            "cloud", "https://api.example.com/v1", "cloud-model",
            api_key_env="BCS_TEST_MODEL_KEY",
        )
        fake = FakeResponse(response_body('{"ok":true}'))
        with patch.dict(os.environ, {"BCS_TEST_MODEL_KEY": "test-secret"}):
            with patch("urllib.request.urlopen", return_value=fake) as open_url:
                OpenAICompatibleProvider(config).complete(
                    [{"role": "user", "content": "Return JSON."}], json_mode=True
                )
        request = open_url.call_args.args[0]
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(payload["response_format"], {"type": "json_object"})

    def test_missing_cloud_credential_fails_without_network(self):
        config = ProviderConfig(
            "cloud", "https://api.example.com/v1", "cloud-model",
            api_key_env="BCS_MISSING_TEST_KEY",
        )
        with patch.dict(os.environ, {}, clear=True):
            with patch("urllib.request.urlopen") as open_url:
                with self.assertRaises(ProviderError):
                    OpenAICompatibleProvider(config).complete(
                        [{"role": "user", "content": "Hi"}]
                    )
                open_url.assert_not_called()

    def test_invalid_message_is_rejected_before_network(self):
        provider = OpenAICompatibleProvider(
            ProviderConfig("local", "http://localhost:11434/v1", "model")
        )
        with patch("urllib.request.urlopen") as open_url:
            with self.assertRaises(ValueError):
                provider.complete([{"role": "tool", "content": "unsafe"}])
            open_url.assert_not_called()

    def test_oversized_response_is_rejected(self):
        provider = OpenAICompatibleProvider(ProviderConfig(
            "local", "http://localhost:11434/v1", "model",
            max_response_bytes=1024,
        ))
        with patch("urllib.request.urlopen", return_value=FakeResponse(b"x" * 1025)):
            with self.assertRaises(ProviderError):
                provider.complete([{"role": "user", "content": "Hi"}])

    def test_malformed_response_is_rejected(self):
        provider = OpenAICompatibleProvider(
            ProviderConfig("local", "http://localhost:11434/v1", "model")
        )
        with patch("urllib.request.urlopen", return_value=FakeResponse(b"not-json")):
            with self.assertRaises(ProviderError):
                provider.complete([{"role": "user", "content": "Hi"}])

    def test_registry_requires_explicit_selection_when_empty(self):
        registry = ProviderRegistry()
        with self.assertRaises(ProviderError):
            registry.complete([{"role": "user", "content": "Hi"}])

    def test_registry_rejects_unknown_provider_without_fallback(self):
        registry = ProviderRegistry()
        registry.register(ProviderConfig(
            "ollama", "http://localhost:11434/v1", "llama3.2"
        ))
        with self.assertRaises(ProviderError):
            registry.complete(
                [{"role": "user", "content": "Hi"}], provider_id="missing"
            )

    def test_environment_loads_both_local_and_cloud_provider_definitions(self):
        values = {
            "BCS_OLLAMA_MODEL": "llama3.2",
            "BCS_OLLAMA_TIMEOUT_SECONDS": "123",
            "BCS_OLLAMA_PLANNER_MODEL": "qwen3.5:0.8b",
            "BCS_OLLAMA_PLANNER_TIMEOUT_SECONDS": "180",
            "BCS_CLOUD_MODEL": "cloud-model",
            "BCS_CLOUD_BASE_URL": "https://api.example.com/v1",
            "BCS_CLOUD_API_KEY_ENV": "MY_MODEL_KEY",
            "BCS_CLOUD_TIMEOUT_SECONDS": "22",
        }
        with patch.dict(os.environ, values, clear=True):
            configs = provider_configs_from_environment()
        self.assertEqual(
            {item.provider_id for item in configs},
            {"ollama", "ollama-planner", "cloud"},
        )
        ollama = next(item for item in configs if item.provider_id == "ollama")
        self.assertEqual(ollama.timeout_seconds, 123.0)
        planner = next(item for item in configs if item.provider_id == "ollama-planner")
        self.assertEqual(planner.model, "qwen3.5:0.8b")
        self.assertEqual(planner.timeout_seconds, 180.0)
        self.assertEqual(planner.capabilities, ("planning",))
        cloud = next(item for item in configs if item.provider_id == "cloud")
        self.assertEqual(cloud.api_key_env, "MY_MODEL_KEY")
        self.assertEqual(cloud.timeout_seconds, 22.0)

    def test_partial_cloud_configuration_is_rejected(self):
        with patch.dict(os.environ, {"BCS_CLOUD_MODEL": "cloud-model"}, clear=True):
            with self.assertRaises(ValueError):
                provider_configs_from_environment()

    def test_online_providers_are_ordered_before_local_ollama_fallbacks(self):
        backups = [{
            "provider_id": "groq",
            "base_url": "https://api.groq.com/openai/v1",
            "model": "openai/gpt-oss-120b",
            "api_key_env": "GROQ_API_KEY",
        }]
        values = {
            "BCS_OLLAMA_MODEL": "qwen3.5:4b",
            "BCS_OLLAMA_PLANNER_MODEL": "qwen3.5:0.8b",
            "BCS_CLOUD_MODEL": "gpt-6.2-sol",
            "BCS_CLOUD_BASE_URL": "https://api.openai.com/v1",
            "BCS_BACKUP_PROVIDERS": json.dumps(backups),
        }
        with patch.dict(os.environ, values, clear=True):
            configs = provider_configs_from_environment()
        self.assertEqual(
            [item.provider_id for item in configs],
            ["cloud", "groq", "ollama", "ollama-planner"],
        )

    def test_registry_can_exclude_a_provider_after_invalid_structured_output(self):
        class FakeProvider:
            def __init__(self, config, result):
                self.config = config
                self.result = result
                self.calls = 0
            def complete(self, messages, **kwargs):
                self.calls += 1
                return self.result

        registry = ProviderRegistry(default_provider_id="cloud")
        cloud_config = ProviderConfig("cloud", "https://api.openai.com/v1", "cloud-model")
        backup_config = ProviderConfig("backup", "https://backup.example.com/v1", "backup-model")
        registry.register(cloud_config)
        registry.register(backup_config)
        cloud = FakeProvider(cloud_config, ProviderResponse("cloud", "cloud-model", "not-json"))
        backup = FakeProvider(backup_config, ProviderResponse("backup", "backup-model", '{"ok":true}'))
        registry._providers["cloud"] = cloud
        registry._providers["backup"] = backup

        first = registry.complete([{"role": "user", "content": "Return JSON."}], json_mode=True)
        second = registry.complete(
            [{"role": "user", "content": "Return corrected JSON."}],
            json_mode=True, exclude_provider_ids=(first.provider_id,),
        )
        self.assertEqual(first.provider_id, "cloud")
        self.assertEqual(second.provider_id, "backup")
        self.assertEqual(cloud.calls, 1)
        self.assertEqual(backup.calls, 1)

    def test_registry_prefers_known_fast_provider_before_unmeasured_fallbacks(self):
        class FakeProvider:
            def __init__(self, config, result):
                self.config = config
                self.result = result
                self.calls = 0
            def complete(self, messages, **kwargs):
                self.calls += 1
                return self.result

        registry = ProviderRegistry(default_provider_id="cloud")
        cloud_config = ProviderConfig("cloud", "https://api.openai.com/v1", "cloud-model")
        ollama_config = ProviderConfig(
            "ollama", "http://127.0.0.1:11434/v1", "qwen3.5:4b"
        )
        registry.register(cloud_config)
        registry.register(ollama_config)
        cloud = FakeProvider(
            cloud_config, ProviderResponse("cloud", "cloud-model", "Fast response")
        )
        ollama = FakeProvider(
            ollama_config, ProviderResponse("ollama", "qwen3.5:4b", "Fallback response")
        )
        registry._providers["cloud"] = cloud
        registry._providers["ollama"] = ollama
        registry._latency_ewma["cloud"] = 0.05

        result = registry.complete([{"role": "user", "content": "Answer."}])
        self.assertEqual(result.provider_id, "cloud")
        self.assertEqual(cloud.calls, 1)
        self.assertEqual(ollama.calls, 0)

    def test_registry_routes_to_fastest_measured_healthy_provider(self):
        class FakeProvider:
            def __init__(self, config, result):
                self.config = config
                self.result = result
                self.calls = 0
            def complete(self, messages, **kwargs):
                self.calls += 1
                return self.result

        registry = ProviderRegistry(default_provider_id="cloud")
        cloud_config = ProviderConfig("cloud", "https://api.openai.com/v1", "cloud-model")
        groq_config = ProviderConfig("groq", "https://api.groq.com/openai/v1", "groq-model")
        registry.register(cloud_config)
        registry.register(groq_config)
        cloud = FakeProvider(cloud_config, ProviderResponse("cloud", "cloud-model", "cloud"))
        groq = FakeProvider(groq_config, ProviderResponse("groq", "groq-model", "groq"))
        registry._providers["cloud"] = cloud
        registry._providers["groq"] = groq
        registry._latency_ewma.update({"cloud": 0.4, "groq": 0.05})

        result = registry.complete([{"role": "user", "content": "Answer."}])
        self.assertEqual(result.provider_id, "groq")
        self.assertEqual(groq.calls, 1)
        self.assertEqual(cloud.calls, 0)

    def test_registry_cools_down_failed_provider_and_exposes_safe_diagnostics(self):
        class FakeProvider:
            def __init__(self, config, result=None, error=None):
                self.config = config
                self.result = result
                self.error = error
                self.calls = 0
            def complete(self, messages, **kwargs):
                self.calls += 1
                if self.error:
                    raise self.error
                return self.result

        registry = ProviderRegistry(default_provider_id="cloud")
        cloud_config = ProviderConfig("cloud", "https://api.openai.com/v1", "cloud-model")
        groq_config = ProviderConfig("groq", "https://api.groq.com/openai/v1", "groq-model")
        registry.register(cloud_config)
        registry.register(groq_config)
        cloud = FakeProvider(cloud_config, error=ProviderError("Model provider returned HTTP 401."))
        groq = FakeProvider(groq_config, result=ProviderResponse("groq", "groq-model", "Backup"))
        registry._providers["cloud"] = cloud
        registry._providers["groq"] = groq

        first = registry.complete([{"role": "user", "content": "Answer."}])
        second = registry.complete([{"role": "user", "content": "Answer again."}])
        self.assertEqual(first.provider_id, "groq")
        self.assertEqual(second.provider_id, "groq")
        self.assertEqual(cloud.calls, 1)
        self.assertEqual(groq.calls, 2)
        health = {item["provider_id"]: item for item in registry.health_snapshot()}
        self.assertEqual(health["cloud"]["state"], "cooldown")
        self.assertIn("HTTP 401", health["cloud"]["last_error"])
        self.assertEqual(health["groq"]["state"], "available")

    def test_registry_probes_all_cooling_providers_in_recovery_order(self):
        registry = ProviderRegistry(default_provider_id="cloud")
        registry.register(ProviderConfig(
            "cloud", "https://api.example.com/v1", "primary",
        ))
        registry.register(ProviderConfig(
            "backup", "https://backup.example.com/v1", "backup",
        ))
        with patch("bcs.providers.time.monotonic", return_value=100.0):
            registry._cooldown_until.update({"cloud": 120.0, "backup": 130.0})
            order = registry._candidate_order(None, "general")
        self.assertEqual(order, ["cloud", "backup"])

    def test_planner_only_model_is_excluded_from_general_routing(self):
        class FakeProvider:
            def __init__(self, config, result):
                self.config = config
                self.result = result
            def complete(self, messages, **kwargs):
                return self.result

        registry = ProviderRegistry(default_provider_id="cloud")
        cloud_config = ProviderConfig("cloud", "https://api.openai.com/v1", "cloud-model")
        planner_config = ProviderConfig(
            "ollama-planner", "http://localhost:11434/v1", "small-planner",
            capabilities=("planning",),
        )
        registry.register(cloud_config)
        registry.register(planner_config)
        registry._providers["cloud"] = FakeProvider(
            cloud_config, ProviderResponse("cloud", "cloud-model", "General")
        )
        registry._providers["ollama-planner"] = FakeProvider(
            planner_config, ProviderResponse("ollama-planner", "small-planner", "Plan")
        )
        registry._latency_ewma.update({"cloud": 0.4, "ollama-planner": 0.001})

        general = registry.complete([{"role": "user", "content": "Chat."}])
        planning = registry.complete(
            [{"role": "user", "content": "Plan."}], capability="planning"
        )
        self.assertEqual(general.provider_id, "cloud")
        self.assertEqual(planning.provider_id, "ollama-planner")

        with self.assertRaises(ProviderError):
            registry.complete(
                [{"role": "user", "content": "Chat."}],
                provider_id="ollama-planner",
                capability="general",
            )

    def test_registry_fails_over_to_independent_backup_provider(self):
        class FakeProvider:
            def __init__(self, result=None, error=None):
                self.result = result
                self.error = error
                self.calls = 0
            def complete(self, messages, **kwargs):
                self.calls += 1
                if self.error:
                    raise self.error
                return self.result

        registry = ProviderRegistry(default_provider_id="cloud")
        registry.register(ProviderConfig(
            "cloud", "https://api.openai.com/v1", "primary",
        ))
        registry.register(ProviderConfig(
            "gemini", "https://generativelanguage.googleapis.com/v1beta/openai",
            "gemini-3.8-flash", api_key_env="GEMINI_API_KEY",
        ))
        primary = FakeProvider(error=ProviderError("Model provider returned HTTP 429."))
        backup_response = __import__("bcs.providers", fromlist=["ProviderResponse"]).ProviderResponse(
            "gemini", "gemini-3.8-flash", "Backup response",
        )
        backup = FakeProvider(result=backup_response)
        registry._providers["cloud"] = primary
        registry._providers["gemini"] = backup

        result = registry.complete([{"role": "user", "content": "Build this."}])
        self.assertEqual(result.provider_id, "gemini")
        self.assertEqual(result.content, "Backup response")
        self.assertEqual(primary.calls, 1)
        self.assertEqual(backup.calls, 1)

    def test_registry_skips_duplicate_endpoint_and_model_as_backup(self):
        class FakeProvider:
            def __init__(self, result=None, error=None):
                self.result = result
                self.error = error
                self.calls = 0

            def complete(self, messages, **kwargs):
                self.calls += 1
                if self.error:
                    raise self.error
                return self.result

        registry = ProviderRegistry(default_provider_id="ollama")
        registry.register(ProviderConfig(
            "ollama", "http://127.0.0.1:11434/v1", "llama3.1:8b",
        ))
        registry.register(ProviderConfig(
            "ollama-planner", "http://127.0.0.1:11434/v1/", "llama3.1:8b",
        ))
        registry.register(ProviderConfig(
            "groq", "https://api.groq.com/openai/v1", "backup-model",
        ))
        primary = FakeProvider(error=ProviderError("Provider timeout."))
        primary.config = registry._providers["ollama"].config
        duplicate = FakeProvider(result=ProviderResponse(
            "ollama-planner", "llama3.1:8b", "Duplicate endpoint response",
        ))
        duplicate.config = registry._providers["ollama-planner"].config
        backup = FakeProvider(result=ProviderResponse(
            "groq", "backup-model", "Independent backup response",
        ))
        backup.config = registry._providers["groq"].config
        registry._providers["ollama"] = primary
        registry._providers["ollama-planner"] = duplicate
        registry._providers["groq"] = backup

        result = registry.complete([{"role": "user", "content": "Build this."}])
        self.assertEqual(result.provider_id, "groq")
        self.assertEqual(result.content, "Independent backup response")
        self.assertEqual(primary.calls, 1)
        self.assertEqual(duplicate.calls, 0)
        self.assertEqual(backup.calls, 1)

    def test_registry_reports_all_provider_failures_without_secrets(self):
        registry = ProviderRegistry(default_provider_id="cloud")
        registry.register(ProviderConfig("cloud", "https://api.example.com/v1", "primary"))
        registry.register(ProviderConfig("backup", "https://backup.example.com/v1", "backup"))
        class FailingProvider:
            def complete(self, messages, **kwargs):
                raise ProviderError("Model provider returned HTTP 429.")
        registry._providers["cloud"] = FailingProvider()
        registry._providers["backup"] = FailingProvider()
        with self.assertRaises(ProviderError) as caught:
            registry.complete([{"role": "user", "content": "Hi"}])
        self.assertIn("cloud", str(caught.exception))
        self.assertIn("backup", str(caught.exception))
        self.assertNotIn("secret", str(caught.exception))

    def test_environment_loads_configured_backup_providers(self):
        backup = [{
            "provider_id": "gemini",
            "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
            "model": "gemini-3.8-flash",
            "api_key_env": "GEMINI_API_KEY",
        }]
        with patch.dict(os.environ, {
            "BCS_CLOUD_MODEL": "primary-model",
            "BCS_CLOUD_BASE_URL": "https://api.openai.com/v1",
            "BCS_BACKUP_PROVIDERS": json.dumps(backup),
        }, clear=True):
            configs = provider_configs_from_environment()
        self.assertEqual([item.provider_id for item in configs], ["cloud", "gemini"])
        self.assertEqual(configs[1].api_key_env, "GEMINI_API_KEY")

    def test_http_error_does_not_leak_provider_body(self):
        import urllib.error
        config = ProviderConfig("cloud", "https://api.example.com/v1", "model")
        provider = OpenAICompatibleProvider(config)
        error = urllib.error.HTTPError(
            "https://api.example.com", 401, "Unauthorized", {}, None
        )
        with patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(ProviderError) as caught:
                provider.complete([{"role": "user", "content": "Hi"}])
        self.assertNotIn("secret", str(caught.exception))


if __name__ == "__main__":
    unittest.main()